"""Hold-to-drive desktop remote for the UNO Q control server."""
import argparse
import errno
import json
import select
import socket
import time
import tkinter as tk


STOP = b'{"t":"twist","x":0.0,"z":0.0}\n'
TICK_MS = 50
# The STM32 maps 0.50 m/s wheel commands to full PWM.
MAX_WHEEL_COMMAND = 0.50
WHEEL_SEPARATION = 0.42
MOTIONS = {
    'forward': (1, 0), 'reverse': (-1, 0),
    'left': (0, 1), 'right': (0, -1),
}
KEYS = {'w': 'forward', 'up': 'forward', 's': 'reverse', 'down': 'reverse',
        'a': 'left', 'left': 'left', 'd': 'right', 'right': 'right'}


class Remote:
    def __init__(self, root, host, port, *, mapping=False):
        self.root = root
        self.address = host, port
        self.socket = None
        self.connecting = False
        self.retry_at = 0.0
        self.buffer = b''
        self.feedback_at = {}
        self.held = None
        self.next_send = 0.0
        self.keys_down = set()
        self.key_releases = {}

        root.configure(bg='#142033', padx=22, pady=18)
        self.status = tk.StringVar(value='Connecting…')
        self.telemetry = tk.StringVar(value='Waiting for encoder and IMU feedback')
        self.speed = tk.DoubleVar(value=0.12 if mapping else 0.25)
        self.turn_rate = tk.DoubleVar(value=0.9 if mapping else 1.2)
        self.swap_steering = tk.BooleanVar(value=True)
        title = 'UNO Q ROS Remote' if mapping else 'UNO Q Remote'
        root.title(title)
        self.label(title, font=('Sans', 22, 'bold')).pack(anchor='w')
        self.label(textvariable=self.status).pack(anchor='w', pady=(5, 2))
        self.label(textvariable=self.telemetry).pack(anchor='w', pady=(0, 16))
        controls = tk.Frame(root, bg='#142033')
        controls.pack()
        for name, text, row, col in (
            ('forward', 'Forward  W', 0, 1), ('left', 'Left  A', 1, 0),
            ('right', 'Right  D', 1, 2), ('reverse', 'Reverse  S', 2, 1),
        ):
            button = tk.Button(controls, text=text, width=12, height=2, takefocus=False)
            button.grid(row=row, column=col, padx=4, pady=4)
            button.bind('<ButtonPress-1>', lambda event, motion=name: self.hold(motion, 'mouse'))
            button.bind('<Leave>', lambda event: self.release('mouse'))
        tk.Button(controls, text='STOP  Space', width=12, height=2,
                  bg='#bd3c43', fg='white', command=self.stop_clicked).grid(row=1, column=1)
        self.slider('Drive speed command (m/s)', self.speed, 0.05,
                    0.15 if mapping else MAX_WHEEL_COMMAND, 0.01)
        self.slider('Turn rate command (rad/s)', self.turn_rate, 0.3,
                    1.0 if mapping else 2 * MAX_WHEEL_COMMAND / WHEEL_SEPARATION, 0.05)
        tk.Checkbutton(root, text='Reverse steering', variable=self.swap_steering,
                       command=self.stop).pack(anchor='w', pady=(6, 0))
        root.bind_all('<ButtonRelease-1>', lambda event: self.release('mouse'))
        root.bind('<KeyPress>', self.key_down)
        root.bind('<KeyRelease>', self.key_up)
        root.bind('<FocusOut>', lambda event: self.stop())
        root.bind('<Unmap>', lambda event: self.stop())
        root.protocol('WM_DELETE_WINDOW', self.close)
        root.after(TICK_MS, self.tick)

    def label(self, text=None, **options):
        return tk.Label(self.root, text=text, bg='#142033', fg='#f1f5f9', **options)

    def slider(self, text, value, low, high, step):
        tk.Scale(self.root, label=text, variable=value, from_=low, to=high,
                 resolution=step, orient='horizontal', bg='#142033',
                 fg='#f1f5f9', highlightthickness=0).pack(fill='x', pady=(6, 0))

    def key_down(self, event):
        key = event.keysym.lower()
        if key in ('space', 'escape'):
            self.stop_clicked()
            return 'break'
        if key in KEYS:
            if key in self.key_releases:
                self.root.after_cancel(self.key_releases.pop(key))
            if key not in self.keys_down:
                self.keys_down.add(key)
                self.hold(KEYS[key], key)
            return 'break'

    def key_up(self, event):
        key = event.keysym.lower()
        if key in KEYS:
            if key not in self.key_releases:
                # X11 auto-repeat can emit a release immediately before its next press.
                self.key_releases[key] = self.root.after(40, self.finish_key_release, key)
            return 'break'

    def finish_key_release(self, key):
        self.key_releases.pop(key, None)
        self.keys_down.discard(key)
        self.release(key)

    def hold(self, motion, source):
        if self.feedback_ready(time.monotonic()):
            self.held = motion, source

    def release(self, source):
        if self.held and self.held[1] == source:
            self.stop()

    def stop(self):
        self.held = None
        if self.socket is not None and not self.connecting:
            try:
                self.socket.sendall(STOP)
            except OSError:
                self.disconnect()

    def stop_clicked(self):
        self.stop()

    def disconnect(self):
        if self.socket is not None:
            self.socket.close()
        self.socket = None
        self.connecting = False
        self.buffer = b''
        self.feedback_at.clear()
        self.held = None
        self.retry_at = time.monotonic() + 1.0

    def connect(self, now):
        if self.socket is None and now >= self.retry_at:
            self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.socket.setblocking(False)
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            code = self.socket.connect_ex(self.address)
            if code not in (0, errno.EINPROGRESS, errno.EWOULDBLOCK):
                raise OSError(code, 'UNO Q connection failed')
            self.connecting = True
            self.connect_deadline = now + 2.0
        if self.connecting:
            if select.select([], [self.socket], [], 0)[1]:
                error = self.socket.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if error:
                    raise OSError(error, 'UNO Q connection failed')
                self.connecting = False
                self.stop()
            elif now >= self.connect_deadline:
                raise TimeoutError('UNO Q connection timed out')

    def read_feedback(self, now):
        if not select.select([self.socket], [], [], 0)[0]:
            return
        data = self.socket.recv(16384)
        if not data:
            raise ConnectionError('UNO Q disconnected')
        self.buffer += data
        if len(self.buffer) > 65536:
            raise ValueError('Telemetry buffer limit exceeded')
        while b'\n' in self.buffer:
            line, self.buffer = self.buffer.split(b'\n', 1)
            message = json.loads(line)
            kind = message.get('t')
            if kind == 'ticks':
                self.ticks = int(message['l']), int(message['r'])
            elif kind == 'imu':
                self.gyro = float(message['gz'])
            elif kind == 'imu_err':
                self.feedback_at.pop('imu', None)
                continue
            else:
                continue
            self.feedback_at[kind] = now

    def feedback_ready(self, now):
        return all(now - self.feedback_at.get(kind, -float('inf')) < 0.35
                   for kind in ('ticks', 'imu'))

    def show_controls(self, now):
        self.telemetry.set(
            f'Encoder L/R  {self.ticks[0]} / {self.ticks[1]}    Gyro Z  {self.gyro:+.3f} rad/s')
        if not self.held:
            self.status.set('Connected · Ready')
            return
        motion = self.held[0]
        self.status.set(f'Driving {motion}')
        if now >= self.next_send:
            v, w = MOTIONS[motion]
            turn_sign = -1 if self.swap_steering.get() else 1
            self.send_motion(v * self.speed.get(), w * turn_sign * self.turn_rate.get())
            self.next_send = now + 0.1

    def send_motion(self, linear, angular):
        message = {'t': 'twist', 'x': linear, 'z': angular}
        self.socket.sendall((json.dumps(message) + '\n').encode())

    def tick(self):
        now = time.monotonic()
        try:
            self.connect(now)
            if self.socket is not None and not self.connecting:
                self.read_feedback(now)
                if self.feedback_ready(now):
                    self.show_controls(now)
                else:
                    if self.held:
                        self.stop()
                    self.status.set('Connected · Waiting for fresh feedback')
                    self.telemetry.set('Waiting for encoder and IMU feedback')
            else:
                self.status.set('Connecting to UNO Q…')
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            self.status.set(f'Link unavailable · {error}')
            self.telemetry.set('Waiting for encoder and IMU feedback')
            self.stop()
            self.disconnect()
        self.root.after(TICK_MS, self.tick)

    def close(self):
        self.stop()
        self.disconnect()
        self.root.destroy()


