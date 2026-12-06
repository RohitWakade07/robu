#!/usr/bin/env bash
set -eo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/aam_ws/uno_q_env.sh"
uno_q_navigation_lock "$@"
uno_q_workspace
map="$UNO_Q_WORKSPACE/maps/uno_q_filtered_survey.yaml"
if [[ ! -r "$map" ]]; then
  map="$UNO_Q_WORKSPACE/maps/uno_q_survey.yaml"
fi
if [[ $# -gt 0 && "$1" != -* && "$1" != *:=* ]]; then
  map="$(realpath -e -- "$1")"
  shift
fi
uno_q_web_bridge "$@"
exec ros2 launch armsbot_navigation uno_q_navigation.launch.py mode:=amcl \
  "map:=$map" navigation:=dry_run "remote_gui:=${UNO_Q_REMOTE_GUI:-true}" \
  "wheel_radius:=${UNO_Q_WHEEL_RADIUS:-0.05}" "$@"
