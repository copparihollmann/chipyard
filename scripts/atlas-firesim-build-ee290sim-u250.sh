#!/usr/bin/env bash
# as3: Golden Gate + U250 driver for FireSimEE290SimConfig (direct AXI4 memory
# port -> FASED DDR3, passive 41-event observer), then stage and launch an
# isolated 15 MHz / 12-CPU Vivado job with the existing worker.
#
#   bash atlas-firesim-build-ee290sim-u250.sh /scratch/copparihollmann/tasks/atlas-firesim-u250
set -euo pipefail
task_dir=${1:?as3 task directory required}
tmp="$task_dir/.tmp/ee290sim"
firrtl="$tmp/atlas-ee290sim-observer.sfc.fir"
anno="$tmp/atlas-ee290sim-observer.anno.json"
generated="$tmp/goldengate"
output="$tmp/driver-output"
job="$task_dir/u250_15_ee290sim"
base="$task_dir/u250_15/build"
quint=xilinx_alveo_u250-firechip-FireSim-FireSimEE290SimConfig-FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config

test ! -e "$job"
python3 - "$tmp" <<'PY'
import hashlib, json, sys, pathlib
tmp = pathlib.Path(sys.argv[1])
m = json.loads((tmp / "atlas-ee290sim-observer-overlay.json").read_text())
sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
if (sha(tmp / "atlas-ee290sim-observer.sfc.fir") != m["firrtl_output_sha256"]
        or sha(tmp / "atlas-ee290sim-observer.anno.json") != m["annotations_output_sha256"]
        or len(m["event_labels"]) != 41 or m["topology"] != "direct"):
    raise SystemExit("EE290Sim observer FIRRTL/annotations differ from overlay manifest")
PY
grep -q "class FireSimEE290SimConfig" \
  "$task_dir/build-source/generators/firechip/chip/src/main/scala/TargetConfigs.scala"

mkdir -p "$generated" "$output"
source "$task_dir/build-source/env.sh"
export TMPDIR="$task_dir/.tmp"
export JAVA_TOOL_OPTIONS="-Xmx24G -Xss8M -Djava.io.tmpdir=$TMPDIR"
export CPATH="/scratch/copparihollmann/tasks/u250-indexer-as3-validation/dim16-env/include:${CPATH:-}"
printf 'running\n' > "$tmp/gg-driver.exit"
set +e
( cd "$task_dir/build-source/sims/firesim/sim" && taskset -c 32-43 make \
    PLATFORM=xilinx_alveo_u250 \
    TARGET_PROJECT=firechip \
    TARGET_PROJECT_MAKEFRAG="$task_dir/build-source/generators/firechip/chip/src/main/makefrag/firesim" \
    TARGET_CONFIG=FireSimEE290SimConfig \
    PLATFORM_CONFIG=FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config \
    GENERATED_DIR="$generated" OUTPUT_DIR="$output" \
    FIRRTL_FILE="$firrtl" ANNO_FILE="$anno" \
    -o "$firrtl" -o "$anno" xilinx_alveo_u250 ) > "$tmp/gg-driver.log" 2>&1
rc=$?
set -e
printf '%s\n' "$rc" > "$tmp/gg-driver.exit"
[ "$rc" -eq 0 ] || exit "$rc"

sv="$generated/FireSim-generated.sv"
hdr="$generated/FireSim-generated.const.h"
test -f "$sv" && test -f "$hdr"
# Sanity: single target, FASED + TSI bridges, Tacit sinks, Atlas observer events.
grep -q "FASEDMemoryTimingModel" "$hdr"
grep -q "tsibridge_t" "$hdr"
test "$(grep -o 'atlas_[a-z_0-9]*)ESC' "$hdr" | sort -u | wc -l)" -ge 41
grep -q "^module TraceSinkDMA" "$sv"
grep -q "^module TacitEncoder" "$sv"
! grep -q "^module ChipTop_1" "$sv"
driver="$output/FireSim-xilinx_alveo_u250"
test -x "$driver" || driver=$(find "$output" -name FireSim-xilinx_alveo_u250 -type f | head -1)
test -x "$driver"

mkdir -p "$job/build"
cp -a "$base/scripts" "$job/build/scripts"
cp -a "$base/design" "$job/build/design"
for f in FireSim-generated.sv FireSim-generated.defines.vh \
         FireSim-generated.synthesis.xdc FireSim-generated.implementation.xdc; do
  cp "$generated/$f" "$job/build/design/$f"
done
test "$(sha256sum "$job/build/scripts/implementation.tcl" | cut -d' ' -f1)" = \
  f8af309a0412488eeaafd8f09072a0082bfefd93da9b5158d575315989da7149
grep -qx 'set jobs 12' "$job/build/scripts/platform_env.tcl"
{
  printf 'variant=ee290sim_direct_axi4_fased_41event_run_bank\nhost_mhz=15\nlogical_cpus=24-31,48-51\nquintuplet=%s\n' "$quint"
  sha256sum "$tmp/atlas-ee290sim-observer-overlay.json" "$firrtl" "$anno" \
    "$job/build/design/FireSim-generated.sv" "$hdr" "$driver" \
    "$job/build/scripts/implementation.tcl" \
    "$task_dir/build-source/generators/firechip/chip/src/main/scala/TargetConfigs.scala"
} > "$job/input-manifest.txt"
worker="$task_dir/build-source/scripts/atlas-firesim-vivado-worker.sh"
nohup "$worker" "$job" 15 24-31,48-51 "$task_dir" ee290sim > "$job/launcher.log" 2>&1 < /dev/null &
printf '%s\n' "$!" > "$job/launcher.pid"
printf 'launched worker pid=%s job=%s\n' "$!" "$job"