class MappingRemote(Remote):
    def __init__(self, root):
        import rclpy
        from geometry_msgs.msg import Twist
        from sensor_msgs.msg import Imu, LaserScan
        from std_msgs.msg import Int32, String
        from std_srvs.srv import SetBool, Trigger
        from rclpy.qos import DurabilityPolicy, QoSProfile, qos_profile_sensor_data

        self.ros = rclpy
        self.twist = Twist
        self.select_request = SetBool.Request
        self.stop_request = Trigger.Request
        rclpy.init()
        self.node = rclpy.create_node('uno_q_mapping_remote')
        self.publisher = self.node.create_publisher(Twist, '/uno_q/mapping_cmd_vel', 1)
        super().__init__(root, None, None, mapping=True)
        self.control_source = None
        self.control_notice = tk.StringVar(value='')
        self.select_manual = self.node.create_client(SetBool, '/uno_q/select_manual_control')
        self.stop_motion = self.node.create_client(Trigger, '/uno_q/stop_motion')
        self.node.create_subscription(
            String, '/uno_q/drive_source', self.on_source,
            QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL))
        self.manual_button = tk.Button(root, text='Take manual control', command=self.take_control)
        self.manual_button.pack(anchor='w', pady=(8, 0))
        self.label(textvariable=self.control_notice, wraplength=400, justify='left').pack(anchor='w')
        self.ticks = [0, 0]
        for index, topic in enumerate(('/left_ticks', '/right_ticks')):
            self.node.create_subscription(
                Int32, topic, lambda message, i=index: self.on_ticks(message, i), 1)
        self.node.create_subscription(Imu, '/imu/data_raw', self.on_imu, 1)
        self.node.create_subscription(LaserScan, '/scan', self.on_scan, qos_profile_sensor_data)

    def on_ticks(self, message, index):
        self.ticks[index] = message.data
        self.feedback_at[index] = time.monotonic()

    def on_imu(self, message):
        self.gyro = message.angular_velocity.z
        self.feedback_at['imu'] = time.monotonic()

    def on_scan(self, _):
        self.feedback_at['scan'] = time.monotonic()

    def on_source(self, message):
        self.control_source = message.data
        if self.control_source != 'manual':
            self.held = None

    def control_reply(self, future):
        self.control_notice.set(future.result().message)

    def take_control(self):
        if self.select_manual.service_is_ready():
            request = self.select_request(data=True)
            self.select_manual.call_async(request).add_done_callback(self.control_reply)

    def stop_clicked(self):
        self.stop()
        if self.ros.ok() and self.control_source == 'nav' and self.stop_motion.service_is_ready():
            self.stop_motion.call_async(self.stop_request()).add_done_callback(self.control_reply)

    def feedback_ready(self, now):
        return (self.control_source in (None, 'manual') and
                self.publisher.get_subscription_count() > 0 and
                all(now - self.feedback_at.get(kind, -float('inf')) < 0.35
                    for kind in (0, 1, 'imu', 'scan')))

    def send_motion(self, linear, angular):
        message = self.twist()
        message.linear.x, message.angular.z = float(linear), float(angular)
        self.publisher.publish(message)

    def tick(self):
        if not self.ros.ok():
            self.root.destroy()
            return
        for _ in range(8):
            self.ros.spin_once(self.node, timeout_sec=0.0)
        now = time.monotonic()
        self.manual_button.configure(state='normal' if self.select_manual.service_is_ready()
                                     and self.control_source != 'manual' else 'disabled')
        if self.feedback_ready(now):
            self.show_controls(now)
        elif self.control_source in ('nav', 'stopped'):
            self.status.set('Nav2 control selected' if self.control_source == 'nav' else 'Drive stopped')
            self.telemetry.set('Take manual control when there is no active waypoint.')
        else:
            if self.held:
                self.stop()
            self.status.set('Waiting for the ROS mapping controller and LiDAR')
            self.telemetry.set('Drive controls need fresh encoder, IMU, and LiDAR data')
        self.root.after(TICK_MS, self.tick)

    def stop(self):
        self.held = None
        if self.ros.ok():
            self.send_motion(0.0, 0.0)

    def close(self):
        self.stop()
        self.node.destroy_node()
        if self.ros.ok():
            self.ros.shutdown()
        self.root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--host', default='192.168.29.249')
    parser.add_argument('--port', type=int, default=9000)
    parser.add_argument('--mapping', action='store_true', help='Drive through the ROS SLAM stack')
    args, extra = parser.parse_known_args()
    if extra and (not args.mapping or extra[0] != '--ros-args'):
        parser.error(f'unrecognized arguments: {" ".join(extra)}')
    root = tk.Tk()
    if args.mapping:
        MappingRemote(root)
    else:
        Remote(root, socket.gethostbyname(args.host), args.port)
    root.mainloop()


if __name__ == '__main__':
    main()
