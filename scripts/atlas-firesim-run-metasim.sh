#!/usr/bin/env bash
# Run one isolated clean or profiled Atlas FireSim metasim host ELF.
set -euo pipefail
task_dir=${1:?as3 task directory required}
run_name=${2:?run name required}
mode=${3:?candidate or clean required}
elf=${4:?host RISC-V ELF required}
sim_override=${5:-}
fased_profile_interval=${6:-10000}
[[ "$fased_profile_interval" =~ ^[0-9]+$ ]] && (( fased_profile_interval > 0 )) || {
  echo "Invalid FASED profile interval: $fased_profile_interval" >&2
  exit 2
}
case "$mode" in
  candidate) sim_cpus=32-47 ;;
  clean) sim_cpus=52-63 ;;
  *) echo "Unexpected metasim mode: $mode" >&2; exit 2;;
esac
test -f "$elf"
test -f "$task_dir/.tmp/ddr3-16g-4r-500mhz.plusargs"
run="$task_dir/.tmp/$run_name-$mode"
test ! -e "$run/started.txt"
mkdir -p "$run"
cd "$run"
source "$task_dir/build-source/env.sh"
export LD_LIBRARY_PATH=/scratch/copparihollmann/tasks/u250-indexer-as3-validation/dim16-env/lib:${LD_LIBRARY_PATH:-}
mapfile -t ddr3_args < "$task_dir/.tmp/ddr3-16g-4r-500mhz.plusargs"
sim=${sim_override:-$task_dir/.tmp/goldengate-$mode/VFireSim}
test -x "$sim"
args=(+permissive "${ddr3_args[@]}" "+profile-interval=$fased_profile_interval" +max-cycles=50000000
      +fesvr-step-size=128 "+uart-in0=/dev/null" "+uart-out0=$run/uart0.out")
if [[ "$mode" == candidate ]]; then
  args+=(+autocounter-readrate=1000 "+autocounter-filename-base=$run/atlas-auto-")
fi
args+=(+permissive-off "$elf")
printf '%q ' taskset -c "$sim_cpus" "$sim" "${args[@]}" > command.txt
printf '\n' >> command.txt
date -Is > started.txt
set +e
timeout 14400 taskset -c "$sim_cpus" "$sim" "${args[@]}" > sim.log 2>&1
rc=$?
set -e
printf '%s\n' "$rc" > sim.exit
date -Is > finished.txt
exit "$rc"
