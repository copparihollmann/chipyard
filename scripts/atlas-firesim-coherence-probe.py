#!/usr/bin/env python3
"""Build a host ELF testing host-cache/Atlas-DMA coherence with the K64 program.

The generated C application stages every launch through host ``memcpy`` into
the Atlas DRAM window and reads results back, so a full-application runner
must know whether chip host-core cached stores are visible to Atlas DMA reads
and whether Atlas DMA writes invalidate host cache lines. This probe reuses
the unchanged compiler K64 program (qualified on DMA25 by job 4067) but:

* the DRAM input window is PT_LOADed with 0x5A garbage; the host writes the
  real panels with ordinary cached stores right before launch (phase 1);
* the host reads the output sentinel into its cache before each launch;
* phase 2 dirties every output line with cached sentinel stores, relaunches,
  and reads back again.

UART ``C`` records report per-phase DBG1, C01, output and input mismatch
counts and the host mcycle interval; ``D`` means both phases exact.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path


IDE_REVISION = "6e01715bea3e4a4015138e9583e40caa08205408"
TOOLCHAIN = Path("/scratch2/agustin/chipyard/.conda-env/riscv-tools/bin")
MANIFEST_SHA = "82e290c4c94f9dca8d9f5f29ec96922dee13be09eaf7763f556198992978cee7"
LAYOUT = (("activation_panel_0", 0x90000000, 2048), ("weight_panel_0", 0x90000800, 1024),
          ("activation_panel_1", 0x90001000, 2048), ("weight_panel_1", 0x90001800, 1024))
IN_BASE, IN_BYTES = 0x90000000, 0x2000
OUT_BASE, OUT_BYTES = 0x90040000, 2048


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str], env: dict[str, str] | None = None) -> str:
    return subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          check=True, env=env).stdout


def array(name: str, data: bytes) -> str:
    values = [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]
    rows = ["  " + ", ".join(f"0x{v:08x}u" for v in values[i:i + 8]) for i in range(0, len(values), 8)]
    return f"static const uint32_t {name}[{len(values)}] = {{\n" + ",\n".join(rows) + "\n};\n"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--ide-source", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    args = p.parse_args()
    out = args.out_dir.resolve()
    if out.exists():
        p.error("output directory must be fresh")
    if sha(args.manifest) != MANIFEST_SHA:
        raise ValueError("K64 compiler manifest differs")
    manifest = json.loads(args.manifest.read_text())
    folder = args.manifest.parent
    program = folder / manifest["program"]["path"]
    if sha(program) != manifest["program"]["sha256"]:
        raise ValueError("K64 program differs")
    regions = {r["name"]: r for r in manifest["dram_write_regions"]}
    blobs = {}
    for name, addr, size in LAYOUT:
        r = regions[name]
        data = (folder / r["path"]).read_bytes()
        if r["physical_address"] != addr or len(data) != size or sha(folder / r["path"]) != r["sha256"]:
            raise ValueError(f"K64 panel changed: {name}")
        blobs[name] = data
    expected = folder / manifest["expected_output"]["path"]
    if sha(expected) != manifest["expected_output"]["sha256"] \
            or manifest["expected_output"]["physical_address"] != OUT_BASE:
        raise ValueError("K64 oracle differs")
    if run(["git", "-C", str(args.ide_source), "rev-parse", "HEAD"]).strip() != IDE_REVISION:
        raise ValueError("Baremetal-IDE source differs from taped-out Chipyard submodule")
    out.mkdir(parents=True)
    consts = array("program_image", program.read_bytes()) + array("expected_output", expected.read_bytes())
    consts += "".join(array(f"ref_{name}", blobs[name]) for name, _, _ in LAYOUT)
    stage = "\n".join(
        f"  for (uint32_t j=0;j<{size // 4}u;++j) "
        f"((volatile uint32_t *)0x{addr:x}u)[j]=ref_{name}[j];" for name, addr, size in LAYOUT)
    incheck = "\n".join(
        f"  for (uint32_t j=0;j<{size // 4}u;++j) "
        f"if (((volatile uint32_t *)0x{addr:x}u)[j]!=ref_{name}[j]) ++bad;" for name, addr, size in LAYOUT)
    c = r'''#include <stdint.h>
#define CTRL ((uintptr_t)0x00040000u)
#define IMEM ((uintptr_t)0x00020000u)
#define OUT ((volatile uint32_t *)0x90040000u)
static inline uint32_t rd(uintptr_t a) { return *(volatile uint32_t *)a; }
static inline void wr(uintptr_t a,uint32_t v) { *(volatile uint32_t *)a=v; }
static inline uint64_t cycle(void) { uint64_t n; __asm__ volatile("rdcycle %0" : "=r"(n)); return n; }
static void tx(char c) { const uintptr_t u=0x10020000u;
  for (unsigned i=0;i<100000u;++i) if (!(rd(u)&0x80000000u)) break;
  wr(u,(uint32_t)(unsigned char)c); }
static void begin(char c) { const uintptr_t u=0x10020000u; wr(u+0x18u,4340u); wr(u+0x08u,1u); tx(c); }
static void h32(uint32_t x) { const char d[]="0123456789abcdef";
  for (int n=28;n>=0;n-=4) tx(d[(x>>n)&15]); }
''' + consts + '''
__attribute__((used, section(".dram_k64_in"), aligned(4096))) volatile uint8_t garbage_in[''' + str(IN_BYTES) + '''] = { [0 ... ''' + str(IN_BYTES - 1) + '''] = 0x5a };
__attribute__((used, section(".dram_k64_out"), aligned(4096))) volatile uint8_t sentinel_out[''' + str(OUT_BYTES) + '''] = { [0 ... ''' + str(OUT_BYTES - 1) + '''] = 0xa5 };
static uint32_t outcheck(void) { uint32_t bad=0;
  for (uint32_t j=0;j<''' + str(OUT_BYTES // 4) + '''u;++j) if (OUT[j]!=expected_output[j]) ++bad; return bad; }
static uint32_t incheck(void) { uint32_t bad=0;
''' + incheck + '''
  return bad; }
static int launch(uint32_t phase, uint32_t sentinel_bad) {
  wr(CTRL+0x18u,0u);
  uint32_t status=rd(CTRL+0x08u);
  if (status!=1u && status!=5u) { begin('F');h32(phase);h32(status);tx('\\n');return 1; }
  wr(CTRL+0x10u,0u);wr(CTRL+0x14u,0u);wr(CTRL+0x04u,0u);
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  uint64_t start=cycle();
  for (uint32_t j=0;j<sizeof(program_image)/4u;++j) wr(IMEM+4u*j,program_image[j]);
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  wr(CTRL+0x18u,1u);
  uint64_t end;
  for (;;) { status=rd(CTRL+0x08u); end=cycle(); if (status==5u) break;
    if ((status!=0u && status!=1u) || end-start>200000000ull) { begin('F');h32(phase);h32(status);tx('\\n');return 1; } }
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  uint32_t dbg1=rd(CTRL+0x14u), instret=rd(CTRL+0x04u);
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  uint32_t ob=outcheck(), ib=incheck();
  begin('C');h32(phase);h32(dbg1);h32(instret);h32(ob);h32(ib);h32(sentinel_bad);h32((uint32_t)(end-start));tx('\\n');
  return (ob||ib||sentinel_bad)?1:0;
}
int main(void) {
  int bad=0;
  /* Phase 1: cached host stores stage inputs over PT_LOAD garbage; cached
     host loads pull the PT_LOAD output sentinel lines in before launch. */
''' + stage + '''
  uint32_t s=0; for (uint32_t j=0;j<''' + str(OUT_BYTES // 4) + '''u;++j) if (OUT[j]!=0xa5a5a5a5u) ++s;
  bad|=launch(1u,s);
  /* Phase 2: dirty every output line with cached sentinel stores, read them
     back (cache hits), relaunch, and verify Atlas writes win. */
  for (uint32_t j=0;j<''' + str(OUT_BYTES // 4) + '''u;++j) OUT[j]=0xa5a5a5a5u;
  s=0; for (uint32_t j=0;j<''' + str(OUT_BYTES // 4) + '''u;++j) if (OUT[j]!=0xa5a5a5a5u) ++s;
  bad|=launch(2u,s);
  begin(bad?'E':'D'); tx('\\n');
  return bad;
}
'''
    (out / "coherence.c").write_text(c)
    env = dict(os.environ)
    env["PATH"] = f"{TOOLCHAIN}:{env.get('PATH', '')}"
    run(["cmake", "-S", str(args.ide_source), "-B", str(args.build_dir), "-DCHIP=default",
         "-DCMAKE_BUILD_TYPE=Release",
         f"-DCMAKE_TOOLCHAIN_FILE={args.ide_source / 'riscv-gcc.cmake'}"], env)
    run(["cmake", "--build", str(args.build_dir), "--target", "glossy", "-j4"], env)
    gb = args.build_dir
    elf = out / "coherence-probe.riscv"
    run([str(TOOLCHAIN / "riscv64-unknown-elf-gcc"), "-march=rv64imafd", "-mabi=lp64d",
         "-mcmodel=medany", "-O1", "-static", "-nostartfiles", "-specs=nosys.specs",
         f"-Wl,-T,{args.ide_source / 'glossy/glossy.ld'}",
         f"-Wl,--section-start=.dram_k64_in=0x{IN_BASE:x}",
         f"-Wl,--section-start=.dram_k64_out=0x{OUT_BASE:x}",
         "-o", str(elf), str(out / "coherence.c"),
         "-Wl,--whole-archive", str(gb / "glossy/libglossy.a"), "-Wl,--no-whole-archive",
         str(gb / "platform/default/libchip-config.a"), str(gb / "driver/htif/libhtif.a"),
         str(gb / "driver/rocket-chip/rocketcore/librocketcore.a"),
         str(gb / "driver/rocket-chip/clint/libclint.a"),
         str(gb / "driver/rocket-chip/plic/libplic.a")], env)
    loads = sorted((int(s[3], 16), int(s[4], 16)) for s in
                   (line.split() for line in run(["readelf", "-Wl", str(elf)]).splitlines())
                   if s[:1] == ["LOAD"])
    for base, size in ((IN_BASE, IN_BYTES), (OUT_BASE, OUT_BYTES)):
        if not any(lo <= base and base + size <= lo + n for lo, n in loads):
            raise ValueError(f"DRAM window 0x{base:x} not file-backed")
    if not any(lo == 0x80000000 and lo + n < IN_BASE for lo, n in loads):
        raise ValueError("host image overlaps DRAM windows")
    receipt = {"schema": "atlas.firesim.coherence_probe_elf.v1", "elf_sha256": sha(elf),
               "k64_manifest_sha256": MANIFEST_SHA, "program_sha256": manifest["program"]["sha256"],
               "pt_load": [{"start": lo, "file_bytes": n} for lo, n in loads],
               "source_sha256": sha(out / "coherence.c")}
    (out / "probe-elf.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"elf": str(elf), "sha256": receipt["elf_sha256"]}))


if __name__ == "__main__":
    main()
