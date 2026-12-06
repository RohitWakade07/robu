# UNO Q ROS 2 controller

This PC-side node uses the supplied UNO Q Linux app on TCP 9000. It consumes
JSON ticks/imu telemetry and sends JSON twist commands. The deployed MCU
converts those commands to PWM. Control runs here at 20 Hz using encoder
speed feedback and gyro heading feedback with a configurable encoder heading
contribution. Existing router-socket robot_hardware_node supports the older
local deployment. Run the UNO Q node as the sole controller of this TCP link.

Build and run from the repository root.

```bash
source /opt/ros/humble/setup.bash
cd aam_ws
colcon build --packages-select aamros
source install/setup.bash
ros2 run aamros uno_q_controller --ros-args -p host:=192.168.29.249
```

Keep the robot stationary for the initial two-second gyro bias calibration.
The node then accepts fresh /cmd_vel commands. Publish continuously at 10 Hz.
Example forward command, after verifying wheel feedback directions and clearance.

```bash
ros2 topic pub -r 10 /cmd_vel geometry_msgs/msg/Twist '{linear: {x: 0.1}, angular: {z: 0.0}}'
```

Stopping the publisher expires its command after 0.3 seconds. An explicit stop
also acknowledges latched feedback faults.

```bash
ros2 topic pub --once /cmd_vel geometry_msgs/msg/Twist '{}'
```

Telemetry topics are /left_ticks, /right_ticks, /imu/data_raw.
Outgoing corrected commands appear on /uno_q/command and status changes on
/uno_q/status. A disconnect clears commands and requires fresh calibration.
Stale feedback, reversed wheel feedback and missing encoder movement stop drive.

## Configuration and physical verification

The supplied sketch specifies radius 0.1 m, separation 0.42 m and 5040 ticks/rev.
These are this node's defaults. Existing odometry uses radius 0.05 m and inverted
counts. Verify actual dimensions and set wheel_radius, left_sign and right_sign
accordingly. Positive signed counts must mean forward. Match odometry settings
before using its distances.

gyro_sign must give positive Z for counterclockwise rotation.
gyro_scale defaults to 1.0 to preserve transmitted units. The supplied MCU
divides raw gyro counts by 65.5 without configuring GYRO_CONFIG. If the MPU6050
is at its reset +/-250 degree/s range, set gyro_scale:=0.5. Check that range
before tuning heading gains. Stationary calibration removes constant bias,
including the MCU's existing bias subtraction.

speed_kp/ki/kd and heading_kp/ki/kd are starting gains, requiring hardware tuning.
Use left_feedforward and right_feedforward to compensate for differences in
wheel response. Both default to 1.0. Setting encoder_heading_weight to 0.0
uses the bias-corrected IMU gyro alone for heading while both wheel speed loops
continue to use their encoders.
Set `left_encoder_enabled:=false` to drive forward with the right encoder and
IMU. The right PID holds forward speed and the heading PID adjusts the left
motor command. The node stops if right-encoder or IMU feedback expires, the
right wheel stalls, or the heading error exceeds `max_heading_error` radians.
Wheel odometry requires both encoders.
max_speed is 0.15 m/s and max_wheel_command is 0.2 in the MCU's speed-command units.
The MCU's minimum PWM of 70 and estimated full-scale speed can cause low-speed
oscillation. Encoder sign verification should start with the wheels raised.

On the UNO Q's `hack` sketch, the motor direction inputs `IN3_L` and `IN4_L`
use A2 and A3, respectively. The NeoPixel output on A2 was removed so the
firmware drives A2 exclusively as a motor direction signal.
The sketch reverses the linear command at `set_twist` to match the robot's
forward direction. Send positive `x` for forward from both the manual remote
and ROS 2. The UNO Q launch defaults to positive encoder signs for this
firmware. Verify those signs on the hardware before closed-loop driving.

If port 9000 refuses connections or the Linux logs report that set_twist
is unavailable, check the App Lab project status on the UNO Q. Starting the
full hack App Lab project restored both the TCP connection and STM32 telemetry.
Live stationary encoder and IMU readings and gyro calibration were verified.
Physical straight-line performance still needs a drive test.

## Live map and route preview in the warehouse dashboard

Load ROS Humble and provide FastAPI and Uvicorn to the Python environment used
by the existing `wms_bridge` executable. These are included in
`backend/requirements.txt`. From `aam_ws`:

```bash
source /opt/ros/humble/setup.bash
colcon build --packages-select aamros armsbot_navigation
source install/setup.bash
ros2 launch armsbot_navigation uno_q_navigation.launch.py mode:=slam
```

Close the standalone LiDAR viewer and standalone controller before starting
navigation. The UNO Q app accepts one client per TCP port. The default launch
uses wheel feedback for odometry and sends only zero-twist stops while planning.
The default chassis footprint is 0.50 × 0.45 m, centered on `base_link`, with
the LiDAR estimated at `laser_x=0.20` m, `laser_y=0` and `laser_yaw=0`.
Set these to the measured mount and use `robot_front`, `robot_rear`, and
`robot_half_width` to match the chassis with the actuator stowed. Verify
`wheel_radius`, `left_sign` and `right_sign` before mapping as the robot moves.
The LiDAR bridge masks returns inside the chassis, including the camera and
rear actuator. Blocked scan bins remain unknown. Build a new map to remove
self-returns recorded in earlier maps.

