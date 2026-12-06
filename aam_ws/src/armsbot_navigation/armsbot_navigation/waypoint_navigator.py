"""Submit an ordered list of map poses to the local Nav2 waypoint follower."""
import argparse
import math
import time

import rclpy
from action_msgs.msg import GoalStatus
from geometry_msgs.msg import PoseStamped
from nav2_msgs.action import FollowWaypoints
from rclpy.action import ActionClient
from rclpy.signals import SignalHandlerOptions
from rclpy.time import Time
from std_srvs.srv import SetBool
from tf2_ros import Buffer, TransformException, TransformListener


def waypoint(values):
    try:
        x, y, yaw = map(float, values.split(','))
    except ValueError as error:
        raise argparse.ArgumentTypeError('expected x,y,yaw_degrees') from error
    if not all(map(math.isfinite, (x, y, yaw))):
        raise argparse.ArgumentTypeError('waypoint values must be finite')
    return x, y, math.radians(yaw)


def spin_until(node, future, timeout):
    deadline = time.monotonic() + timeout
    while rclpy.ok() and not future.done() and time.monotonic() < deadline:
        rclpy.spin_once(node, timeout_sec=min(0.1, max(0.0, deadline - time.monotonic())))
    return future.result() if future.done() else None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--point', action='append', type=waypoint, required=True,
                        metavar='X,Y,YAW_DEG', help='Repeat for each waypoint in order')
    parser.add_argument('--timeout', type=float, default=120.0, help='Mission timeout in seconds')
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error('--timeout must be finite and positive')

    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    node = rclpy.create_node('uno_q_waypoint_navigator')
    client = ActionClient(node, FollowWaypoints, '/follow_waypoints')
    tf = Buffer()
    listener = TransformListener(tf, node)
    handle = None
    submission = None
    result = None
    try:
        deadline = time.monotonic() + 10
        localized = False
        while time.monotonic() < deadline:
            rclpy.spin_once(node, timeout_sec=0.1)
            if not client.server_is_ready():
                continue
            try:
                pose = tf.lookup_transform('map', 'base_link', Time())
            except TransformException:
                continue
            age = (node.get_clock().now() - Time.from_msg(pose.header.stamp)).nanoseconds
            if age <= 2_000_000_000:
                localized = True
                break
        if not localized:
            raise SystemExit('Waypoint follower or fresh map pose unavailable. Check Nav2 and localization.')

        select_control = node.create_client(SetBool, '/uno_q/select_manual_control')
        if select_control.wait_for_service(timeout_sec=0.5):
            selection = spin_until(node, select_control.call_async(SetBool.Request(data=False)), 2.0)
            if selection is None or not selection.success:
                message = selection.message if selection else 'drive source service timed out'
                raise SystemExit(f'Could not select Nav2 control: {message}')

        goal = FollowWaypoints.Goal()
        for x, y, yaw in args.point:
            stamped = PoseStamped()
            stamped.header.frame_id = 'map'
            stamped.header.stamp = node.get_clock().now().to_msg()
            stamped.pose.position.x, stamped.pose.position.y = x, y
            stamped.pose.orientation.z = math.sin(yaw / 2)
            stamped.pose.orientation.w = math.cos(yaw / 2)
            goal.poses.append(stamped)
        reported = None

        def feedback(message):
            nonlocal reported
            index = message.feedback.current_waypoint
            if index != reported:
                node.get_logger().info(f'Visiting waypoint {index + 1} of {len(goal.poses)}')
                reported = index

        submission = client.send_goal_async(goal, feedback_callback=feedback)
        handle = spin_until(node, submission, 5.0)
        if handle is None:
            raise SystemExit('No acknowledgement from the waypoint follower.')
        if not handle.accepted:
            raise SystemExit('Nav2 rejected the waypoint mission.')
        result = handle.get_result_async()
        outcome = spin_until(node, result, args.timeout)
        if outcome is None:
            raise SystemExit('Waypoint mission timed out.')
        if outcome.status != GoalStatus.STATUS_SUCCEEDED or outcome.result.missed_waypoints:
            raise SystemExit(f'Waypoint mission stopped (status {outcome.status}, '
                             f'missed indices {list(outcome.result.missed_waypoints)}).')
        node.get_logger().info(f'Reached all {len(goal.poses)} waypoints.')
    except KeyboardInterrupt:
        raise SystemExit('Waypoint mission interrupted.')
    finally:
        try:
            if handle is None and submission is not None:
                handle = spin_until(node, submission, 2.0)
            if handle is not None and handle.accepted and (result is None or not result.done()):
                cancel = spin_until(node, handle.cancel_goal_async(), 2.0)
                if cancel is None or not cancel.goals_canceling:
                    node.get_logger().error('Nav2 did not confirm cancellation.')
                elif result is not None:
                    spin_until(node, result, 2.0)
        finally:
            listener.unregister()
            node.destroy_node()
            if rclpy.ok():
                rclpy.shutdown()
