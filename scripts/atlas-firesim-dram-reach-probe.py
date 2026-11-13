#!/usr/bin/env python3
"""Build a host ELF that proves the reachable size of FireSim target DRAM.

FESVR PT_LOAD writes a distinct 4 KiB pattern near each probe address; the
chip host core then reads every word cold over SerialTL and prints one UART
``R`` record per probe. If target DRAM were smaller than 16 GiB and aliased,
later-loaded patterns would overwrite earlier ones and the check would fail.
The config under test is FireSimEE290TetheredConfig: ChipTop1 (bringup host)
``WithExtMemSize(16 GiB)`` at 0x8000_0000 behind FASED FRFCFS16GBQuadRank.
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
DRAM_BASE = 0x8000_0000
DRAM_BYTES = 16 << 30
PROBES = (0xFFFF_F000, 0x1_0000_0000, 0x1_7FFF_F000, 0x2_7FFF_F000, 0x3_8000_0000, 0x4_7FFF_F000)
WORDS = 1024


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str], env: dict[str, str] | None = None) -> str:
    return subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          check=True, env=env).stdout


def pattern(index: int, addr: int) -> bytes:
    words = [((addr >> 12) * 0x9E3779B1 + j * 0x85EBCA77 + index) & 0xFFFFFFFF for j in range(WORDS)]
    return b"".join(w.to_bytes(4, "little") for w in words)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ide-source", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--mode", choices=("ptload", "cpu"), default="ptload",
                   help="ptload: FESVR loads patterns; cpu: host core reads (with progress "
                        "markers), writes patterns, evicts its cache and re-reads")
    p.add_argument("--alias-safe", action="store_true",
                   help="probe offsets 2,6,10,14,16 GiB - 4 KiB: all congruent to 0x7FFF_F000 "
                        "mod 4 GiB, so any aliasing lands on an unused page, never host text")
    args = p.parse_args()
    global PROBES
    if args.alias_safe:
        PROBES = (0xFFFF_F000, 0x1_7FFF_F000, 0x2_7FFF_F000, 0x3_7FFF_F000, 0x4_7FFF_F000)
    out = args.out_dir.resolve()
    if out.exists():
        p.error("output directory must be fresh")
    out.mkdir(parents=True)
    if run(["git", "-C", str(args.ide_source), "rev-parse", "HEAD"]).strip() != IDE_REVISION:
        raise ValueError("Baremetal-IDE source differs from taped-out Chipyard submodule")
    asm, decl, checks, sections = [], [], [], []
    for i, addr in enumerate(PROBES):
        if not (DRAM_BASE <= addr and addr + 4 * WORDS <= DRAM_BASE + DRAM_BYTES):
            raise ValueError("probe outside declared 16 GiB target DRAM")
        blob = out / f"probe{i}.bin"
        blob.write_bytes(pattern(i, addr))
        asm.append(f'.section .dram_probe_{i},"a",@progbits\n.globl probe_{i}\nprobe_{i}:\n'
                   f'.incbin "{blob}"\n')
        # medany cannot relocate symbols >2 GiB from the text; use the
        # absolute address and prove placement from the ELF PT_LOAD table.
        decl.append(f"#define probe_{i} ((volatile const uint32_t *)0x{addr:x}ull)")
        checks.append(
            f"  {{ uint32_t bad=0; for (uint32_t j=0;j<{WORDS}u;++j) "
            f"if (probe_{i}[j]!=(uint32_t)(0x{(addr >> 12) * 0x9E3779B1 & 0xFFFFFFFF:x}u+j*0x85EBCA77u+{i}u)) ++bad;\n"
            f"    begin('R');h32({i}u);h32((uint32_t)(0x{addr:x}ull>>32));h32(0x{addr & 0xFFFFFFFF:x}u);h32(bad);tx('\\n');"
            f" if (bad) ok=0; }}")
        sections.append((f".dram_probe_{i}", addr))
    if args.mode == "cpu":
        asm, sections = [], []
        decl = [f"#define probe_{i} ((volatile uint32_t *)0x{a:x}ull)" for i, a in enumerate(PROBES)]
        reach = "\n".join(
            f"  begin('r');h32({i}u);tx('\\n'); {{ uint32_t v=probe_{i}[0]; begin('v');h32({i}u);h32(v);tx('\\n'); }}"
            for i in range(len(PROBES)))
        fill = "\n".join(
            f"  for (uint32_t j=0;j<{WORDS}u;++j) probe_{i}[j]=0x{(a >> 12) * 0x9E3779B1 & 0xFFFFFFFF:x}u+j*0x85EBCA77u+{i}u;"
            for i, a in enumerate(PROBES))
        checks = [c.replace("probe_", "probe_") for c in checks]
        body = ("  begin('S');tx('\\n');\n" + reach + "\n" + fill +
                "\n  /* Evict: stream 8 MiB of unrelated DRAM through the data cache. */\n"
                "  { volatile uint32_t *e=(volatile uint32_t *)0x88000000u; uint32_t x=0;"
                " for (uint32_t j=0;j<(8u<<20)/4u;j+=8u) x+=e[j]; begin('X');h32(x);tx('\\n'); }\n")
    else:
        body = ""
    c = r'''#include <stdint.h>
static inline uint32_t rd(uintptr_t a) { return *(volatile uint32_t *)a; }
static inline void wr(uintptr_t a,uint32_t v) { *(volatile uint32_t *)a=v; }
static void tx(char c) { const uintptr_t u=0x10020000u;
  for (unsigned i=0;i<100000u;++i) if (!(rd(u)&0x80000000u)) break;
  wr(u,(uint32_t)(unsigned char)c); }
static void begin(char c) { const uintptr_t u=0x10020000u; wr(u+0x18u,4340u); wr(u+0x08u,1u); tx(c); }
static void h32(uint32_t x) { const char d[]="0123456789abcdef";
  for (int n=28;n>=0;n-=4) tx(d[(x>>n)&15]); }
''' + "\n".join(decl) + "\nint main(void) {\n  int ok=1;\n" + body + "\n".join(checks) + \
        "\n  begin(ok ? 'D' : 'E'); tx('\\n');\n  return ok ? 0 : 1;\n}\n"
    (out / "probe.c").write_text(c)
    (out / "probe.S").write_text("\n".join(asm))
    env = dict(os.environ)
    env["PATH"] = f"{TOOLCHAIN}:{env.get('PATH', '')}"
    run(["cmake", "-S", str(args.ide_source), "-B", str(args.build_dir), "-DCHIP=default",
         "-DCMAKE_BUILD_TYPE=Release",
         f"-DCMAKE_TOOLCHAIN_FILE={args.ide_source / 'riscv-gcc.cmake'}"], env)
    run(["cmake", "--build", str(args.build_dir), "--target", "glossy", "-j4"], env)
    gb = args.build_dir
    elf = out / "dram-reach-probe.riscv"
    cmd = [str(TOOLCHAIN / "riscv64-unknown-elf-gcc"), "-march=rv64imafd", "-mabi=lp64d",
           "-mcmodel=medany", "-O1", "-static", "-nostartfiles", "-specs=nosys.specs",
           f"-Wl,-T,{args.ide_source / 'glossy/glossy.ld'}"]
    cmd += [f"-Wl,--section-start={name}=0x{addr:x}" for name, addr in sections]
    cmd += ["-o", str(elf), str(out / "probe.c"), str(out / "probe.S"),
            "-Wl,--whole-archive", str(gb / "glossy/libglossy.a"), "-Wl,--no-whole-archive",
            str(gb / "platform/default/libchip-config.a"), str(gb / "driver/htif/libhtif.a"),
            str(gb / "driver/rocket-chip/rocketcore/librocketcore.a"),
            str(gb / "driver/rocket-chip/clint/libclint.a"),
            str(gb / "driver/rocket-chip/plic/libplic.a")]
    run(cmd, env)
    segs = [line.split() for line in run(["readelf", "-Wl", str(elf)]).splitlines()
            if line.split()[:1] == ["LOAD"]]
    loads = sorted((int(s[3], 16), int(s[4], 16)) for s in segs)
    for _, addr in sections:
        if not any(lo <= addr and addr + 4 * WORDS <= lo + size for lo, size in loads):
            raise ValueError(f"probe 0x{addr:x} not file-backed")
    receipt = {"schema": "atlas.firesim.dram_reach_probe_elf.v1",
               "elf_sha256": sha(elf), "elf": str(elf),
               "declared_target_dram": {"base": DRAM_BASE, "bytes": DRAM_BYTES},
               "probes": [{"address": a, "bytes": 4 * WORDS} for a in PROBES],
               "pt_load": [{"start": lo, "file_bytes": size} for lo, size in loads],
               "source_sha256": {"probe.c": sha(out / "probe.c"), "probe.S": sha(out / "probe.S")}}
    (out / "probe-elf.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"elf": str(elf), "sha256": receipt["elf_sha256"]}))


if __name__ == "__main__":
    main()
