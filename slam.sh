#!/usr/bin/env bash
set -eo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/aam_ws/uno_q_env.sh"
uno_q_navigation_lock "$@"
uno_q_workspace
uno_q_web_bridge "$@"
exec ros2 launch armsbot_navigation uno_q_navigation.launch.py mode:=slam \
  mapping_teleop:=true "remote_gui:=${UNO_Q_REMOTE_GUI:-true}" \
  "wheel_radius:=${UNO_Q_WHEEL_RADIUS:-0.05}" "$@"
