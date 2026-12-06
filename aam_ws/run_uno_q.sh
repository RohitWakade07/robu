#!/usr/bin/env bash
# Build and start the PC-side ROS 2 TCP bridge and feedback controller.
set -eo pipefail
workspace_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
source /opt/ros/humble/setup.bash
cd "$workspace_dir"
colcon build --packages-select aamros
source install/setup.bash
exec ros2 run aamros uno_q_controller --ros-args -p "host:=${1:-192.168.29.249}"
