#!/usr/bin/env python3
"""Build a bare-metal FireSim host runner for a whole Merlin C application.

The unmodified generated ``application_combined.c`` is ``#include``d (its
constants are ``static``) and compiled with the flags of the npu_model gate
(``-std=c11 -O1 -frounding-math -ffp-contract=off``). After ``application_bind``
the runner replays every call of ``application_driver_run`` with the generated
operand expressions and then ``application_invoke``'s output copies, so the
sequence is identical to ``application_run`` while each call is timed.

Measurement, all on the 500 MHz host ``rdcycle`` (= Atlas clock):

* warm window: ``inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram``,
  from before call 0 to after the application output copies;
* per call: total cycles, Atlas wait cycles, and host io copy cycles; per
  placement totals of io write/read cycles and bytes, Atlas runtime
  program-load/start/wait ticks, image loads and IMEM words;
* two one-instruction C00 marker launches (``csrrs x30,0xC00,x0; ecall``,
  encoding taken from compiler-profiled images) bracket the window so the
  DMA25 observer's ROI histogram and Atlas DMA A/D counters cover it. The v7
  images contain no C00 read, so these are the only two markers.

UART is written only outside timed calls (progress dot every 100 calls is
between call stamps and accounted as gap). Outputs are compared word-for-word
against the npu_model functional ``actual.npz`` after the window.

Address map (inside the 4 GiB of unique target DRAM measured on the physical
U250, all below 0x1_0000_0000): host ELF 0x8000_0000, Atlas device window
0x9000_0000-0x9400_0000, I/O and expected outputs 0x9400_0000, parameter
ports actually referenced by calls at 0xA000_0000 + ABI offset; the declared
1.5 GiB modeled arena is reserved at 0xD000_0000-0x1_3000_0000 (unused).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path

import numpy as np


IDE_REVISION = "6e01715bea3e4a4015138e9583e40caa08205408"
TOOLCHAIN = Path("/scratch2/agustin/chipyard/.conda-env/riscv-tools/bin")
DRAM_LO, DRAM_HI = 0x8000_0000, 0x1_8000_0000
# Staged-hybrid layout (v6/v7 packages): all below 0x1_0000_0000.
STAGED = {"device": (0x9000_0000, 0x9400_0000), "io": (0x9400_0000, 0x9C00_0000),
          "params": 0xA000_0000, "arena": (0xD000_0000, 0x1_3000_0000)}
# Device-resident layout: the compiler owns the whole 32-bit Atlas DMA range
# 0x9000_0000-0xFFFF_FFFF (device-memory-map.json); host-only parameters and
# I/O move above 4 GiB, which job 4087 showed unique up to 0x1_7FFF_FFFF.
RESIDENT = {"device": (0x9000_0000, 0x1_0000_0000), "io": (0x1_0000_0000, 0x1_0800_0000),
            "params": 0x1_0800_0000, "arena": None}
IMEM_CAPACITY = 0x10000
C00_MARKER = (0xC0002F73, 0x00000073)
BLOCK = re.compile(
    r"  \{\n    const void \*inputs\[\d+\] = \{(?P<ins>.*?)\};\n"
    r"    void \*outputs\[\d+\] = \{(?P<outs>.*?)\};\n"
    r"    state->kernel_status = application_call_(?P<call>\d+)\(contexts->items\[(?P<item>\d+)\], inputs, outputs\);\n"
    r"    if \(state->kernel_status\) return APPLICATION_DRIVER_KERNEL_ERROR;\n"
    r"    state->completed = (?P<done>\d+)u;\n  \}\n", re.S)


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 24), b""):
            h.update(chunk)
    return h.hexdigest()


def run(argv: list[str], env: dict[str, str] | None = None) -> str:
    r = subprocess.run(argv, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
    if r.returncode:
        raise RuntimeError(f"{argv[0]} failed:\n{r.stdout[-4000:]}")
    return r.stdout


def align(x: int, a: int = 4096) -> int:
    return (x + a - 1) // a * a


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--package", type=Path, required=True)
    p.add_argument("--inputs", type=Path, required=True)
    p.add_argument("--input-keys", required=True)
    p.add_argument("--expected", type=Path, required=True, help="npu_model functional actual.npz")
    p.add_argument("--ide-source", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--bind-parameters", action="store_true",
                   help="device-resident packages: PT_LOAD the full parameter blob and call the "
                        "generated <app>_bind_parameters (SHA check + resident weight upload) before "
                        "the warm window; its cycles and io are reported separately (G record)")
    p.add_argument("--device-memory-map", type=Path,
                   help="compiler device-memory-map.json for device-resident builds: entries with "
                        "address, bytes and optional init (file relative to the package, or "
                        "parameters byte offset); switches to the device-resident layout")
    args = p.parse_args()
    pkg, out = args.package.resolve(), args.out_dir.resolve()
    layout = RESIDENT if (args.device_memory_map or args.bind_parameters) else STAGED
    DEVICE_WINDOW = layout["device"]
    IO_BASE, IO_END = layout["io"]
    PARAM_BASE = layout["params"]
    ARENA_RESERVED = layout["arena"]
    if out.exists():
        p.error("output directory must be fresh")
    manifest = json.loads((pkg / "manifest.json").read_text())
    iface = manifest["application_interface"]
    combined = pkg / "c-package" / iface["source"]
    has_params = "model_parameters" in iface   # weight-free apps (e.g. action decode) have no blob
    if has_params:
        params_bin = pkg / iface["model_parameters"]["path"]
    else:
        if args.bind_parameters:
            p.error("--bind-parameters given but the application has no model_parameters")
        params_bin = Path(os.environ.get("TMPDIR", ".")) / "atlas-app-empty-params.bin"
        params_bin.write_bytes(b"")
    dispatch = json.loads((pkg / "dispatch-c.json").read_text())
    calls = dispatch["calls"]
    src = combined.read_text()
    blocks = {int(m["call"]): m for m in BLOCK.finditer(src)}
    if len(blocks) != len(calls) or any(int(m["item"]) != c or int(m["done"]) != c + 1
                                        for c, m in blocks.items()):
        raise ValueError("driver call blocks differ from dispatch-c.json")
    table = re.search(r"  application_driver_buffer buffers\[(\d+)\]=\{(.*?)\};\n", src)
    nbuf = int(table[1])
    entries = re.findall(r"\{\(void \*\)\((.*?)\),(\d+)u\}", table[2])
    if len(entries) != nbuf:
        raise ValueError("buffer table parse failed")
    start = src.index("int application_invoke(")
    invoke = src[start:src.index("\n}\n", start)]
    tail = invoke[invoke.index("int status=application_driver_run("):]
    copies = re.findall(r"__builtin_memcpy\((outputs\[\d+\]),(.*?),(\d+)u\);", tail)
    if len(copies) != len(iface["outputs"]):
        raise ValueError("unexpected application_invoke output copies")
    arena_bytes = int(re.search(r"application_driver_run\(state,workspace,(\d+)u", tail)[1])

    # Device I/O must stay in the reserved window.
    dev = [(int(a), int(n)) for a, n in re.findall(
        r"io\.(?:write|read)\(region->io\.context,(\d+)(?:ULL|u),[^;]*?,(\d+)u\)\)", src)]
    dmap = iface.get("platform_binding", {}).get("device_memory_map")
    if dmap:
        dev += [(int(r["address"]), int(r["bytes"])) for r in dmap["fixed_ranges"]]
    lo, hi = min(a for a, _ in dev), max(a + n for a, n in dev)
    if not (DEVICE_WINDOW[0] <= lo and hi <= DEVICE_WINDOW[1]):
        raise ValueError(f"device I/O 0x{lo:x}..0x{hi:x} outside reserved device range")
    # Parameter ports referenced by any call (others are never read).
    used = sorted({int(k) for m in blocks.values()
                   for k in re.findall(r"buffers\[(\d+)\]", m["ins"] + m["outs"])})
    ranges = sorted((int(mm[1]), int(entries[k][1])) for k in used
                    if (mm := re.fullmatch(r"parameters->data\+(\d+)u", entries[k][0])))
    if args.bind_parameters:   # bind hashes and uploads the whole blob
        ranges = [(0, params_bin.stat().st_size)]
    merged: list[list[int]] = []
    for off, n in ranges:
        if merged and off <= merged[-1][1] + 65536:
            merged[-1][1] = max(merged[-1][1], off + n)
        else:
            merged.append([off, off + n])
    param_bytes = params_bin.stat().st_size

    out.mkdir(parents=True)
    keys = args.input_keys.split(",")
    with np.load(args.inputs, allow_pickle=False) as z:
        ins = [np.ascontiguousarray(z[k]) for k in keys]
    with np.load(args.expected, allow_pickle=False) as z:
        exp = [np.ascontiguousarray(z[f"output_{i}"]) for i in range(len(iface["outputs"]))]
    if "input_types" in iface:
        for v, t in zip(ins, iface["input_types"], strict=True):
            if list(v.shape) != t["shape"] or v.dtype != np.float32:
                raise ValueError("input shape/dtype differs from ABI")
        for v, t in zip(exp, iface["output_types"], strict=True):
            if list(v.shape) != t["shape"] or v.dtype != np.float32:
                raise ValueError("expected output shape/dtype differs from ABI")
    else:   # older manifests: check output byte sizes against output_staging instead
        if len(ins) != len(iface["inputs"]) or any(v.dtype != np.float32 for v in ins + exp):
            raise ValueError("input count/dtype differs from ABI")
        if [v.nbytes for v in exp] != [o["bytes"] for o in iface["output_staging"]]:
            raise ValueError("expected output bytes differ from ABI output_staging")
    cursor, io = IO_BASE, []
    asm, sections = [], []

    def place(name: str, data: bytes | None, nbytes: int) -> int:
        nonlocal cursor
        addr = cursor
        if data is not None:
            f = out / f"{name}.bin"
            f.write_bytes(data)
            asm.append(f'.section .app_{name},"a",@progbits\n.incbin "{f}"\n')
            sections.append((f".app_{name}", addr))
        io.append({"name": name, "address": addr, "bytes": nbytes,
                   "sha256": hashlib.sha256(data).hexdigest() if data is not None else None})
        cursor = align(addr + nbytes)
        return addr

    in_addr = [place(f"input{i}", v.tobytes(), v.nbytes) for i, v in enumerate(ins)]
    exp_addr = [place(f"expected{i}", v.tobytes(), v.nbytes) for i, v in enumerate(exp)]
    out_addr = [place(f"output{i}", None, v.nbytes) for i, v in enumerate(exp)]
    if cursor > IO_END:
        raise ValueError("I/O region overflow")
    with params_bin.open("rb") as blob:
        for i, (a, b) in enumerate(merged):
            blob.seek(a)
            f = out / f"param{i}.bin"
            f.write_bytes(blob.read(b - a))
            asm.append(f'.section .app_param_{i},"a",@progbits\n.incbin "{f}"\n')
            sections.append((f".app_param_{i}", PARAM_BASE + a))
    device_entries = []
    if args.device_memory_map:
        dmap = json.loads(args.device_memory_map.read_text())
        rows = dmap.get("buffers", dmap.get("entries", dmap if isinstance(dmap, list) else []))
        spans = []
        for i, e in enumerate(rows):
            a, nb = int(e["address"]), int(e["bytes"])
            if not (DEVICE_WINDOW[0] <= a and a + nb <= DEVICE_WINDOW[1]):
                raise ValueError(f"device buffer {e.get('name', i)} outside 0x9000_0000-0xFFFF_FFFF")
            spans.append((a, a + nb, e.get("name", str(i))))
            init = e.get("init") or {}
            data = None
            if "file" in init:
                data = (pkg / init["file"]).read_bytes()[:nb]
            elif "parameters_offset" in init:
                with params_bin.open("rb") as blob:
                    blob.seek(int(init["parameters_offset"]))
                    data = blob.read(nb)
            if data is not None:
                f = out / f"device{i}.bin"
                f.write_bytes(data)
                asm.append(f'.section .app_device_{i},"a",@progbits\n.incbin "{f}"\n')
                sections.append((f".app_device_{i}", a))
            device_entries.append({"name": e.get("name", str(i)), "address": a, "bytes": nb,
                                   "initialized": data is not None})
        spans.sort()
        for (a0, a1, na), (b0, _, nb_) in zip(spans, spans[1:]):
            if a1 > b0:
                raise ValueError(f"device buffers overlap: {na}/{nb_}")
    regions = [("host_elf_and_context", DRAM_LO, DEVICE_WINDOW[0]),
               ("atlas_device_range", *DEVICE_WINDOW),
               ("io_inputs_outputs_expected", IO_BASE, IO_END),
               ("parameters_blob", PARAM_BASE, PARAM_BASE + param_bytes)]
    if ARENA_RESERVED:
        regions.append(("declared_arena_reserved", *ARENA_RESERVED))
    regions.sort(key=lambda r: r[1])
    for (na, _, a1), (nb, b0, _) in zip(regions, regions[1:]):
        if a1 > b0:
            raise ValueError(f"overlap {na}/{nb}")
    if regions[0][1] < DRAM_LO or regions[-1][2] > DRAM_HI:
        raise ValueError("outside 4 GiB unique target DRAM")
    (out / "runner_data.S").write_text("\n".join(asm) + "\n")

    n = len(calls)
    placement = [1 if c["placement"] == "host" else 0 for c in calls]

    def block(c: int) -> str:
        m = blocks[c]
        ins_init = m["ins"] if m["ins"].strip() else "0"
        dot = (f"    if ({c + 1}u % 100u == 0u) {{ uint64_t g=cycle(); tx('.'); gap_print += cycle()-g; }}\n")
        return (f"  {{\n    const void *inputs[] = {{{ins_init}}};\n"
                f"    void *outputs[] = {{{m['outs']}}};\n"
                f"    uint64_t w0 = host.timings.wait_ticks, i0 = io_cycles;\n"
                f"    uint64_t t0 = cycle();\n"
                f"    state->kernel_status = application_call_{c}(contexts->items[{c}], inputs, outputs);\n"
                f"    uint64_t t1 = cycle();\n"
                f"    rec[{c}].start = t0 - start; rec[{c}].total = (uint32_t)(t1 - t0); rec[{c}].wait = (uint32_t)(host.timings.wait_ticks - w0); rec[{c}].io = (uint32_t)(io_cycles - i0);\n"
                f"    cls_total[{placement[c]}] += t1 - t0;\n"
                f"    if (state->kernel_status) {{ failed_call = {c}u; goto done; }}\n{dot}  }}\n")

    tail_c = "\n".join(f"  __builtin_memcpy({dst},{srcx},{nb}u);" for dst, srcx, nb in copies)
    checks = "\n".join(
        f"  {{ const uint32_t *a=(const uint32_t *)0x{out_addr[i]:x}u, *e=(const uint32_t *)0x{exp_addr[i]:x}u;"
        f" uint32_t bad=0, first=0xffffffffu; for (uint32_t j=0;j<{v.nbytes // 4}u;++j) if (a[j]!=e[j]) {{ if (!bad) first=j; ++bad; }}"
        f" begin('O');h32({i}u);h32(bad);h32(first);tx('\\n'); if (bad) mismatches++; }}"
        for i, v in enumerate(exp))
    incheck = "\n".join(
        f"  {{ const uint32_t *a=(const uint32_t *)0x{in_addr[i]:x}u; uint64_t s=1469598103934665603ull;"
        f" for (uint32_t j=0;j<{v.nbytes // 4}u;++j) {{ s^=a[j]; s*=1099511628211ull; }} begin('I');h32({i}u);h64(s);tx('\\n'); }}"
        for i, v in enumerate(ins))
    runner = f'''/* Generated by atlas-firesim-app-whole-runner.py for {pkg}. */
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
static uint64_t io_cycles, io_w_cycles, io_r_cycles, io_w_bytes, io_r_bytes, io_w_calls, io_r_calls;
static int tile_write(void *c, uintptr_t a, const uint8_t *s, size_t n) {{ (void)c;
  uint64_t t0 = cycle();
  if (a < 0x{DEVICE_WINDOW[0]:x}u || a + n > 0x{DEVICE_WINDOW[1]:x}u) return -1;
  __builtin_memcpy((void *)a, s, n);
  uint64_t d = cycle() - t0; io_cycles += d; io_w_cycles += d; io_w_bytes += n; ++io_w_calls; return 0; }}
static int tile_read(void *c, uintptr_t a, uint8_t *dst, size_t n) {{ (void)c;
  uint64_t t0 = cycle();
  if (a < 0x{DEVICE_WINDOW[0]:x}u || a + n > 0x{DEVICE_WINDOW[1]:x}u) return -1;
  __builtin_memcpy(dst, (const void *)a, n);
  uint64_t d = cycle() - t0; io_cycles += d; io_r_cycles += d; io_r_bytes += n; ++io_r_calls; return 0; }}
static const uint32_t c00_marker[2] = {{0x{C00_MARKER[0]:08x}u, 0x{C00_MARKER[1]:08x}u}};
static application_context ctx;
static atlas_host host;
static struct {{ uint64_t start; uint32_t total, wait, io; }} rec[{n}];
static uint64_t cls_total[2], gap_print;
static application_driver_buffer buffers[{nbuf}];
static int marker(void) {{
  /* Raw single-instruction C00 read; keeps the runtime's image cache honest. */
  mmio_wr(0, 0x40018u, 0u);
  if (!(mmio_rd(0, 0x40008u) & 1u)) return -1;
  mmio_wr(0, 0x20000u, c00_marker[0]); mmio_wr(0, 0x20004u, c00_marker[1]);
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  mmio_wr(0, 0x40018u, 1u);
  for (uint32_t i = 0; i < 100000000u; ++i) {{ uint32_t s = mmio_rd(0, 0x40008u);
    if (s == 5u) {{ mmio_wr(0, 0x40018u, 0u); atlas_host_invalidate_program(&host); return 0; }}
    if (s != 0u && s != 1u) return -2; }}
  return -3;
}}
int main(void) {{
  uint32_t failed_call = 0xffffffffu, mismatches = 0;
  begin('S'); tx('\\n');
  if (atlas_host_init(&host, (atlas_host_map){{0x20000u, 0x40000u, 0x{IMEM_CAPACITY:x}u}},
        (atlas_host_mmio){{mmio_rd, mmio_wr, 0}}, (atlas_host_memory){{1, 0, 0}}) != ATLAS_HOST_OK
      || atlas_host_set_clock(&host, clock_cb, 0) != ATLAS_HOST_OK) {{ begin('F'); h32(1); tx('\\n'); return 1; }}
  int rc = application_bind(&ctx, &host, (atlas_tile_memory_io){{tile_write, tile_read, 0}}, 1u << 30);
  if (rc) {{ begin('F'); h32(2); h32((uint32_t)rc); tx('\\n'); return 1; }}
  {f"const application_parameters prm = {{(const unsigned char *)0x{PARAM_BASE:x}u, {param_bytes}u, 0}};" if has_params else ""}
  {"const application_parameters *parameters = &prm;" if has_params else "const void *parameters = 0;"}
  {"" if not args.bind_parameters else f"""{{ uint64_t g0 = cycle();
    int brc = application_bind_parameters(&ctx, (const void *)0x{PARAM_BASE:x}ull, {param_bytes}u);
    uint64_t g1 = cycle();
    begin('G'); h64(g1 - g0); h32((uint32_t)brc); h64(io_w_bytes); h64(io_w_cycles); h64(host.launches); tx('\\n');
    if (brc) return 1;
    io_cycles = io_w_cycles = io_r_cycles = io_w_bytes = io_r_bytes = io_w_calls = io_r_calls = 0;
    parameters = &ctx.parameters; }}"""}
  const void *const inputs[{len(ins)}] = {{{", ".join(f"(const void *)0x{a:x}u" for a in in_addr)}}};
  void *const outputs[{len(exp)}] = {{{", ".join(f"(void *)0x{a:x}u" for a in out_addr)}}};
  unsigned char *workspace = ctx.workspace;
  {{ application_driver_buffer t[{nbuf}] = {{{table[2]}}}; __builtin_memcpy(buffers, t, sizeof(t)); }}
  (void)parameters;
  unsigned char *arena = workspace; (void)arena;
  const application_driver_contexts *contexts = &ctx.dispatch;
  application_driver_state st = {{0}}, *state = &st;
  begin('B'); tx('\\n');
  uint64_t k0 = cycle(); int m0 = marker(); uint64_t k1 = cycle();
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  uint64_t start = cycle();
{"".join(block(c) for c in range(n))}
{tail_c}
done:;
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  uint64_t end = cycle();
  uint64_t k2 = cycle(); int m1 = marker(); uint64_t k3 = cycle();
  begin('W'); h64(start); h64(end); h32((uint32_t)m0); h32((uint32_t)m1); tx('\\n');
  /* Marker-launch mcycle brackets: align AutoCounter local cycles to mcycle. */
  begin('K'); h64(k0); h64(k1); h64(k2); h64(k3); tx('\\n');
  if (failed_call != 0xffffffffu) {{ begin('F'); h32(3); h32(failed_call); h32((uint32_t)state->kernel_status); tx('\\n'); }}
  begin('A'); h64(cls_total[0]); h64(cls_total[1]); h64(gap_print); tx('\\n');
  begin('H'); h64(host.timings.load_ticks); h64(host.timings.start_ticks); h64(host.timings.wait_ticks);
  h64(host.launches); h64(host.image_loads); h64(host.image_reuses); h64(host.imem_words_written); tx('\\n');
  begin('Q'); h64(io_w_cycles); h64(io_r_cycles); h64(io_w_bytes); h64(io_r_bytes); h64(io_w_calls); h64(io_r_calls); tx('\\n');
{checks}
{incheck}
  begin('P'); tx('\\n');
  for (uint32_t i = 0; i < {n}u; ++i) {{ h32((uint32_t)(rec[i].start >> 8)); h32(rec[i].total); h32(rec[i].wait); h32(rec[i].io); tx('\\n'); }}
  begin(failed_call == 0xffffffffu && !mismatches && !m0 && !m1 ? 'D' : 'E'); tx('\\n');
  return 0;
}}
'''
    (out / "runner.c").write_text(runner)
    env = dict(os.environ)
    env["PATH"] = f"{TOOLCHAIN}:{env.get('PATH', '')}"
    if run(["git", "-C", str(args.ide_source), "rev-parse", "HEAD"]).strip() != IDE_REVISION:
        raise ValueError("Baremetal-IDE source differs from taped-out Chipyard submodule")
    run(["cmake", "-S", str(args.ide_source), "-B", str(args.build_dir), "-DCHIP=default",
         "-DCMAKE_BUILD_TYPE=Release", f"-DCMAKE_TOOLCHAIN_FILE={args.ide_source / 'riscv-gcc.cmake'}"], env)
    run(["cmake", "--build", str(args.build_dir), "--target", "glossy", "-j4"], env)
    gb = args.build_dir
    elf = out / "app-whole.riscv"
    cmd = [str(TOOLCHAIN / "riscv64-unknown-elf-gcc"), "-std=c11", "-O1", "-frounding-math",
           "-ffp-contract=off", "-march=rv64imafd", "-mabi=lp64d", "-mcmodel=medany", "-static",
           "-nostartfiles", "-specs=nosys.specs", f"-I{combined.parent}",
           f"-Wl,-T,{args.ide_source / 'glossy/glossy.ld'}", "-Wl,--defsym=__stack_size=0x100000"]
    cmd += [f"-Wl,--section-start={s}=0x{a:x}" for s, a in sections]
    cmd += ["-o", str(elf), str(out / "runner.c"), str(out / "runner_data.S"),
            "-Wl,--whole-archive", str(gb / "glossy/libglossy.a"), "-Wl,--no-whole-archive",
            str(gb / "platform/default/libchip-config.a"), str(gb / "driver/htif/libhtif.a"),
            str(gb / "driver/rocket-chip/rocketcore/librocketcore.a"),
            str(gb / "driver/rocket-chip/clint/libclint.a"), str(gb / "driver/rocket-chip/plic/libplic.a")]
    (out / "build.log").write_text(run(cmd, env))
    loads = sorted((int(s[3], 16), int(s[4], 16), int(s[5], 16)) for s in
                   (line.split() for line in run(["readelf", "-Wl", str(elf)]).splitlines())
                   if s[:1] == ["LOAD"])
    host_end = max(a + m for a, _, m in loads if a < DEVICE_WINDOW[0])
    if host_end > DEVICE_WINDOW[0]:
        raise ValueError(f"host image ends at 0x{host_end:x}")
    for s, a in sections:
        if not any(lo <= a < lo + fs for lo, fs, _ in loads):
            raise ValueError(f"{s} not file-backed")
    receipt = {
        "schema": "atlas.firesim.app_whole_runner_elf.v1", "package": str(pkg),
        "manifest_sha256": sha(pkg / "manifest.json"), "combined_c_sha256": sha(combined),
        "parameters_sha256": sha(params_bin), "inputs_npz_sha256": sha(args.inputs),
        "input_keys": keys, "expected_npz_sha256": sha(args.expected),
        "expected_output_sha256": [hashlib.sha256(v.tobytes()).hexdigest() for v in exp],
        "elf_sha256": sha(elf), "elf": str(elf), "host_image_end": host_end,
        "calls": n, "host_calls": sum(placement), "arena_bytes": arena_bytes,
        "device_io_span": [lo, hi], "parameter_ports_loaded": len(ranges),
        "parameter_bytes_loaded": sum(b - a for a, b in merged),
        "regions": [{"name": r[0], "start": r[1], "end": r[2]} for r in regions],
        "layout": "device_resident" if args.device_memory_map else "staged_hybrid",
        "device_memory_map_sha256": sha(args.device_memory_map) if args.device_memory_map else None,
        "device_buffers": device_entries,
        "per_call_record": "start>>8 (relative to window start, 256-cycle units), total, wait, io (hex32 each)",
        "io": io, "c00_marker_words": list(C00_MARKER),
        "compile_flags": cmd[1:11],
        "pt_load": [{"start": a, "file_bytes": f, "mem_bytes": m} for a, f, m in loads],
    }
    (out / "runner-elf.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({k: receipt[k] for k in ("elf", "elf_sha256", "host_image_end", "calls",
                                               "parameter_bytes_loaded")}))


if __name__ == "__main__":
    main()
