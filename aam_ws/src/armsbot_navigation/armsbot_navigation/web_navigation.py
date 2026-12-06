"""Expose the live ROS map and Nav2 route previews to the WMS bridge."""
import base64
import math
import os
import threading
import time
from collections import deque

from fastapi import HTTPException

from action_msgs.msg import GoalStatus
from geometry_msgs.msg import PoseStamped, PoseWithCovarianceStamped
from lifecycle_msgs.msg import State
from lifecycle_msgs.srv import GetState
from nav2_msgs.action import ComputePathToPose, FollowWaypoints
from nav_msgs.msg import OccupancyGrid
from rclpy.action import ActionClient
from rclpy.qos import DurabilityPolicy, QoSProfile
from rclpy.time import Time
from std_srvs.srv import SetBool
from tf2_ros import Buffer, TransformException, TransformListener
from visualization_msgs.msg import Marker, MarkerArray


MAX_TRAJECTORY_POINTS = 2400


def graph_trajectory(message, frame):
    """Read corrected robot poses in scan order, without loop-closure edges."""
    nodes = {}
    for marker in message.markers:
        if (marker.ns != 'slam_toolbox' or marker.type != Marker.SPHERE
                or marker.action != Marker.ADD or marker.header.frame_id != frame):
            continue
        point = marker.pose.position
        if math.isfinite(point.x) and math.isfinite(point.y):
            nodes[marker.id] = {'x': point.x, 'y': point.y}
    ordered = [nodes[key] for key in sorted(nodes)]
    if len(ordered) <= MAX_TRAJECTORY_POINTS:
        return ordered
    return [ordered[i * (len(ordered) - 1) // (MAX_TRAJECTORY_POINTS - 1)]
            for i in range(MAX_TRAJECTORY_POINTS)]


def yaw_of(q):
    return math.atan2(2 * (q.w * q.z + q.x * q.y), 1 - 2 * (q.y**2 + q.z**2))


def wait_for(future, timeout):
    done = threading.Event()
    future.add_done_callback(lambda _: done.set())
    if not done.wait(timeout):
        raise TimeoutError
    return future.result()


class WebNavigation:
    def __init__(self, node):
        self.node = node
        self.mode = os.environ.get('WMS_MAP_MODE', 'ros')
        self.grid = None
        self.map_subscription = node.create_subscription(
            OccupancyGrid, '/map', self.on_map,
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.tf_buffer = Buffer()
        self.tf_listener = TransformListener(self.tf_buffer, node)
        self.trajectory_lock = threading.Lock()
        self.pose_history = deque(maxlen=MAX_TRAJECTORY_POINTS)
        self.trajectory_frame = None
        self.slam_trajectory = []
        self.slam_trajectory_frame = None
        self.trajectory_timer = node.create_timer(0.2, self.record_pose)
        if self.mode != 'amcl':
            self.graph_subscription = node.create_subscription(
                MarkerArray, '/slam_toolbox/graph_visualization', self.on_graph, 1)
        self.initial_pose_subscription = node.create_subscription(
            PoseWithCovarianceStamped, '/initialpose', self.break_trajectory, 10)
        self.planner = ActionClient(node, ComputePathToPose, '/compute_path_to_pose')
        self.planner_state = node.create_client(GetState, '/planner_server/get_state')
        self.planner_active = False
        self.planner_state_request = None
        self.planner_state_requested_at = 0.0
        self.planner_state_timer = node.create_timer(0.5, self.check_planner_state)
        self.initial_pose = node.create_publisher(
            PoseWithCovarianceStamped, '/initialpose', 10)
        self.planning = threading.Lock()
        self.waypoint_mission = threading.Lock()
        self.waypoint_follower = ActionClient(node, FollowWaypoints, '/follow_waypoints')
        self.select_control = node.create_client(SetBool, '/uno_q/select_manual_control')

    def check_planner_state(self):
        now = time.monotonic()
        request = self.planner_state_request
        if request is not None:
            if request.done():
                result = request.result()
                self.planner_active = result.current_state.id == State.PRIMARY_STATE_ACTIVE
            elif now - self.planner_state_requested_at < 1.5:
                return
            else:
                self.planner_state.remove_pending_request(request)
                self.planner_active = False
            self.planner_state_request = None
        if not self.planner_state.service_is_ready():
            self.planner_active = False
            return
        self.planner_state_requested_at = now
        self.planner_state_request = self.planner_state.call_async(GetState.Request())

    def on_map(self, message):
        info = message.info
        if not info.width or not info.height or info.resolution <= 0:
            return
        origin = info.origin
        # ROS grid order starts at the bottom left. Encode unknown (-1) as 255.
        cells = bytes(value & 255 for value in message.data)
        self.grid = {
            'frame': message.header.frame_id,
            'width': info.width, 'height': info.height, 'resolution': info.resolution,
            'origin': {'x': origin.position.x, 'y': origin.position.y,
                       'yaw': yaw_of(origin.orientation)},
            'cells': base64.b64encode(cells).decode('ascii'),
        }

    def pose(self, frame, child):
        try:
            transform = self.tf_buffer.lookup_transform(frame, child, Time())
        except TransformException:
            return None
        stamp = Time.from_msg(transform.header.stamp)
        age = (self.node.get_clock().now().nanoseconds - stamp.nanoseconds) / 1e9
        if age > 2:
            return None
        return {'x': transform.transform.translation.x,
                'y': transform.transform.translation.y,
                'yaw': yaw_of(transform.transform.rotation)}

    def on_graph(self, message):
        grid = self.grid
        if grid is not None:
            frame = grid['frame']
            points = graph_trajectory(message, frame)
            if points:
                with self.trajectory_lock:
                    self.slam_trajectory = points
                    self.slam_trajectory_frame = frame

    def break_trajectory(self, _message=None):
        with self.trajectory_lock:
            if self.pose_history and self.pose_history[-1] is not None:
                self.pose_history.append(None)

    def record_pose(self):
        grid = self.grid
        if grid is None:
            return
        frame = grid['frame']
        pose = self.pose(frame, 'base_link')
        with self.trajectory_lock:
            if self.trajectory_frame != frame:
                self.pose_history.clear()
                self.trajectory_frame = frame
            last = self.pose_history[-1] if self.pose_history else None
            if pose is None or not all(math.isfinite(pose[key]) for key in ('x', 'y')):
                if last is not None:
                    self.pose_history.append(None)
                return
            if last is not None:
                distance = math.hypot(pose['x'] - last['x'], pose['y'] - last['y'])
                if distance < 0.025:
                    return
                # Keep localization jumps from looking like driven line segments.
                if distance > 0.45:
                    self.pose_history.append(None)
            self.pose_history.append({'x': pose['x'], 'y': pose['y']})

    def trajectory(self, frame):
        with self.trajectory_lock:
            if self.slam_trajectory and self.slam_trajectory_frame == frame:
                return [self.slam_trajectory]
            if frame != self.trajectory_frame:
                return []
            history = list(self.pose_history)
        segments = [[]]
        for point in history:
            if point is None:
                if segments[-1]:
                    segments.append([])
            else:
                segments[-1].append(point)
        return [segment for segment in segments if segment]

    def map(self):
        grid = self.grid
        if self.node.count_publishers('/map') == 0:
            grid = None
        pose = self.pose(grid['frame'], 'base_link') if grid else None
        return {'mode': self.mode, 'map': grid, 'pose': pose,
                'odometry': self.pose('odom', 'base_link'),
                'trajectory': self.trajectory(grid['frame']) if grid else [],
                'planner_ready': bool(pose and self.planner_active and self.planner.server_is_ready()),
                'can_initialize': bool(grid and self.initial_pose.get_subscription_count())}

    def target(self, pose):
        state = self.map()
        grid = state['map']
        if grid is None:
            raise HTTPException(503, 'Waiting for a ROS occupancy grid')
        return state, self.grid_target(pose, grid, base64.b64decode(grid['cells']))

    def grid_target(self, pose, grid, data):
        origin = grid['origin']
        x, y = pose.x - origin['x'], pose.y - origin['y']
        c, s = math.cos(origin['yaw']), math.sin(origin['yaw'])
        u, v = c*x + s*y, -s*x + c*y
        col, row = u / grid['resolution'], v / grid['resolution']
        if not (0 <= col < grid['width'] and 0 <= row < grid['height']):
            raise HTTPException(422, 'Selected point is outside the map')
        if data[int(row) * grid['width'] + int(col)] >= 50:
            raise HTTPException(422, 'Select a known free cell')
        goal = PoseStamped()
        goal.header.frame_id = grid['frame']
        goal.header.stamp = self.node.get_clock().now().to_msg()
        goal.pose.position.x, goal.pose.position.y = pose.x, pose.y
        goal.pose.orientation.z, goal.pose.orientation.w = (
            math.sin(pose.yaw / 2), math.cos(pose.yaw / 2))
        return goal

    def release_waypoint_mission(self, _future):
        self.waypoint_mission.release()

    def cancel_late_waypoint_goal(self, submission):
        try:
            handle = submission.result()
            if handle and handle.accepted:
                handle.cancel_goal_async()
                handle.get_result_async().add_done_callback(self.release_waypoint_mission)
                return
        except Exception as error:
            self.node.get_logger().error(f'Could not discard timed-out waypoint goal: {error}')
        self.waypoint_mission.release()

    def follow_waypoints(self, frame, waypoints):
        if not self.waypoint_mission.acquire(blocking=False):
            raise HTTPException(409, 'A waypoint mission is already active')
        release_on_exit = True
        try:
            grid = self.grid
            if grid is None or self.node.count_publishers('/map') == 0:
                raise HTTPException(503, 'Waiting for a ROS occupancy grid')
            if frame != grid['frame']:
                raise HTTPException(409, 'Waypoint frame does not match the active map')
            cells = base64.b64decode(grid['cells'])
            targets = []
            for index, waypoint in enumerate(waypoints, start=1):
                try:
                    targets.append(self.grid_target(waypoint, grid, cells))
                except HTTPException as error:
                    raise HTTPException(error.status_code, f'Waypoint {index}: {error.detail}') from error
            if (not self.pose(frame, 'base_link') or not self.planner_active
                    or not self.waypoint_follower.server_is_ready()
                    or not self.select_control.service_is_ready()):
                raise HTTPException(503, 'Waiting for localization, Nav2 and the drive controller')
            selection = wait_for(self.select_control.call_async(SetBool.Request(data=False)), 1.5)
            if not selection.success:
                raise HTTPException(409, selection.message)
            if self.grid != grid or self.node.count_publishers('/map') == 0:
                raise HTTPException(409, 'The map changed while validating the waypoint mission')
            submission = self.waypoint_follower.send_goal_async(FollowWaypoints.Goal(poses=targets))
            try:
                handle = wait_for(submission, 2.5)
            except TimeoutError:
                release_on_exit = False
                submission.add_done_callback(self.cancel_late_waypoint_goal)
                raise
            if not handle.accepted:
                raise HTTPException(409, 'Nav2 rejected the waypoint mission')
            release_on_exit = False
            handle.get_result_async().add_done_callback(self.release_waypoint_mission)
            return {'status': 'accepted', 'goal_id': bytes(handle.goal_id.uuid).hex(),
                    'waypoint_count': len(targets)}
        except TimeoutError as error:
            raise HTTPException(504, 'Nav2 waypoint command timed out') from error
        finally:
            if release_on_exit:
                self.waypoint_mission.release()

    def initialize(self, pose):
        state, target = self.target(pose)
        if not state['can_initialize']:
            raise HTTPException(409, 'AMCL is not accepting an initial pose')
        message = PoseWithCovarianceStamped(header=target.header)
        message.pose.pose = target.pose
        message.pose.covariance[0] = message.pose.covariance[7] = 0.25
        message.pose.covariance[35] = 0.0685
        self.initial_pose.publish(message)
        return {'status': 'published'}

    def plan(self, pose):
        state, target = self.target(pose)
        if not state['planner_ready']:
            raise HTTPException(503, 'Waiting for a localized robot and the Nav2 planner')
        if not self.planning.acquire(blocking=False):
            raise HTTPException(409, 'A route is already being computed')
        handle = None
        deadline = time.monotonic() + 4
        try:
            goal = ComputePathToPose.Goal(goal=target, planner_id='GridBased')
            submission = self.planner.send_goal_async(goal)
            try:
                handle = wait_for(submission, deadline - time.monotonic())
            except TimeoutError:
                def cancel_late(future):
                    accepted = future.result()
                    if accepted and accepted.accepted:
                        accepted.cancel_goal_async()
                submission.add_done_callback(cancel_late)
                raise
            if not handle.accepted:
                raise HTTPException(409, 'Nav2 rejected the route request')
            outcome = wait_for(handle.get_result_async(), deadline - time.monotonic())
            if outcome.status != GoalStatus.STATUS_SUCCEEDED or not outcome.result.path.poses:
                raise HTTPException(422, 'Nav2 could not find a route to the selected point')
            return {'frame': target.header.frame_id,
                    'points': [{'x': item.pose.position.x, 'y': item.pose.position.y}
                               for item in outcome.result.path.poses]}
        except TimeoutError as error:
            if handle and handle.accepted:
                handle.cancel_goal_async()
            raise HTTPException(504, 'Nav2 route planning timed out') from error
        finally:
            self.planning.release()
