#!/usr/bin/env bash
# Launch the 50/25/15 MHz U250 build triplet together.
set -euo pipefail
task_dir=${1:?as3 task directory required}
proof=${2:?runtime qualification JSON required}
mode=${3:-qualified}
case "$mode" in qualified|--provisional) ;; *) echo "Unknown launch mode: $mode" >&2; exit 2;; esac

python3 - "$proof" "$mode" <<'PY'
import json, sys
p = json.load(open(sys.argv[1]))
if sys.argv[2] == '--provisional':
    required = (
        'fased_bridge_present', 'tsi_bridge_present',
        'atlas_core_hash_matched', 'goldengate_clean_profiled_passed',
        'fased_runtime_initialized',
    )
    if p.get('qualification_status') != 'provisional' or p.get('target_reads', 0) <= 0:
        raise SystemExit('Provisional gate needs positive FASED reads and explicit provisional status')
else:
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
compat_impl="$task_dir/build-source/scripts/atlas-firesim-vivado-implementation-2023.1.tcl"
test -f "$compat_impl"
compat_sha=$(sha256sum "$compat_impl" | awk '{print $1}')
original_impl_sha=226a40204c0a77c4e64a4abe8457baafe17171499c9f539e5a492279427379d9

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
  impl="$job/build/scripts/implementation.tcl"
  impl_sha=$(sha256sum "$impl" | awk '{print $1}')
  case "$impl_sha" in "$original_impl_sha"|"$compat_sha") ;; *)
    echo "Unexpected U250 implementation Tcl hash in $job: $impl_sha" >&2; exit 2;;
  esac
  cp "$compat_impl" "$impl"
  nohup "$worker" "$job" "$mhz" "$cpus" "$task_dir" "$mode" \
    > "$job/launcher.log" 2>&1 < /dev/null &
  printf '%s\n' "$!" > "$job/launcher.pid"
  printf 'launched host_mhz=%s pid=%s cpus=%s dir=%s\n' "$mhz" "$!" "$cpus" "$job"
done
