"""Publish ROS 2 LaserScan from the UNO Q's raw YDLIDAR TCP stream."""
import math
import queue
import threading
import time

import rclpy
from rclpy.duration import Duration
from rclpy.node import Node
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import LaserScan

from aamros.uno_q_lidar_view import RANGE_METRES, receive


def scan_ranges(points, laser_pose, footprint, count):
    """Bin the closest return and mask bins whose beam struck the chassis."""
    laser_x, laser_y, laser_yaw = laser_pose
    front, rear, half_width, margin = footprint
    cos_yaw, sin_yaw = math.cos(laser_yaw), math.sin(laser_yaw)
    increment = 2 * math.pi / count
    ranges = [math.nan] * count
    occluded = set()
    for x, y in points:
        # The standalone view returns screen axes. ROS uses +X ahead and +Y left.
        laser_forward, laser_left = -y, -x
        angle = math.atan2(laser_left, laser_forward)
        index = round((angle + math.pi) / increment) % count
        body_x = laser_x + cos_yaw * laser_forward - sin_yaw * laser_left
        body_y = laser_y + sin_yaw * laser_forward + cos_yaw * laser_left
        if -rear - margin <= body_x <= front + margin and abs(body_y) <= half_width + margin:
            occluded.add(index)
            continue
        distance = math.hypot(x, y)
        if math.isnan(ranges[index]) or distance < ranges[index]:
            ranges[index] = distance
    # A self-return blocks the beam. NaN leaves space behind it unobserved.
    for index in occluded:
        ranges[index] = math.nan
    return ranges


class UnoQScan(Node):
    def __init__(self):
        super().__init__('uno_q_scan')
        host = self.declare_parameter('host', '192.168.29.249').value
        port = self.declare_parameter('port', 8888).value
        self.frame = self.declare_parameter('frame_id', 'laser_frame').value
        self.laser_pose = tuple(self.declare_parameter(name, default).value for name, default in (
            ('laser_x', 0.20), ('laser_y', 0.0), ('laser_yaw', 0.0),
        ))
        self.footprint = tuple(self.declare_parameter(name, default).value for name, default in (
            ('robot_front', 0.25), ('robot_rear', 0.25), ('robot_half_width', 0.225),
            ('self_filter_margin', 0.01),
        ))
        if (not all(map(math.isfinite, (*self.laser_pose, *self.footprint)))
                or min(self.footprint[:3]) <= 0 or self.footprint[3] < 0):
            raise ValueError('LiDAR mounting and chassis extents must be finite and valid')
        self.publisher = self.create_publisher(LaserScan, '/scan', qos_profile_sensor_data)
        self.updates = queue.SimpleQueue()
        self.closed = threading.Event()
        self.previous = None
        threading.Thread(target=receive, args=(host, port, self.updates, self.closed),
                         daemon=True).start()
        self.create_timer(0.025, self.publish_scan)

    def publish_scan(self):
        latest = None
        while not self.updates.empty():
            stamp, data = self.updates.get()
            if stamp is None:
                self.get_logger().warning(data, throttle_duration_sec=5)
                self.previous = None
                latest = None
            else:
                latest = stamp, data
        if latest is None:
            return
        stamp, points = latest
        age = time.monotonic() - stamp
        if age > 0.3:
            return
        scan = LaserScan()
        scan.scan_time = 0.0 if self.previous is None else stamp - self.previous
        # TCP delivers complete sweeps with no per-ray timestamps. Approximate
        # their pose at mid-sweep and account for time spent in the receive queue.
        midpoint = min(scan.scan_time / 2, 0.1)
        scan.header.stamp = (self.get_clock().now() - Duration(seconds=age + midpoint)).to_msg()
        scan.header.frame_id = self.frame
        count = 360
        scan.angle_min = -math.pi
        scan.angle_increment = 2 * math.pi / count
        scan.angle_max = scan.angle_min + (count - 1) * scan.angle_increment
        self.previous = stamp
        scan.range_min = 0.10
        scan.range_max = RANGE_METRES
        scan.ranges = scan_ranges(points, self.laser_pose, self.footprint, count)
        self.publisher.publish(scan)


def main(args=None):
    rclpy.init(args=args)
    node = UnoQScan()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.closed.set()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()
