#!/usr/bin/env bash
# Resume a synthesized U250 project after Vivado 2023.1 Tcl compatibility fix.
set -euo pipefail
job_dir=${1:?isolated job dir required}
mhz=${2:?host frequency MHz required}
cpus=${3:?CPU affinity required}
task_dir=${4:?as3 task directory required}
case "$mhz:$cpus" in
  50:0-11|25:12-23|15:24-31,48-51) ;;
  *) echo "Unexpected U250 frequency/affinity pair: $mhz:$cpus" >&2; exit 2;;
esac
test "$(cat "$job_dir/build.exit")" = 1
test -f "$job_dir/build/vivado_proj/firesim.runs/synth_1/overall_fpga_top.dcp"
test -f "$job_dir/build/scripts/implementation.tcl"
resume_tcl="$task_dir/build-source/scripts/atlas-firesim-vivado-resume-2023.1.tcl"
test -f "$resume_tcl"
printf 'running\n' > "$job_dir/resume.exit"
printf 'resume_started=%s host_mhz=%s logical_cpus=%s\n' "$(date -Is)" "$mhz" "$cpus" >> "$job_dir/status.txt"
set +e
taskset -c "$cpus" /ecad/tools/xilinx/Vivado/2023.1/bin/vivado \
  -mode batch -source "$resume_tcl" -tclargs "$job_dir/build" \
  > "$job_dir/resume.log" 2>&1
rc=$?
set -e
printf '%s\n' "$rc" > "$job_dir/resume.exit"
printf 'resume_finished=%s exit=%s\n' "$(date -Is)" "$rc" >> "$job_dir/status.txt"
exit "$rc"
