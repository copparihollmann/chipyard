#!/usr/bin/env bash
# Launch the 50/25/15 MHz U250 build triplet together after runtime gates pass.
set -euo pipefail
task_dir=${1:?as3 task directory required}
proof=${2:?runtime qualification JSON required}

python3 - "$proof" <<'PY'
import json, sys
p = json.load(open(sys.argv[1]))
required = (
    'fased_bridge_present', 'traffic_reaches_bridge', 'timing_model_applied',
    'atlas_roi_parity', 'clean_profile_parity', 'output_parity',
)
missing = [key for key in required if p.get(key) is not True]
if missing:
    raise SystemExit('Vivado launch gate failed: ' + ', '.join(missing))
PY

test -x /ecad/tools/xilinx/Vivado/2023.1/bin/vivado
test "$(nproc)" -ge 36
available_kib=$(awk '/MemAvailable:/ {print $2}' /proc/meminfo)
test "$available_kib" -ge $((120 * 1024 * 1024))
available_disk_kib=$(df -Pk "$task_dir" | awk 'NR==2 {print $4}')
test "$available_disk_kib" -ge $((100 * 1024 * 1024))
worker="$task_dir/build-source/scripts/atlas-firesim-vivado-worker.sh"
test -x "$worker"

for pair in 50:0-11 25:12-23 15:24-31,48-51; do
  mhz=${pair%%:*}
  cpus=${pair#*:}
  job="$task_dir/u250_$mhz"
  test -f "$job/build/design/FireSim-generated.sv"
  test -f "$job/build/design/FireSim-generated.defines.vh"
  test -f "$job/build/design/FireSim-generated.synthesis.xdc"
  test -f "$job/build/design/FireSim-generated.implementation.xdc"
  grep -qx 'set jobs 12' "$job/build/scripts/platform_env.tcl"
  test ! -e "$job/build.exit"
  nohup "$worker" "$job" "$mhz" "$cpus" "$task_dir" \
    > "$job/launcher.log" 2>&1 < /dev/null &
  printf '%s\n' "$!" > "$job/launcher.pid"
  printf 'launched host_mhz=%s pid=%s cpus=%s dir=%s\n' "$mhz" "$!" "$cpus" "$job"
done