Set `ROS_BRIDGE_URL=http://127.0.0.1:8005` in the WMS backend environment and
start the backend and frontend as usual. On **Warehouse Map**, the **Live robot
map** card updates once per second and shows the localized robot pose in yellow.
The dashed purple trail shows where the robot has driven. In SLAM it comes
from the corrected scan poses, so it stays aligned when the map is refined.
In AMCL it shows poses recorded during the current dashboard bridge session.
Select a free cell and choose **Calculate route** to preview a Nav2 path.
For a backend on a separate host or in a container, set `ROS_BRIDGE_URL` to a
reachable bridge address and use `web_bind` to bind to the appropriate interface.

To survey a larger area, start `./slam.sh` from the repository root. It
opens the **UNO Q ROS Remote** on the PC along with SLAM and the dashboard
bridge. For headless use, add `remote_gui:=false`. To reopen the remote
from the same ROS environment and domain, run this from `aam_ws`:

```bash
python3 src/aamros/aamros/uno_q_remote.py --mapping
```

Use the hold-to-drive controls to move slowly past walls and around corners.
Revisiting the starting area gives SLAM a chance to recognize a loop.
The same LiDAR stop zone guards the mapping remote and Nav2 waypoint commands.

Save the built occupancy grid while SLAM is running:

```bash
ros2 run nav2_map_server map_saver_cli -f /absolute/path/warehouse
```

Stop the SLAM launch, then start AMCL with the saved YAML and keep its image
file next to it:

```bash
ros2 launch armsbot_navigation uno_q_navigation.launch.py mode:=amcl map:=/absolute/path/warehouse.yaml
```

In the live map card, choose **Set initial pose**, select the robot's actual
position, enter its heading in degrees, and publish the pose. The planner
becomes available once AMCL reports a map pose. SLAM and AMCL each publish the
map-to-odom transform in their respective mode, so run one mode at a time.

## Follow a list of waypoints from the PC

The WMS backend also accepts an ordered waypoint list at
`POST /api/v1/robot-communication/navigation/waypoints` for administrators and
warehouse operators. Set the same `WMS_NAVIGATION_TOKEN` in the backend and
ROS bridge environments, and point the backend's `ROS_BRIDGE_URL` at the bridge.
Use the frame returned by `GET /api/v1/robot-communication/navigation/map`.
Coordinates are in meters and yaw is in radians. A request body looks like this:

```json
{"frame":"map","waypoints":[{"x":0.5,"y":0.0,"yaw":0},{"x":0.5,"y":0.5,"yaw":1.57}]}
```

Once the map, localization, and Nav2 are ready, a valid command returns
`202 Accepted` with a Nav2 goal ID and waypoint count. This acknowledges
submission. For a motor-disabled check, start AMCL with `navigation:=dry_run`.

Run these from the repository root. Stop the active SLAM or AMCL launch
with Ctrl+C before switching modes so the UNO Q can hand over its TCP
connections. The launchers refuse to start a second navigation stack.

```bash
./slam.sh
./amcl.sh
./waypoint.sh --point 0.5,0.0,0 --point 0.5,0.5,90
```

`./amcl.sh` loads the filtered survey by default and starts with motor output
disabled. Both launchers open the same ROS remote and use the same scan,
odometry, and guarded motor topics. Pass a YAML path to load a different survey.
For a supervised drive,
start `./amcl.sh navigation:=execute`, set the initial pose in the dashboard,
then run `./waypoint.sh` with actual free-space coordinates. The coordinates
above illustrate the argument format. The launchers use the local ROS domain
117 unless `UNO_Q_ROS_DOMAIN_ID` is set, and the 0.05 m wheel-radius estimate unless
`UNO_Q_WHEEL_RADIUS` is set.

The UNO Q streams feedback and applies motor commands. SLAM Toolbox, AMCL,
Nav2, the waypoint client and the motor feedback controller run on this PC.
In `navigation:=dry_run`, Nav2 accepts a waypoint list and publishes velocity
commands while the motor bridge stays stopped. In `navigation:=execute`, the
controller checks its rectangular footprint against live obstacle data. NavFn
A* plans on the inflated global costmap. A command mux selects the remote
or Nav2 as the source for the collision monitor. The monitor sends the result
to the bridge on `/uno_q/guarded_cmd_vel`. The bridge stops on stale scan,
encoder, IMU or velocity commands. The dashboard previews routes and sets AMCL's
initial pose.

During an execute launch, the waypoint client selects Nav2 control. The
remote can take manual control once the current waypoint has ended or been
canceled. Pressing **Stop** in Nav2 control blocks motor output until control
is selected again. Cancel the active waypoint with Ctrl+C before reselecting.

In a local-only Cyclone DDS setup, source this in **both** ROS terminals so
there are enough participant slots for the full Nav2 stack and the client:

```bash
export ROS_LOCALHOST_ONLY=1
export CYCLONEDDS_URI='<CycloneDDS><Domain><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>60</MaxAutoParticipantIndex></Discovery></Domain></CycloneDDS>'
```

Stop any existing UNO Q mapping or preview launch before starting this launch.
Use the surveyed map and set the initial pose through the dashboard.

```bash
ros2 launch armsbot_navigation uno_q_navigation.launch.py mode:=amcl \
  navigation:=dry_run map:="$PWD/maps/uno_q_survey.yaml"
```

After verifying localization, submit an ordered list of points on known free
space. The coordinates below illustrate the command format and are not survey
targets. Each point uses map X and Y in metres, then yaw in degrees.

```bash
ros2 run armsbot_navigation waypoint_navigator \
  --point 0.5,0.0,0 --point 0.5,0.5,90
```

The waypoint client cancels the mission on Ctrl+C or timeout. Use
`navigation:=execute` for supervised hardware trials once the wheel radius,
LiDAR mounting offsets, and heading convention have been confirmed.
