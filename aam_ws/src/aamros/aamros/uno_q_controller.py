"""ROS 2 feedback controller for the UNO Q JSON-lines TCP application."""
import json
import math
import select
import socket
import time

import rclpy
from rclpy.node import Node
from geometry_msgs.msg import TransformStamped, Twist
from nav_msgs.msg import Odometry
from tf2_ros import TransformBroadcaster
from rclpy.qos import qos_profile_sensor_data
from sensor_msgs.msg import Imu, LaserScan
from std_msgs.msg import Int32, String


def clamp(value, limit):
    return max(-limit, min(limit, value))


class PID:
    """Bounded PID with conditional integration and explicit reset."""
    def __init__(self, kp, ki, kd, limit):
        self.kp, self.ki, self.kd, self.limit = kp, ki, kd, limit
        self.reset()

    def reset(self):
        self.integral = 0.0
        self.previous = None

    def step(self, error, dt):
        derivative = 0.0 if self.previous is None else (error - self.previous) / dt
        candidate = self.integral + error * dt
        output = self.kp * error + self.ki * candidate + self.kd * derivative
        if abs(output) <= self.limit or output * error < 0:
            self.integral = candidate
        self.previous = error
        return clamp(output, self.limit)


class UnoQController(Node):
    def __init__(self):
        super().__init__('uno_q_controller')
        defaults = {
            'host': '192.168.29.249', 'port': 9000, 'publish_odom': False,
            'motion_enabled': True,
            'require_scan': False,
            'left_encoder_enabled': True,
            'wheel_radius': 0.1, 'wheel_separation': 0.42,
            'ticks_per_rev': 5040.0, 'left_sign': 1.0, 'right_sign': 1.0,
            'gyro_sign': 1.0, 'gyro_scale': 1.0,
            'speed_kp': 0.5, 'speed_ki': 0.2, 'speed_kd': 0.0,
            'left_feedforward': 1.0, 'right_feedforward': 1.0,
            'heading_kp': 1.5, 'heading_ki': 0.05, 'heading_kd': 0.2,
            'max_speed': 0.15, 'max_wheel_command': 0.2,
            'max_turn_rate': 0.5,
            'max_correction': 0.3, 'feedback_timeout': 0.35,
            'command_timeout': 0.3, 'encoder_heading_weight': 0.1,
            'max_heading_error': 0.21,
        }
        self.p = {name: self.declare_parameter(name, value).value
                  for name, value in defaults.items()}
        for name in ('wheel_radius', 'wheel_separation', 'ticks_per_rev',
                     'max_speed', 'max_wheel_command', 'feedback_timeout',
                     'command_timeout', 'max_correction', 'max_turn_rate',
                     'left_feedforward', 'right_feedforward', 'max_heading_error'):
            if not math.isfinite(self.p[name]) or self.p[name] <= 0:
                raise ValueError(f'{name} must be finite and positive')
        if not 0 <= self.p['encoder_heading_weight'] <= 1:
            raise ValueError('encoder_heading_weight must be in [0, 1]')
        if self.p['publish_odom'] and not self.p['left_encoder_enabled']:
            raise ValueError('Wheel odometry requires both encoders')
        for name in ('left_sign', 'right_sign', 'gyro_sign'):
            if self.p[name] not in (-1.0, 1.0):
                raise ValueError(f'{name} must be -1 or 1')
        self.speed_pids = [
            PID(self.p['speed_kp'], self.p['speed_ki'], self.p['speed_kd'], 0.1)
            for _ in range(2)]
        self.heading_pid = PID(self.p['heading_kp'], self.p['heading_ki'],
                               self.p['heading_kd'], self.p['max_correction'])
        self.ticks_pubs = [self.create_publisher(Int32, name, 10)
                           for name in ('/left_ticks', '/right_ticks')]
        self.imu_pub = self.create_publisher(Imu, '/imu/data_raw', 10)
        self.status_pub = self.create_publisher(String, '/uno_q/status', 10)
        self.output_pub = self.create_publisher(Twist, '/uno_q/command', 10)
        if self.p['motion_enabled']:
            self.create_subscription(Twist, '/cmd_vel', self.command, 10)
            if self.p['require_scan']:
                self.create_subscription(LaserScan, '/scan', self.scan, qos_profile_sensor_data)
        self.odom_pose = (0.0, 0.0, 0.0)
        if self.p['publish_odom']:
            self.odom_pub = self.create_publisher(Odometry, '/odom', 10)
            self.odom_tf = TransformBroadcaster(self)
        self.sock = None
        self.retry_at = 0.0
        self.status = ''
        self.last_ticks_log = self.last_imu_log = 0.0
        self.reset_connection()
        self.create_timer(0.05, self.tick)

    def report(self, status):
        if status != self.status:
            self.status = status
            self.get_logger().info(status)
            self.status_pub.publish(String(data=status))

    def reset_connection(self):
        self.buffer = b''
        self.target = (0.0, 0.0)
        self.command_at = 0.0
        self.ticks_at = self.imu_at = 0.0
        self.scan_at = 0.0
        self.previous_ticks = None
        self.velocities = (0.0, 0.0)
        self.gyro_heading = self.encoder_heading = self.reference = 0.0
        self.calibration = []
        self.bias = None
        self.active = False
        self.fault = False
        self.last_motion = [time.monotonic()] * 2
        self.previous_control = time.monotonic()
        self.reset_pid()

    def reset_pid(self):
        for pid in self.speed_pids:
            pid.reset()
        self.heading_pid.reset()

    def scan(self, message):
        if any(math.isfinite(distance) and message.range_min <= distance <= message.range_max
               for distance in message.ranges):
            self.scan_at = time.monotonic()

    def command(self, msg):
        v, w = msg.linear.x, msg.angular.z
        if not math.isfinite(v) or not math.isfinite(w):
            self.target = (0.0, 0.0)
            return
        if v == 0 and w == 0:
            self.fault = False
        # Commands received before calibration or during disconnect are discarded.
        if self.sock is None or self.bias is None or self.fault:
            return
        if not self.p['left_encoder_enabled'] and (v < 0 or abs(w) >= 0.001):
            self.target = (0.0, 0.0)
            self.report('Right-encoder mode accepts forward straight commands and stop.')
            return
        if v * self.target[0] < 0 or (abs(w) < 0.001) != (abs(self.target[1]) < 0.001):
            self.active = False
            self.reset_pid()
        self.target = (clamp(v, self.p['max_speed']), clamp(w, self.p['max_turn_rate']))
        self.command_at = time.monotonic()

    def send(self, v, w, *, publish=True):
        self.sock.sendall((json.dumps({'t': 'twist', 'x': v, 'z': w},
                                      allow_nan=False) + '\n').encode())
        if publish:
            msg = Twist()
            msg.linear.x, msg.angular.z = float(v), float(w)
            self.output_pub.publish(msg)

    def telemetry(self, data, now):
        kind = data.get('t')
        if kind == 'ticks':
            ticks = [int(data[key]) for key in ('l', 'r')]
            if any(abs(value) > 2147483647 for value in ticks):
                raise ValueError('Encoder counter outside int32')
            for publisher, value in zip(self.ticks_pubs, ticks):
                publisher.publish(Int32(data=value))
            if self.previous_ticks is not None:
                dt = now - self.ticks_at
                if dt < 0.02:
                    return
                deltas = [((a - b + 2**31) % 2**32 - 2**31) * sign
                          for a, b, sign in zip(ticks, self.previous_ticks,
                                               (self.p['left_sign'], self.p['right_sign']))]
                if not self.p['left_encoder_enabled']:
                    deltas[0] = 0
                metres = 2 * math.pi * self.p['wheel_radius'] / self.p['ticks_per_rev']
                self.velocities = tuple(d * metres / dt for d in deltas)
                if max(abs(v) for v in self.velocities) > 1.5:
                    raise ValueError('Implausible encoder jump')
                rotation = (deltas[1] - deltas[0]) * metres / self.p['wheel_separation']
                self.encoder_heading += rotation
                if self.p['publish_odom']:
                    self.publish_odometry(sum(deltas) * metres / 2, rotation, dt)
                for i, delta in enumerate(deltas):
                    if delta:
                        self.last_motion[i] = now
                        if self.bias is None:
                            self.calibration.clear()
            self.previous_ticks, self.ticks_at = ticks, now
            if now - self.last_ticks_log >= 1.0:
                self.last_ticks_log = now
                self.get_logger().info(
                    f'[enc] L={ticks[0]} R={ticks[1]} '
                    f'velocity L/R={self.velocities[0]:+.3f}/{self.velocities[1]:+.3f} m/s')
        elif kind == 'imu':
            ax, ay, az, gz = [float(data[key]) for key in ('ax', 'ay', 'az', 'gz')]
            if not all(math.isfinite(x) for x in (ax, ay, az, gz)):
                raise ValueError('Nonfinite IMU reading')
            if now - self.last_imu_log >= 1.0:
                self.last_imu_log = now
                self.get_logger().info(
                    f'[imu] ax={ax:+.3f} ay={ay:+.3f} az={az:+.3f} m/s² '
                    f'gz={gz:+.4f} rad/s (received)')
            gz *= self.p['gyro_sign'] * self.p['gyro_scale']
            if self.bias is None:
                if now - self.ticks_at < self.p['feedback_timeout'] and max(map(abs, self.velocities)) < 0.005:
                    self.calibration.append((now, gz))
                    if len(self.calibration) >= 30 and now - self.calibration[0][0] >= 2:
                        values = [value for _, value in self.calibration]
                        if max(values) - min(values) < 0.05:
                            self.bias = sum(values) / len(values)
                            self.report('Ready. Waiting for fresh /cmd_vel.' if self.p['motion_enabled']
                                        else 'Ready. Publishing odometry for mapping and planning.')
                        else:
                            self.calibration.clear()
                else:
                    self.calibration.clear()
            rate = gz - (self.bias or 0.0)
            if self.imu_at and now - self.imu_at < self.p['feedback_timeout']:
                self.gyro_heading += rate * (now - self.imu_at)
            self.imu_at = now
            msg = Imu()
            msg.header.stamp = self.get_clock().now().to_msg()
            msg.header.frame_id = 'imu_link'
            msg.orientation_covariance[0] = -1.0
            msg.angular_velocity.z = rate
            msg.linear_acceleration.x, msg.linear_acceleration.y, msg.linear_acceleration.z = ax, ay, az
            self.imu_pub.publish(msg)
        elif kind == 'imu_err':
            self.imu_at = 0.0

    def publish_odometry(self, distance, rotation, dt):
        x, y, yaw = self.odom_pose
        x += distance * math.cos(yaw + rotation / 2)
        y += distance * math.sin(yaw + rotation / 2)
        yaw = math.remainder(yaw + rotation, 2 * math.pi)
        self.odom_pose = x, y, yaw

        odom = Odometry()
        odom.header.stamp = self.get_clock().now().to_msg()
        odom.header.frame_id = 'odom'
        odom.child_frame_id = 'base_link'
        odom.pose.pose.position.x, odom.pose.pose.position.y = x, y
        odom.pose.pose.orientation.z = math.sin(yaw / 2)
        odom.pose.pose.orientation.w = math.cos(yaw / 2)
        odom.twist.twist.linear.x = distance / dt
        odom.twist.twist.angular.z = rotation / dt
        self.odom_pub.publish(odom)

        transform = TransformStamped(header=odom.header, child_frame_id=odom.child_frame_id)
        transform.transform.translation.x, transform.transform.translation.y = x, y
        transform.transform.rotation = odom.pose.pose.orientation
        self.odom_tf.sendTransform(transform)

    def control(self, now):
        dt = now - self.previous_control
        self.previous_control = now
        stale = min(self.ticks_at, self.imu_at) < now - self.p['feedback_timeout']
        if self.p['require_scan']:
            stale |= self.scan_at < now - self.p['feedback_timeout']
        if self.active and (stale or dt > 0.25):
            self.fault = True
        ready = self.bias is not None and not stale and not self.fault
        fresh = now - self.command_at < self.p['command_timeout']
        if not ready or not fresh or self.target == (0.0, 0.0):
            self.active = False
            self.reset_pid()
            self.send(0.0, 0.0)
            if self.fault:
                self.report('Feedback fault. Send zero /cmd_vel to acknowledge.')
            return
        v, w = self.target
        both_encoders = self.p['left_encoder_enabled']
        weight = self.p['encoder_heading_weight'] if both_encoders else 0.0
        heading = (1 - weight) * self.gyro_heading + weight * self.encoder_heading
        if not self.active:
            self.reference = heading
            self.last_motion = [now, now]
            self.active = True
        straight = abs(w) < 0.001 and abs(v) > 0
        if straight:
            heading_error = self.reference - heading
            if not both_encoders and abs(heading_error) > self.p['max_heading_error']:
                self.fault = True
                self.send(0.0, 0.0)
                self.report('IMU heading limit exceeded. Send zero /cmd_vel to acknowledge.')
                return
            w = self.heading_pid.step(heading_error, dt)
            w = clamp(w, 2 * abs(v) / self.p['wheel_separation'])
        else:
            self.reference = heading
            self.heading_pid.reset()
        half_track = self.p['wheel_separation'] / 2
        if both_encoders:
            targets = (v - w * half_track, v + w * half_track)
            feedback_indices = (0, 1)
        else:
            targets = (max(0.0, v - w * 2 * half_track), v)
            feedback_indices = (1,)
        for i in feedback_indices:
            target = targets[i]
            if abs(target) > 0.02 and (now - self.last_motion[i] > 0.7 or
                                      self.velocities[i] * target < -0.0004):
                self.fault = True
                self.send(0.0, 0.0)
                self.report('Encoder stall or direction fault. Send zero /cmd_vel.')
                return
        feedforward = (self.p['left_feedforward'], self.p['right_feedforward'])
        wheels = [gain * target for gain, target in zip(feedforward, targets)]
        for i in feedback_indices:
            wheels[i] += self.speed_pids[i].step(targets[i] - self.velocities[i], dt)
        if straight:
            wheels = [max(0.0, wheel) if v > 0 else min(0.0, wheel) for wheel in wheels]
        limit = self.p['max_wheel_command']
        if both_encoders:
            scale = max(1.0, max(map(abs, wheels)) / limit)
            left, right = [wheel / scale for wheel in wheels]
        else:
            left, right = [clamp(wheel, limit) for wheel in wheels]
        self.send((left + right) / 2, (right - left) / self.p['wheel_separation'])
        self.report('Feedback control active.')

    def tick(self):
        now = time.monotonic()
        try:
            if self.sock is None:
                if now < self.retry_at:
                    return
                self.retry_at = now + 2
                self.sock = socket.create_connection((self.p['host'], self.p['port']), 0.2)
                self.sock.settimeout(0.05)
                self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.reset_connection()
                self.send(0.0, 0.0)
                self.report('Connected. Keep robot stationary for gyro calibration.')
            if select.select([self.sock], [], [], 0)[0]:
                chunk = self.sock.recv(16384)
                if not chunk:
                    raise ConnectionError('UNO Q disconnected')
                self.buffer += chunk
                if len(self.buffer) > 65536:
                    raise ValueError('Telemetry buffer overflow')
                # The server supplies latest readings. Discard superseded samples
                # within one received batch to avoid using near-zero time deltas.
                latest = {}
                while b'\n' in self.buffer:
                    line, self.buffer = self.buffer.split(b'\n', 1)
                    data = json.loads(line)
                    latest[data['t']] = data
                for data in latest.values():
                    self.telemetry(data, time.monotonic())
            if self.p['motion_enabled']:
                self.control(time.monotonic())
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            self.report(f'Connection/telemetry failure: {exc}')
            self.close()
            self.reset_connection()

    def close(self):
        if self.sock is not None:
            try:
                self.send(0.0, 0.0, publish=False)
            except OSError:
                pass
            self.sock.close()
            self.sock = None


def main(args=None):
    rclpy.init(args=args)
    node = UnoQController()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.close()
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == '__main__':
    main()
