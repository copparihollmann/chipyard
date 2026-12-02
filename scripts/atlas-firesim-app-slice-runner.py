#!/usr/bin/env python3
"""Build a bare-metal FireSim host runner for a slice of a Merlin C application.

Input is a native Merlin/Atlas C package (``compile-flow-*`` directory with
``handoff/application_combined.{c,h}``, ``handoff/parameters.bin``,
``dispatch-c.json`` and ``application-c.json``). The generated runner
``#include``s the unmodified ``application_combined.c`` (its constants are
``static``), binds every region context with ``application_bind``, and then
executes calls ``[first, last]`` with exactly the operand expressions of the
generated ``application_driver_run``. Each call is bracketed by host
``rdcycle`` stamps; the Atlas host runtime's per-launch timings use the same
500 MHz target clock. Nothing in the package is edited.

Every buffer gets an explicit target-DRAM address, and the plan is rejected
unless all regions fit without overlap in the 4 GiB of unique target DRAM
measured on the physical U250 (0x8000_0000-0x1_7FFF_FFFF). The config
declares 16 GiB (ChipTop1 ``WithExtMemSize``, FASED FRFCFS16GBQuadRank), but
offsets alias modulo 4 GiB:

* host ELF (code, embedded Atlas images/constants, application_context with
  its 9.26 MB workspace and scratch) below the Atlas device window;
* the Atlas device DRAM window, whose absolute addresses are compiled into
  the Atlas programs and passed to ``io.write``/``io.read``;
* the parameter blob at ``PARAM_BASE`` (sparse PT_LOAD of only the ports the
  slice reads, at their ABI offsets, unless ``--full-parameters``);
* the declared modeled arena capacity (reserved, not used by the C driver);
* slice live-in/live-out/golden I/O buffers.

Parameter SHA256 binding (``application_bind_parameters``) is not executed on
target: hashing 738,571,064 bytes on the host core would dominate the
simulation. The receipt pins the parameter bytes instead.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path


IDE_REVISION = "6e01715bea3e4a4015138e9583e40caa08205408"
TOOLCHAIN = Path("/scratch2/agustin/chipyard/.conda-env/riscv-tools/bin")
# Configured 16 GiB, but physical DMA25 jobs 4081/4087 show target DRAM
# aliasing modulo 4 GiB of offset (u250-physical-probes/dram-reach-receipt.json).
DRAM_BASE, DRAM_BYTES = 0x8000_0000, 4 << 30
DEVICE_WINDOW = (0x9000_0000, 0x9400_0000)       # 64 MiB reserved Atlas DMA window
PARAM_BASE = 0xA000_0000
DECLARED_ARENA_BASE = 0xD000_0000
IO_BASE = 0x1_3000_0000
IMEM_CAPACITY = 0x10000                          # EE290 Atlas IMEM is 64 KiB
TARGET_CLOCK_HZ = 500_000_000
BOUNDARY = "inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram"


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 24), b""):
            h.update(chunk)
    return h.hexdigest()


def run(argv: list[str], env: dict[str, str] | None = None) -> str:
    return subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          check=True, env=env).stdout


def align(x: int, a: int) -> int:
    return (x + a - 1) // a * a


BLOCK = re.compile(
    r"  \{\n    const void \*inputs\[\d+\] = \{(?P<ins>.*?)\};\n"
    r"    void \*outputs\[\d+\] = \{(?P<outs>.*?)\};\n"
    r"    state->kernel_status = application_call_(?P<call>\d+)\(contexts->items\[(?P<item>\d+)\], inputs, outputs\);\n"
    r"    if \(state->kernel_status\) return APPLICATION_DRIVER_KERNEL_ERROR;\n"
    r"    state->completed = (?P<done>\d+)u;\n  \}\n", re.S)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--package", type=Path, required=True)
    p.add_argument("--calls", required=True, help="inclusive call range FIRST:LAST")
    p.add_argument("--golden-dir", type=Path,
                   help="optional <name>.bin live-in and expected live-out tensors")
    p.add_argument("--full-parameters", action="store_true")
    p.add_argument("--ide-source", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--plan-only", action="store_true")
    args = p.parse_args()
    pkg = args.package.resolve()
    out = args.out_dir.resolve()
    if out.exists():
        p.error("output directory must be fresh")
    first, last = (int(x) for x in args.calls.split(":"))
    combined = pkg / "handoff/application_combined.c"
    header = pkg / "handoff/application_combined.h"
    params_bin = pkg / "handoff/parameters.bin"
    dispatch = json.loads((pkg / "dispatch-c.json").read_text())
    src = combined.read_text()

    blocks = {int(m["call"]): m for m in BLOCK.finditer(src)}
    calls = dispatch["calls"]
    if len(blocks) != len(calls) or any(int(m["item"]) != c or int(m["done"]) != c + 1
                                        for c, m in blocks.items()):
        raise ValueError("generated driver call blocks do not match dispatch-c.json")
    if not 0 <= first <= last < len(calls):
        raise ValueError("call range outside application")
    bufline = re.search(r"  application_driver_buffer buffers\[(\d+)\]=\{(.*?)\};\n", src)
    nbuf = int(bufline[1])
    entries = re.findall(r"\{\(void \*\)\((.*?)\),(\d+)u\}", bufline[2])
    if len(entries) != nbuf:
        raise ValueError("could not parse driver buffer table")

    # Slice dataflow by memory-plan names: arena-resident names produced before
    # `first` (or by host setup) are live-ins; names produced in the slice and
    # read after `last`, or by the application outputs, are live-outs.
    plan = dispatch["memory_plan"]
    offsets, sizes = plan["offsets"], plan["sizes"]
    produced, live_in = set(), []
    for c in range(first, last + 1):
        for name in calls[c]["inputs"]:
            if name in offsets and name not in produced and name not in live_in:
                live_in.append(name)
        produced.update(n for n in calls[c]["outputs"] if n in offsets)
    later = {n for c in range(last + 1, len(calls)) for n in calls[c]["inputs"]}
    final = set(calls[last]["outputs"])
    live_out = [n for n in dict.fromkeys(n for c in range(first, last + 1)
                                          for n in calls[c]["outputs"])
                if n in offsets and (n in later or n in final)]
    used_buffers = sorted({int(k) for c in range(first, last + 1)
                           for k in re.findall(r"buffers\[(\d+)\]",
                                               blocks[c]["ins"] + blocks[c]["outs"])})
    param_ranges = []
    for k in used_buffers:
        m = re.fullmatch(r"parameters->data\+(\d+)u", entries[k][0])
        if m:
            param_ranges.append((int(m[1]), int(entries[k][1])))
    external_inputs = sorted({int(k) for k in re.findall(r"inputs\[(\d+)\]",
                              " ".join(entries[k][0] for k in used_buffers))})
    # Device addresses: combined region N implements call N; every io.write/read
    # carries its absolute Atlas DRAM address and byte count.
    devices = [(int(addr), int(nbytes)) for addr, nbytes, rid in re.findall(
        r"io\.(?:write|read)\(region->io\.context,(\d+)ULL,[^;]*?,(\d+)u\)\) "
        r"return REGION_(\d+)_MEMORY_ERROR", src) if first <= int(rid) <= last]
    dev_lo = min((a for a, _ in devices), default=DEVICE_WINDOW[0])
    dev_hi = max((a + n for a, n in devices), default=DEVICE_WINDOW[0])
    if devices and not (DEVICE_WINDOW[0] <= dev_lo and dev_hi <= DEVICE_WINDOW[1]):
        raise ValueError(f"device I/O 0x{dev_lo:x}..0x{dev_hi:x} outside reserved window")

    param_bytes = params_bin.stat().st_size
    arena_declared = plan["stats"].get("capacity_bytes", 1610612736)
    io_cursor = IO_BASE
    io_layout = []
    for role, names in (("live_in", live_in), ("live_out_expected", live_out)):
        for n in names:
            io_layout.append({"role": role, "name": n, "address": io_cursor, "bytes": sizes[n],
                              "arena_offset": offsets[n]})
            io_cursor = align(io_cursor + sizes[n], 4096)
    ext_inputs = []
    for k in external_inputs:
        nbytes = int(next(e[1] for e in entries if e[0] == f"inputs[{k}]"))
        ext_inputs.append({"index": k, "address": io_cursor, "bytes": nbytes})
        io_cursor = align(io_cursor + nbytes, 4096)
    regions = [
        ("host_elf_and_application_context", DRAM_BASE, DEVICE_WINDOW[0]),
        ("atlas_device_dma_window", *DEVICE_WINDOW),
        ("parameters_blob", PARAM_BASE, PARAM_BASE + param_bytes),
        ("declared_modeled_arena_reserved", DECLARED_ARENA_BASE, DECLARED_ARENA_BASE + arena_declared),
        ("slice_io_and_golden", IO_BASE, max(io_cursor, IO_BASE + 4096)),
    ]
    regions.sort(key=lambda r: r[1])
    for (na, a0, a1), (nb, b0, b1) in zip(regions, regions[1:]):
        if a1 > b0:
            raise ValueError(f"memory regions overlap: {na} / {nb}")
    if regions[0][1] < DRAM_BASE or regions[-1][2] > DRAM_BASE + DRAM_BYTES:
        raise ValueError("memory plan exceeds the 4 GiB unique target DRAM window")
    out.mkdir(parents=True)
    plan_json = {
        "schema": "atlas.firesim.app_slice_runner_plan.v1",
        "package": str(pkg), "calls": [first, last],
        "call_placements": {pl: sum(calls[c]["placement"] == pl for c in range(first, last + 1))
                            for pl in ("accelerator", "host")},
        "target_dram": {"base": DRAM_BASE, "bytes": DRAM_BYTES,
                        "evidence": "configured 16 GiB (ChipTop1 WithExtMemSize, FASED FRFCFS16GBQuadRank); physical aliasing modulo 4 GiB measured in jobs 4081/4087"},
        "regions": [{"name": n, "start": a, "end": b, "bytes": b - a} for n, a, b in regions],
        "total_reserved_bytes": sum(b - a for _, a, b in regions),
        "device_io_span": [dev_lo, dev_hi],
        "parameters": {"bytes": param_bytes, "base": PARAM_BASE,
                       "slice_ports": len(param_ranges),
                       "slice_bytes": sum(n for _, n in param_ranges),
                       "load": "full" if args.full_parameters else "sparse_slice_ports"},
        "live_in": [r for r in io_layout if r["role"] == "live_in"],
        "live_out": [r for r in io_layout if r["role"] == "live_out_expected"],
        "external_inputs": ext_inputs,
        "imem_capacity_bytes": IMEM_CAPACITY,
        "system_window": {"boundary": BOUNDARY, "clock_hz": TARGET_CLOCK_HZ,
                          "start": "before first call's device writes",
                          "end": "after last call returns (outputs in DRAM workspace)"},
    }
    (out / "plan.json").write_text(json.dumps(plan_json, indent=2) + "\n")
    if args.plan_only:
        print(json.dumps({"plan": str(out / "plan.json"), **{k: plan_json[k] for k in
              ("call_placements", "total_reserved_bytes", "parameters")}}))
        return

    # Parameter bytes: sparse slice ranges, merged when gaps are small.
    ranges = sorted(param_ranges) if not args.full_parameters else [(0, param_bytes)]
    merged = []
    for off, n in ranges:
        if merged and off <= merged[-1][1] + 65536:
            merged[-1][1] = max(merged[-1][1], off + n)
        else:
            merged.append([off, off + n])
    asm, sections = [], []
    with params_bin.open("rb") as blob:
        for i, (lo, hi) in enumerate(merged):
            path = out / f"param{i}.bin"
            blob.seek(lo)
            path.write_bytes(blob.read(hi - lo))
            asm.append(f'.section .app_param_{i},"a",@progbits\n.incbin "{path}"\n')
            sections.append((f".app_param_{i}", PARAM_BASE + lo))
    golden = {}
    for row in io_layout:
        f = args.golden_dir / f"{row['name']}.bin" if args.golden_dir else None
        if f and f.is_file() and f.stat().st_size == row["bytes"]:
            golden[row["name"]] = f
            asm.append(f'.section .app_io_{row["name"]},"a",@progbits\n.incbin "{f}"\n')
            sections.append((f".app_io_{row['name']}", row["address"]))
    (out / "runner_data.S").write_text("\n".join(asm) + "\n")

    def call_block(c: int) -> str:
        m = blocks[c]
        return (f"  {{\n    const void *inputs[] = {{{m['ins']}}};\n"
                f"    void *outputs[] = {{{m['outs']}}};\n"
                f"    stamp[{c - first}] = cycle();\n"
                f"    state->kernel_status = application_call_{c}(contexts->items[{c}], inputs, outputs);\n"
                f"    if (state->kernel_status) {{ failed_call = {c}u; goto done; }}\n  }}\n")

    live_in_copy = "\n".join(
        f"  {'' if r['name'] in golden else '/* no golden live-in: zero */ (void)0; //'}"
        f"__builtin_memcpy(ctx.workspace + {r['arena_offset']}u, (const void *)0x{r['address']:x}ull, {r['bytes']}u);"
        for r in io_layout if r["role"] == "live_in")
    checks = "\n".join(
        f"  {{ const uint32_t *a=(const uint32_t *)(ctx.workspace+{r['arena_offset']}u), "
        f"*e=(const uint32_t *)0x{r['address']:x}ull; uint32_t bad=0; "
        f"for (uint32_t j=0;j<{r['bytes'] // 4}u;++j) if (a[j]!=e[j]) ++bad; "
        f"begin('O');h32({k});h32(bad);tx('\\n'); if (bad) mismatches++; }}"
        for k, r in enumerate(r for r in io_layout if r["role"] == "live_out_expected")
        if r["name"] in golden)
    ext_ptrs = ", ".join(f"[{e['index']}] = (const void *)0x{e['address']:x}ull" for e in ext_inputs)
    n = last - first + 1
    runner = f'''/* Generated by atlas-firesim-app-slice-runner.py; calls {first}..{last}. */
#include "application_combined.c"
static inline uint32_t mmio_rd(void *c, uintptr_t a) {{ (void)c; return *(volatile uint32_t *)a; }}
static inline void mmio_wr(void *c, uintptr_t a, uint32_t v) {{ (void)c; *(volatile uint32_t *)a = v; }}
static inline uint64_t cycle(void) {{ uint64_t x; __asm__ volatile("rdcycle %0" : "=r"(x)); return x; }}
static uint64_t clock_cb(void *c) {{ (void)c; return cycle(); }}
static void tx(char ch) {{ for (unsigned i=0;i<100000u;++i) if (!(mmio_rd(0,0x10020000u)&0x80000000u)) break;
  mmio_wr(0,0x10020000u,(uint32_t)(unsigned char)ch); }}
static void begin(char ch) {{ mmio_wr(0,0x10020018u,4340u); mmio_wr(0,0x10020008u,1u); tx(ch); }}
static void h32(uint32_t x) {{ const char d[]="0123456789abcdef"; for (int s=28;s>=0;s-=4) tx(d[(x>>s)&15]); }}
static void h64(uint64_t x) {{ h32((uint32_t)(x>>32)); h32((uint32_t)x); }}
static uint64_t io_bytes_written, io_bytes_read;
static int tile_write(void *c, uintptr_t a, const uint8_t *s, size_t n) {{ (void)c;
  if (a < 0x{DEVICE_WINDOW[0]:x}ull || a + n > 0x{DEVICE_WINDOW[1]:x}ull) return -1;
  __builtin_memcpy((void *)a, s, n); __asm__ volatile("fence rw,rw" ::: "memory");
  io_bytes_written += n; return 0; }}
static int tile_read(void *c, uintptr_t a, uint8_t *d, size_t n) {{ (void)c;
  if (a < 0x{DEVICE_WINDOW[0]:x}ull || a + n > 0x{DEVICE_WINDOW[1]:x}ull) return -1;
  __asm__ volatile("fence rw,rw" ::: "memory"); __builtin_memcpy(d, (const void *)a, n);
  io_bytes_read += n; return 0; }}
static application_context ctx;
static atlas_host host;
static uint64_t stamp[{n + 1}];
int main(void) {{
  uint32_t failed_call = 0xffffffffu, mismatches = 0;
  if (atlas_host_init(&host, (atlas_host_map){{0x20000u, 0x40000u, 0x{IMEM_CAPACITY:x}u}},
        (atlas_host_mmio){{mmio_rd, mmio_wr, 0}}, (atlas_host_memory){{1, 0, 0}}) != ATLAS_HOST_OK
      || atlas_host_set_clock(&host, clock_cb, 0) != ATLAS_HOST_OK) {{ begin('F'); h32(1); tx('\\n'); return 1; }}
  int rc = application_bind(&ctx, &host, (atlas_tile_memory_io){{tile_write, tile_read, 0}}, 1u << 30);
  if (rc) {{ begin('F'); h32(2); h32((uint32_t)rc); tx('\\n'); return 1; }}
  /* One-time setup outside the warm window: slice live-ins into the arena. */
{live_in_copy}
  const application_parameters prm = {{(const unsigned char *)0x{PARAM_BASE:x}ull, {param_bytes}u, 0}};
  const application_parameters *parameters = &prm;
  const void *inputs[8] = {{{ext_ptrs}}};
  unsigned char *workspace = ctx.workspace;
  static application_driver_buffer buffers[{nbuf}];
  {{ application_driver_buffer table[{nbuf}] = {{{bufline[2]}}}; __builtin_memcpy(buffers, table, sizeof(table)); }}
  (void)parameters; (void)inputs; (void)workspace;
  unsigned char *arena = ctx.workspace;
  const application_driver_contexts *contexts = &ctx.dispatch;
  application_driver_state st = {{0}}, *state = &st;
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  uint64_t start = cycle();
{"".join(call_block(c) for c in range(first, last + 1))}
done:
  stamp[{n}] = cycle();
  uint64_t end = stamp[{n}];
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  if (failed_call != 0xffffffffu) {{ begin('F'); h32(3); h32(failed_call); h32((uint32_t)state->kernel_status); tx('\\n'); }}
  for (uint32_t i = 0; i < {n}u; ++i) {{ begin('T'); h32({first}u + i); h64(stamp[i + 1] - stamp[i]); tx('\\n'); }}
{checks}
  begin('W'); h64(start); h64(end); h64(host.launches); h64(host.image_loads); h64(host.imem_words_written);
  h64(io_bytes_written); h64(io_bytes_read); tx('\\n');
  begin(failed_call == 0xffffffffu && !mismatches ? 'D' : 'E'); h32({len(golden)}u); tx('\\n');
  return failed_call != 0xffffffffu || mismatches;
}}
'''
    (out / "runner.c").write_text(runner)
    env = dict(os.environ)
    env["PATH"] = f"{TOOLCHAIN}:{env.get('PATH', '')}"
    if run(["git", "-C", str(args.ide_source), "rev-parse", "HEAD"]).strip() != IDE_REVISION:
        raise ValueError("Baremetal-IDE source differs from taped-out Chipyard submodule")
    run(["cmake", "-S", str(args.ide_source), "-B", str(args.build_dir), "-DCHIP=default",
         "-DCMAKE_BUILD_TYPE=Release",
         f"-DCMAKE_TOOLCHAIN_FILE={args.ide_source / 'riscv-gcc.cmake'}"], env)
    run(["cmake", "--build", str(args.build_dir), "--target", "glossy", "-j4"], env)
    gb = args.build_dir
    elf = out / f"app-slice-{first}-{last}.riscv"
    cmd = [str(TOOLCHAIN / "riscv64-unknown-elf-gcc"), "-std=gnu11", "-march=rv64imafd",
           "-mabi=lp64d", "-mcmodel=medany", "-O1", "-static", "-nostartfiles",
           "-specs=nosys.specs", f"-I{header.parent}",
           f"-Wl,-T,{args.ide_source / 'glossy/glossy.ld'}", "-Wl,--defsym=__stack_size=0x100000"]
    cmd += [f"-Wl,--section-start={s}=0x{a:x}" for s, a in sections]
    cmd += ["-o", str(elf), str(out / "runner.c"), str(out / "runner_data.S"),
            "-Wl,--whole-archive", str(gb / "glossy/libglossy.a"), "-Wl,--no-whole-archive",
            str(gb / "platform/default/libchip-config.a"), str(gb / "driver/htif/libhtif.a"),
            str(gb / "driver/rocket-chip/rocketcore/librocketcore.a"),
            str(gb / "driver/rocket-chip/clint/libclint.a"),
            str(gb / "driver/rocket-chip/plic/libplic.a"), "-lm"]
    (out / "build.log").write_text(run(cmd, env))
    loads = sorted((int(s[3], 16), int(s[5], 16)) for s in
                   (line.split() for line in run(["readelf", "-Wl", str(elf)]).splitlines())
                   if s[:1] == ["LOAD"])
    host_end = max(lo + mem for lo, mem in loads if lo < DEVICE_WINDOW[0])
    if host_end > DEVICE_WINDOW[0]:
        raise ValueError(f"host ELF ends at 0x{host_end:x}, inside the Atlas device window")
    for name, addr in sections:
        if not any(lo <= addr < lo + mem for lo, mem in loads):
            raise ValueError(f"{name} not PT_LOAD-backed")
    receipt = {"schema": "atlas.firesim.app_slice_runner_elf.v1", "plan_sha256": sha(out / "plan.json"),
               "elf_sha256": sha(elf), "elf": str(elf), "host_elf_end": host_end,
               "combined_c_sha256": sha(combined), "parameters_sha256": sha(params_bin),
               "golden_tensors": {k: sha(v) for k, v in golden.items()},
               "validated_outputs": sorted(golden) and [r["name"] for r in io_layout
                                                         if r["role"] == "live_out_expected"
                                                         and r["name"] in golden],
               "pt_load": [{"start": lo, "mem_bytes": mem} for lo, mem in loads]}
    (out / "runner-elf.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"elf": str(elf), "sha256": receipt["elf_sha256"], "host_elf_end": hex(host_end),
                      "golden": len(golden)}))


if __name__ == "__main__":
    main()
