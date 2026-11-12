#!/usr/bin/env bash
# Build an isolated metasim with passive Atlas DMA events; leave U250 runs alone.
set -euo pipefail
task_root=${1:?as3 task root required}
tmp="$task_root/.tmp"
firrtl="$tmp/atlas-profile-dma.sfc.fir"
annotations="$tmp/atlas-profile-dma.anno.json"
manifest="$tmp/atlas-profile-dma-overlay.json"
output="$tmp/goldengate-dma"
mkdir -p "$output"

python3 - "$tmp" "$firrtl" "$annotations" "$manifest" <<'PY'
import hashlib, json, sys
from pathlib import Path
tmp, firrtl, annotations, manifest = map(Path, sys.argv[1:])
data = json.loads(manifest.read_text())
sha = lambda path: hashlib.sha256(path.read_bytes()).hexdigest()
if sha(tmp / "atlas-clean-candidate.sfc.fir") != "01a11e449385d5be1f6bbf5a7e529fc085d11775d66c3c82a9d06b74ca4767a2":
    raise SystemExit("Pinned uninstrumented FIRRTL changed")
if data["firrtl_output_sha256"] != sha(firrtl) or data["annotations_output_sha256"] != sha(annotations):
    raise SystemExit("DMA observer FIRRTL or annotations changed")
if len(data["event_labels"]) != 25 or data["dma_event_semantics"]["a_beat_bytes"] != 32:
    raise SystemExit("Expected 25 passive Atlas events with 32-byte DMA accounting")
PY

source "$task_root/build-source/env.sh"
export VERILATOR_ROOT="$tmp/verilator-root"
export JAVA_TOOL_OPTIONS="-Xmx24G -Xss8M -Djava.io.tmpdir=$tmp"
export CPATH="/scratch/copparihollmann/tasks/u250-indexer-as3-validation/dim16-env/include:${CPATH:-}"
cd "$task_root/build-source/sims/firesim/sim"
taskset -c 32-47 make \
  PLATFORM=xilinx_alveo_u250 \
  TARGET_PROJECT=firechip \
  TARGET_PROJECT_MAKEFRAG="$task_root/build-source/generators/firechip/chip/src/main/makefrag/firesim" \
  TARGET_CONFIG=FireSimEE290TetheredConfig \
  PLATFORM_CONFIG=FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config \
  GENERATED_DIR="$output" \
  FIRRTL_FILE="$firrtl" \
  ANNO_FILE="$annotations" \
  EXTRA_VERILATOR_FLAGS='--assert -Wno-UNSIGNED -Wno-LATCH' \
  -o "$firrtl" -o "$annotations" verilator

python3 - "$output" <<'PY'
import hashlib, sys
from pathlib import Path
out = Path(sys.argv[1])
binary = out / "VFireSim"
if not binary.is_file():
    raise SystemExit("DMA-event VFireSim absent")
print("VFireSim_SHA256", hashlib.sha256(binary.read_bytes()).hexdigest())
PY
