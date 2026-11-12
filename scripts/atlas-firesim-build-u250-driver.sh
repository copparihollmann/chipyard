#!/usr/bin/env bash
# Build the U250 host driver from the exact 15-event Golden Gate header.
set -euo pipefail
task_root=${1:?as3 task root required}
tmp="$task_root/.tmp"
header="$tmp/goldengate-candidate/FireSim-generated.const.h"
firrtl="$tmp/atlas-profile-candidate.sfc.fir"
anno="$tmp/atlas-profile-candidate.anno.json"
for path in "$header" "$firrtl" "$anno"; do test -f "$path"; done
test "$(sha256sum "$header" | cut -d' ' -f1)" = 9224ed63f2a7ccb587c47f58dab46deeae1959cc7debaaf4e9f3c2b585ac690d
test "$(sha256sum "$firrtl" | cut -d' ' -f1)" = 8ce296c299214a9f0e390a88b61ab7a786d89ac114b7c6b4200da894b31d7abf
test "$(sha256sum "$anno" | cut -d' ' -f1)" = 1895ff3cd9bce33ff2f2dede39b89f5f2f2e8014846d0b22ce3e048f6fbc0465
source "$task_root/build-source/env.sh"
export TMPDIR="$tmp"
export JAVA_TOOL_OPTIONS="-Xmx24G -Xss8M -Djava.io.tmpdir=$tmp"
export CPATH="/scratch/copparihollmann/tasks/u250-indexer-as3-validation/dim16-env/include:${CPATH:-}"
cd "$task_root/build-source/sims/firesim/sim"
taskset -c 32-43 make -j4 \
  PLATFORM=xilinx_alveo_u250 \
  TARGET_PROJECT=firechip \
  TARGET_PROJECT_MAKEFRAG="$task_root/build-source/generators/firechip/chip/src/main/makefrag/firesim" \
  TARGET_CONFIG=FireSimEE290TetheredConfig \
  PLATFORM_CONFIG=FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config \
  GENERATED_DIR="$tmp/goldengate-candidate" \
  FIRRTL_FILE="$firrtl" ANNO_FILE="$anno" \
  -o "$firrtl" -o "$anno" xilinx_alveo_u250
driver="$task_root/build-source/sims/firesim/sim/output/xilinx_alveo_u250/xilinx_alveo_u250-firechip-FireSim-FireSimEE290TetheredConfig-FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config/FireSim-xilinx_alveo_u250"
test -x "$driver"
sha256sum "$driver"
