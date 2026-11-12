#!/usr/bin/env bash
# Run one isolated U250 build on as3 with a 12-logical-CPU affinity.
set -euo pipefail
job_dir=${1:?job directory required}
mhz=${2:?frequency MHz required}
cpus=${3:?CPU affinity required}
task_dir=${4:?task directory required}
launch_mode=${5:-qualified}

case "$mhz:$cpus" in
  50:0-11|25:12-23|15:24-31,48-51) ;;
  *) echo "Unexpected U250 frequency/affinity pair: $mhz:$cpus" >&2; exit 2 ;;
esac

vivado_dir=/ecad/tools/xilinx/Vivado/2023.1/bin
export PATH="$vivado_dir:$PATH"
printf 'running\n' > "$job_dir/build.exit"
printf 'started=%s host_mhz=%s logical_cpus=%s launch_mode=%s\n' "$(date -Is)" "$mhz" "$cpus" "$launch_mode" > "$job_dir/status.txt"
set +e
taskset -c "$cpus" \
  "$task_dir/build-source/sims/firesim/platforms/xilinx_alveo_u250/build-bitstream.sh" \
  --cl_dir "$job_dir/build" --frequency "$mhz" --strategy CONGESTION --board au250 \
  > "$job_dir/build.log" 2>&1
rc=$?
set -e
printf '%s\n' "$rc" > "$job_dir/build.exit"
printf 'finished=%s exit=%s\n' "$(date -Is)" "$rc" >> "$job_dir/status.txt"
exit "$rc"
