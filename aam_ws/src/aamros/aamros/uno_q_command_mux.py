"""Select one ROS drive source before the UNO Q collision monitor."""
import time

import rclpy
from action_msgs.msg import GoalStatus, GoalStatusArray
from geometry_msgs.msg import Twist
from rclpy.node import Node
from rclpy.qos import DurabilityPolicy, QoSProfile
from std_msgs.msg import String
from std_srvs.srv import SetBool, Trigger


ACTIVE = (GoalStatus.STATUS_ACCEPTED, GoalStatus.STATUS_EXECUTING,
          GoalStatus.STATUS_CANCELING)
COMMAND_TIMEOUT = 0.25


class UnoQCommandMux(Node):
    def __init__(self):
        super().__init__('uno_q_command_mux')
        self.manual_allowed = self.declare_parameter('manual_allowed', True).value
        self.nav_allowed = self.declare_parameter('nav_allowed', False).value
        self.source = 'nav' if self.nav_allowed else 'manual'
        self.last = {source: (0.0, False) for source in ('manual', 'nav')}
        self.active = {}
        self.forwarded_motion = False
        self.accept_after = 0.0
        state_qos = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.output = self.create_publisher(Twist, '/uno_q/requested_cmd_vel', 1)
        self.state = self.create_publisher(String, '/uno_q/drive_source', state_qos)
        for source, topic in (('manual', '/uno_q/mapping_cmd_vel'), ('nav', '/uno_q/nav_cmd_vel')):
            self.create_subscription(Twist, topic,
                                     lambda message, key=source: self.receive(key, message), 1)
        for action in ('follow_waypoints', 'navigate_to_pose', 'navigate_through_poses'):
            self.create_subscription(
                GoalStatusArray, f'/{action}/_action/status',
                lambda message, key=action: self.on_goal_status(key, message), state_qos)
        self.create_service(SetBool, '/uno_q/select_manual_control', self.select)
        self.create_service(Trigger, '/uno_q/stop_motion', self.stop)
        self.create_timer(0.05, self.watchdog)
        self.state.publish(String(data=self.source))

    def on_goal_status(self, action, message):
        self.active[action] = any(goal.status in ACTIVE for goal in message.status_list)

    def receive(self, source, message):
        now = time.monotonic()
        moving = any((message.linear.x, message.linear.y, message.angular.z))
        self.last[source] = now, moving
        if source != self.source or (moving and now < self.accept_after):
            return
        self.output.publish(message)
        self.forwarded_motion = moving

    def is_moving(self, source):
        stamp, moving = self.last[source]
        return moving and time.monotonic() - stamp < COMMAND_TIMEOUT

    def select(self, request, response):
        source = 'manual' if request.data else 'nav'
        allowed = self.manual_allowed if request.data else self.nav_allowed
        if not allowed:
            response.message = f'{source.capitalize()} control is disabled in this launch mode.'
        elif any(self.active.values()) and (source != self.source or source == 'nav'):
            response.message = 'Cancel the active Nav2 goal before changing control or starting another mission.'
        elif source == self.source:
            response.success = True
            response.message = f'{source.capitalize()} control is already selected.'
        elif self.is_moving('manual') or self.is_moving('nav'):
            response.message = 'Release the driving controls before changing control.'
        else:
            self.set_source(source)
            response.success = True
            response.message = f'{source.capitalize()} control selected.'
        return response

    def set_source(self, source):
        self.output.publish(Twist())
        self.forwarded_motion = False
        self.accept_after = time.monotonic() + COMMAND_TIMEOUT
        self.source = source
        self.state.publish(String(data=source))

    def stop(self, _request, response):
        self.set_source('stopped')
        response.success = True
        response.message = 'Drive stopped. Cancel any active waypoint before reselecting control.'
        return response

    def watchdog(self):
        if self.forwarded_motion and not self.is_moving(self.source):
            self.output.publish(Twist())
            self.forwarded_motion = False


def main():
    rclpy.init()
    node = UnoQCommandMux()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        if rclpy.ok():
            node.output.publish(Twist())
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
