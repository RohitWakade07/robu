#!/usr/bin/env bash
set -eo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/aam_ws/uno_q_env.sh"
uno_q_workspace
exec ros2 run armsbot_navigation waypoint_navigator "$@"
