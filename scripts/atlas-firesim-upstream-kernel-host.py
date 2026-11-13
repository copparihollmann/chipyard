#!/usr/bin/env python3
"""Build a FireSim host ELF that runs an upstream-kernel calibration packet.

For each kernel (twice): the host stages its memory regions at
dram_base + offset (0x1_0000_0000 + offset, the kernels' dma.base 1) with
cached stores (host/Atlas DMA coherence is required and checked by the output
gate), fills the output window with 0xA5, loads IMEM, starts Atlas and polls
for ECALL completion. UART ``U`` records report kernel index, iteration, host
mcycle from start write to completion, Atlas CSR cycle counter, retired
instructions and output mismatch words versus the npu_model bytes. A 200K
cycle idle gap separates launches so the run-bank AutoCounter samples can be
attributed per kernel.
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
ITERATIONS = 2


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str], env: dict[str, str] | None = None) -> str:
    r = subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    if r.returncode:
        raise RuntimeError(r.stdout[-3000:])
    return r.stdout


def carray(name: str, data: bytes) -> str:
    words = [int.from_bytes(data[i:i + 4].ljust(4, b"\0"), "little") for i in range(0, len(data), 4)]
    body = ",\n".join("  " + ",".join(f"0x{w:08x}u" for w in words[i:i + 8]) for i in range(0, len(words), 8))
    return f"static const uint32_t {name}[{len(words)}] = {{\n{body}\n}};\n"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--packet", type=Path, required=True)
    p.add_argument("--ide-source", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    args = p.parse_args()
    out = args.out_dir.resolve()
    if out.exists():
        p.error("output directory must be fresh")
    packet = args.packet.resolve()
    manifest = json.loads((packet / "manifest.json").read_text())
    out.mkdir(parents=True)
    arrays, table = [], []
    for k, row in enumerate(manifest["kernels"]):
        prog = (packet / row["program_file"]).read_bytes()
        if hashlib.sha256(prog).hexdigest() != row["program_sha256"] or len(prog) % 4:
            raise ValueError(f"{row['program']}: program changed")
        arrays.append(carray(f"k{k}_prog", prog))
        regs = []
        for i, r in enumerate(row["regions"]):
            data = (packet / r["file"]).read_bytes()
            if hashlib.sha256(data).hexdigest() != r["sha256"] or len(data) % 4:
                raise ValueError(f"{row['program']}: region changed")
            arrays.append(carray(f"k{k}_r{i}", data))
            regs.append(f"{{k{k}_r{i}, 0x{row['dram_base'] + r['offset']:x}ull, {len(data) // 4}u}}")
        exp = (packet / row["output"]["file"]).read_bytes()
        if hashlib.sha256(exp).hexdigest() != row["output"]["sha256"]:
            raise ValueError(f"{row['program']}: expected output changed")
        arrays.append(carray(f"k{k}_exp", exp))
        arrays.append(f"static const region_t k{k}_regions[] = {{{', '.join(regs)}}};\n")
        table.append(f"  {{k{k}_prog, {len(prog) // 4}u, k{k}_regions, {len(regs)}u, k{k}_exp, "
                     f"0x{row['dram_base'] + row['output']['offset']:x}ull, {len(exp) // 4}u}}")
    c = r'''#include <stdint.h>
#define CTRL ((uintptr_t)0x00040000u)
#define IMEM ((uintptr_t)0x00020000u)
static inline uint32_t rd(uintptr_t a) { return *(volatile uint32_t *)a; }
static inline void wr(uintptr_t a,uint32_t v) { *(volatile uint32_t *)a=v; }
static inline uint64_t cycle(void) { uint64_t n; __asm__ volatile("rdcycle %0" : "=r"(n)); return n; }
static void tx(char c) { const uintptr_t u=0x10020000u;
  for (unsigned i=0;i<100000u;++i) if (!(rd(u)&0x80000000u)) break; wr(u,(uint32_t)(unsigned char)c); }
static void begin(char c) { const uintptr_t u=0x10020000u; wr(u+0x18u,4340u); wr(u+0x08u,1u); tx(c); }
static void h32(uint32_t x) { const char d[]="0123456789abcdef"; for (int n=28;n>=0;n-=4) tx(d[(x>>n)&15]); }
static void h64(uint64_t x) { h32((uint32_t)(x>>32)); h32((uint32_t)x); }
typedef struct { const uint32_t *data; uint64_t addr; uint32_t words; } region_t;
typedef struct { const uint32_t *prog; uint32_t prog_words; const region_t *regions; uint32_t nregions;
                 const uint32_t *exp; uint64_t out_addr; uint32_t out_words; } kernel_t;
''' + "".join(arrays) + "static const kernel_t kernels[] = {\n" + ",\n".join(table) + "\n};\n" + r'''
int main(void) {
  int bad_any = 0;
  begin('S'); tx('\n');
  for (uint32_t it = 0; it < ''' + str(ITERATIONS) + r'''u; ++it)
  for (uint32_t k = 0; k < sizeof(kernels)/sizeof(kernels[0]); ++k) {
    const kernel_t *K = &kernels[k];
    for (uint32_t r = 0; r < K->nregions; ++r) {
      volatile uint32_t *d = (volatile uint32_t *)K->regions[r].addr;
      for (uint32_t j = 0; j < K->regions[r].words; ++j) d[j] = K->regions[r].data[j];
    }
    { volatile uint32_t *o = (volatile uint32_t *)K->out_addr;
      for (uint32_t j = 0; j < K->out_words; ++j) o[j] = 0xa5a5a5a5u; }
    wr(CTRL+0x18u,0u);
    uint32_t status = rd(CTRL+0x08u);
    if (status!=1u && status!=5u) { begin('F'); h32(k); h32(status); tx('\n'); return 1; }
    wr(CTRL+0x10u,0u); wr(CTRL+0x14u,0u); wr(CTRL+0x04u,0u);
    for (uint32_t j = 0; j < K->prog_words; ++j) wr(IMEM+4u*j, K->prog[j]);
    __asm__ volatile("fence iorw,iorw" ::: "memory");
    uint32_t c0 = rd(CTRL+0x00u);
    uint64_t t0 = cycle(), t1;
    wr(CTRL+0x18u,1u);
    for (;;) { status = rd(CTRL+0x08u); t1 = cycle();
      if (status==5u) break;
      if ((status!=0u && status!=1u) || t1-t0 > 200000000ull) { begin('F'); h32(k); h32(status); tx('\n'); return 1; } }
    __asm__ volatile("fence iorw,iorw" ::: "memory");
    uint32_t c1 = rd(CTRL+0x00u), instret = rd(CTRL+0x04u);
    wr(CTRL+0x18u,0u);
    uint32_t bad = 0;
    { volatile uint32_t *o = (volatile uint32_t *)K->out_addr;
      for (uint32_t j = 0; j < K->out_words; ++j) if (o[j] != K->exp[j]) ++bad; }
    begin('U'); h32(k); h32(it); h64(t1 - t0); h32(c0); h32(c1); h32(instret); h32(bad); h64(t0); tx('\n');
    if (bad) bad_any = 1;
    { uint64_t g = cycle(); while (cycle() - g < 200000u) {} }
  }
  begin(bad_any ? 'E' : 'D'); tx('\n');
  return bad_any;
}
'''
    (out / "kernels.c").write_text(c)
    env = dict(os.environ)
    env["PATH"] = f"{TOOLCHAIN}:{env.get('PATH', '')}"
    if run(["git", "-C", str(args.ide_source), "rev-parse", "HEAD"]).strip() != IDE_REVISION:
        raise ValueError("Baremetal-IDE source differs")
    run(["cmake", "-S", str(args.ide_source), "-B", str(args.build_dir), "-DCHIP=default",
         "-DCMAKE_BUILD_TYPE=Release", f"-DCMAKE_TOOLCHAIN_FILE={args.ide_source / 'riscv-gcc.cmake'}"], env)
    run(["cmake", "--build", str(args.build_dir), "--target", "glossy", "-j4"], env)
    gb = args.build_dir
    elf = out / "upstream-kernels.riscv"
    run([str(TOOLCHAIN / "riscv64-unknown-elf-gcc"), "-march=rv64imafd", "-mabi=lp64d",
         "-mcmodel=medany", "-O1", "-static", "-nostartfiles", "-specs=nosys.specs",
         f"-Wl,-T,{args.ide_source / 'glossy/glossy.ld'}", "-o", str(elf), str(out / "kernels.c"),
         "-Wl,--whole-archive", str(gb / "glossy/libglossy.a"), "-Wl,--no-whole-archive",
         str(gb / "platform/default/libchip-config.a"), str(gb / "driver/htif/libhtif.a"),
         str(gb / "driver/rocket-chip/rocketcore/librocketcore.a"),
         str(gb / "driver/rocket-chip/clint/libclint.a"), str(gb / "driver/rocket-chip/plic/libplic.a")], env)
    receipt = {"schema": "atlas.firesim.upstream_kernel_host_elf.v1", "elf_sha256": sha(elf), "elf": str(elf),
               "packet_manifest_sha256": sha(packet / "manifest.json"), "iterations": ITERATIONS,
               "kernels": [k["program"] for k in manifest["kernels"]], "source_sha256": sha(out / "kernels.c")}
    (out / "host-elf.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"elf": str(elf), "sha256": receipt["elf_sha256"]}))


if __name__ == "__main__":
    main()
