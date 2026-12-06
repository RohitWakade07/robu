#!/usr/bin/env bash
# Shared ROS setup for the UNO Q launchers. Source this file.
UNO_Q_WORKSPACE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
UNO_Q_ROS_SETUP="${UNO_Q_ROS_SETUP:-/opt/ros/humble/setup.bash}"
if [[ ! -r "$UNO_Q_ROS_SETUP" ]]; then
  printf 'ROS 2 setup file not found at %s\n' "$UNO_Q_ROS_SETUP" >&2
  exit 1
fi
source "$UNO_Q_ROS_SETUP"
export ROS_DOMAIN_ID="${UNO_Q_ROS_DOMAIN_ID:-117}"
export ROS_LOCALHOST_ONLY="${UNO_Q_ROS_LOCALHOST_ONLY:-1}"
export ROS_LOG_DIR="${ROS_LOG_DIR:-$UNO_Q_WORKSPACE/log/ros}"
export CYCLONEDDS_URI="${CYCLONEDDS_URI:-<CycloneDDS><Domain><Discovery><ParticipantIndex>auto</ParticipantIndex><MaxAutoParticipantIndex>60</MaxAutoParticipantIndex></Discovery></Domain></CycloneDDS>}"
mkdir -p -- "$ROS_LOG_DIR"

uno_q_navigation_lock() {
  for arg in "$@"; do
    if [[ "$arg" == --show-args || "$arg" == --help || "$arg" == -h ]]; then
      return
    fi
  done
  mkdir -p -- "$UNO_Q_WORKSPACE/log"
  exec {uno_q_navigation_fd}>"$UNO_Q_WORKSPACE/log/uno-q-navigation.lock"
  if ! flock -n "$uno_q_navigation_fd"; then
    printf '%s\n' 'A UNO Q SLAM or AMCL launcher is already running. Stop it with Ctrl+C before switching modes.' >&2
    exit 1
  fi
}

uno_q_workspace() {
  if [[ ! -x "$UNO_Q_WORKSPACE/install/armsbot_navigation/lib/armsbot_navigation/waypoint_navigator" ||
        ! -x "$UNO_Q_WORKSPACE/install/aamros/lib/aamros/uno_q_command_mux" ]]; then
    (cd -- "$UNO_Q_WORKSPACE" && colcon build --packages-select aamros armsbot_navigation)
  fi
  source "$UNO_Q_WORKSPACE/install/setup.bash"
}

uno_q_web_bridge() {
  for arg in "$@"; do
    if [[ "$arg" == web_bridge:=false || "$arg" == --show-args ]]; then
      return
    fi
  done
  if python3 -c 'import fastapi, uvicorn' 2>/dev/null; then
    return
  fi
  local bridge_env="${UNO_Q_BRIDGE_VENV:-$UNO_Q_WORKSPACE/.venv}"
  if [[ ! -x "$bridge_env/bin/python" ]]; then
    python3 -m venv --system-site-packages "$bridge_env"
  fi
  if ! "$bridge_env/bin/python" -c 'import fastapi, uvicorn' 2>/dev/null; then
    "$bridge_env/bin/python" -m pip install 'fastapi==0.115.6' 'uvicorn==0.34.0'
  fi
  local bridge_packages
  bridge_packages="$("$bridge_env/bin/python" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
  export PYTHONPATH="$bridge_packages${PYTHONPATH:+:$PYTHONPATH}"
}
