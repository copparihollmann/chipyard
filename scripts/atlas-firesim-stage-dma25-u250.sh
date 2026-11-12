#!/usr/bin/env bash
# Stage and launch the metasim-qualified 25-event Atlas DMA observer on U250.
set -euo pipefail

task_dir=${1:?as3 managed task directory required}
tmp="$task_dir/.tmp"
source_dir="$tmp/goldengate-dma"
base="$task_dir/u250_15/build"
job="$task_dir/u250_15_dma25"
test ! -e "$job"
test -f "$source_dir/FireSim-generated.sv"
test -f "$base/design/FireSim-generated.sv"
test "$(nproc)" -ge 24
test "$(awk '/MemAvailable:/ {print $2}' /proc/meminfo)" -ge $((100 * 1024 * 1024))
test "$(df -Pk "$task_dir" | awk 'NR==2 {print $4}')" -ge $((100 * 1024 * 1024))

python3 - "$tmp" <<'PY'
import hashlib, json, pathlib, sys
tmp = pathlib.Path(sys.argv[1])
sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
expected = {
    'atlas-clean-candidate.sfc.fir': '01a11e449385d5be1f6bbf5a7e529fc085d11775d66c3c82a9d06b74ca4767a2',
    'atlas-clean-candidate.anno.json': '59b21f2d90178f1fea616c788c9223bd20204ed3e5bd28258ff2cb00d674fac7',
    'atlas-profile-dma.sfc.fir': 'c92a906f96bf8624fb274a8b2f2f1d707eecead516692a6d2fe1006a88ef8c8a',
    'atlas-profile-dma.anno.json': '6ee4ec24343a18f834059721fb0493519ba16aba376d0e60736fc0a8fc5059f4',
    'goldengate-dma/FireSim-generated.sv': '11abaa2e0a983033ac0e5179519bfc7f35f9a3e7182b731adfdc7fb91efbf2e3',
    'goldengate-dma/FireSim-generated.const.h': 'bd0fd035c23696fe0a43022b99fd1a501b32479065676ec251b8d731703780ea',
}
for rel, digest in expected.items():
    if sha(tmp / rel) != digest:
        raise SystemExit(f'Pinned DMA observer input changed: {rel}')
manifest = json.loads((tmp / 'atlas-profile-dma-overlay.json').read_text())
if len(manifest['event_labels']) != 25 or not manifest['fased_bridge_present']:
    raise SystemExit('DMA observer does not have 25 passive events and FASED bridge')
if manifest['firrtl_input_sha256'] != expected['atlas-clean-candidate.sfc.fir']:
    raise SystemExit('Observer is not derived from exact clean source')
if manifest['firrtl_output_sha256'] != expected['atlas-profile-dma.sfc.fir']:
    raise SystemExit('Observer FIRRTL hash mismatch')
PY

mkdir -p "$job/build"
cp -a "$base/scripts" "$job/build/scripts"
cp -a "$base/design" "$job/build/design"
for file in FireSim-generated.sv FireSim-generated.defines.vh \
            FireSim-generated.synthesis.xdc FireSim-generated.implementation.xdc; do
  cp "$source_dir/$file" "$job/build/design/$file"
done
test "$(sha256sum "$job/build/scripts/implementation.tcl" | cut -d' ' -f1)" = \
  f8af309a0412488eeaafd8f09072a0082bfefd93da9b5158d575315989da7149
grep -qx 'set jobs 12' "$job/build/scripts/platform_env.tcl"
test "$(sha256sum "$job/build/design/FireSim-generated.sv" | cut -d' ' -f1)" = \
  11abaa2e0a983033ac0e5179519bfc7f35f9a3e7182b731adfdc7fb91efbf2e3
{
  printf 'variant=atlas_25event_dma_roi\nhost_mhz=15\nlogical_cpus=24-31,48-51\n'
  sha256sum "$tmp/atlas-profile-dma-overlay.json" \
    "$tmp/atlas-profile-dma.sfc.fir" \
    "$tmp/atlas-profile-dma.anno.json" \
    "$job/build/design/FireSim-generated.sv" \
    "$job/build/scripts/implementation.tcl"
} > "$job/input-manifest.txt"

worker="$task_dir/build-source/scripts/atlas-firesim-vivado-worker.sh"
test -x "$worker"
nohup "$worker" "$job" 15 24-31,48-51 "$task_dir" dma25 \
  > "$job/launcher.log" 2>&1 < /dev/null &
printf '%s\n' "$!" > "$job/launcher.pid"
printf 'launched pid=%s job=%s\n' "$!" "$job"
