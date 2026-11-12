#!/usr/bin/env python3
"""Generate a warm-run Rocket host from a qualified compiler vision packet.

The assembler emits dedicated file-backed ELF sections for DDR3 operands,
output sentinel, and status. FESVR establishes the declared DRAM-ready state;
the measured Rocket mcycle interval starts before per-invocation IMEM loading
and ends when Atlas reports completion. All input/output checks are outside
that interval. No Atlas program word is edited here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


SCHEMA = "atlas.vision_qproj_profiled_firesim_handoff.v1"
PROBE_SCHEMA = "atlas.dma_concurrency_probe.v1"
QUALIFIED_STATUSES = ("QUALIFIED", "TWO_SEED_EXACT_NPU_MODEL")
SYSTEM_BOUNDARY = "inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram"
# Rocket-ISA host core and Atlas share the single 500 MHz FireSim target clock
# (FireSim-generated.const.h has one ClockInfo, clock_500.0MHz, ratio 1/1).
TARGET_CLOCK_HZ = 500_000_000
# Warm-window completion deadline on the host core mcycle (target cycles).
POLL_DEADLINE_CYCLES = 1_500_000_000


def packet_qualified(packet: dict) -> bool:
    status = packet.get("qualification_status", "")
    return (status.startswith(QUALIFIED_STATUSES) and "PENDING" not in status
            and not packet.get("model_proof_scope", "").startswith("unprofiled"))


def select_variant(packet: dict, variant: str) -> dict:
    variants = packet.get("variants", {})
    if variant not in variants:
        raise ValueError(f"packet has no variant {variant!r}; choose from {sorted(variants)}")
    row = variants[variant]
    if "model_two_seed" in row:            # DMA concurrency probe packet layout
        seeds = row["model_two_seed"]
        if len(seeds) < 2 or not all(x.get("exact") for x in seeds) or len({x["cycles"] for x in seeds}) != 1:
            raise ValueError("probe variant lacks two exact model seeds")
        return row
    if any(len(seed.get("sha256", "")) != 64 for seed in row["model_two_seed_receipts"].values()) \
            or len(row["model_two_seed_receipts"]) < 2:
        raise ValueError("variant lacks two exact model seed receipts")
    cycles = {seed["cycles"] for seed in row["model_two_seed_receipts"].values()}
    if len(cycles) != 1:
        raise ValueError("variant model seeds disagree on cycles")
    return row


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verified_blob(folder: Path, name: str, size: int, digest: str) -> Path:
    rel = Path(name)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"unsafe packet path: {name}")
    path = folder / rel
    if not path.is_file() or path.stat().st_size != size or sha(path) != digest:
        raise ValueError(f"packet blob changed: {name}")
    if size % 4:
        raise ValueError(f"blob is not word aligned: {name}")
    return path


def incbin(section: str, symbol: str, path: Path, writable: bool = False) -> str:
    flags = "aw" if writable else "a"
    if '"' in str(path):
        raise ValueError("quote in packet path")
    return (f'.section {section},"{flags}",@progbits\n'
            f'.p2align 5\n.globl {symbol}\n{symbol}:\n'
            f'.incbin "{path}"\n')


def fill(section: str, symbol: str, size: int, value: int) -> str:
    return (f'.section {section},"aw",@progbits\n'
            f'.p2align 5\n.globl {symbol}\n{symbol}:\n'
            f'.fill {size},1,{value}\n')


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--variant", required=True,
                   help="packet variants key, e.g. ordered, resident-a, resident-a-exp-hoist")
    p.add_argument("--out-c", type=Path, required=True)
    p.add_argument("--out-s", type=Path, required=True)
    p.add_argument("--out-receipt", type=Path, required=True)
    args = p.parse_args()
    for path in (args.out_c, args.out_s, args.out_receipt):
        if path.exists():
            p.error(f"output already exists: {path}")
    packet = json.loads(args.manifest.read_text())
    probe = packet.get("schema") == PROBE_SCHEMA
    if probe:
        variant_row = packet.get("variants", {}).get(args.variant, {})
        packet.setdefault("profile_markers", [
            {"csr_address": 0xC00, "word_index": i} for i in variant_row.get("profile_marker_words", [])[::2][:2]])
    if not probe and (packet.get("schema") != SCHEMA or packet.get("shape_mnk") != [1024, 768, 768]
            or not packet.get("compiler_pipeline", "").startswith(
                "registered --atlas-compile=profile-kernel-cycles=true")
            or packet.get("profile_markers", [{}])[0].get("csr_address") != 0xC00
            or len([m for m in packet.get("profile_markers", [])
                    if m.get("csr_address") == 0xC00]) != 2):
        raise ValueError("vision packet or C00 marker contract changed")
    if not packet_qualified(packet):
        raise ValueError("vision packet lacks two-seed model qualification (PENDING refused)")
    variant = select_variant(packet, args.variant)
    if variant["program_bytes"] > 65536:
        raise ValueError("program exceeds 64KiB IMEM")
    folder = args.manifest.parent
    prog = verified_blob(folder, variant["program"], variant["program_bytes"],
                         variant["program_sha256"])
    windows = packet["dram_windows"]
    if (len(windows) != 4 and not probe) or not windows or any(w["role"] != "input" for w in windows):
        raise ValueError("expected four vision DRAM input windows")
    expected = packet["expected_output"]
    exp_path = verified_blob(folder, expected["name"], expected["bytes"],
                             expected["sha256"])
    addresses = []
    asm = [incbin(".rodata.vision_program", "vision_program", prog),
           incbin(".rodata.vision_expected", "vision_expected", exp_path)]
    declarations = ["extern const uint32_t vision_program[];",
                    "extern const uint32_t vision_expected[];",
                    "extern volatile uint32_t vision_output[];",
                    "extern volatile uint32_t vision_status[];"]
    addr_checks = [f"(uintptr_t)vision_output != 0x{expected['address']:x}ull",
                   f"(uintptr_t)vision_status != 0x{packet['status_word']['address']:x}ull"]
    post_checks = []
    link_sections = []
    interval_rows = []
    for i, w in enumerate(windows):
        if not w.get("stage_before_launch") or not w.get("preserve_after_launch"):
            raise ValueError("vision input staging or preservation contract changed")
        path = verified_blob(folder, w["name"], w["bytes"], w["sha256"])
        section = f".dram_vision_input_{i}"
        sym = f"vision_input_{i}"
        asm.append(incbin(section, sym, path))
        asm.append(incbin(f".rodata.vision_input_ref_{i}", f"vision_input_ref_{i}", path))
        declarations.extend((f"extern volatile const uint32_t {sym}[];",
                             f"extern const uint32_t vision_input_ref_{i}[];"))
        addr_checks.append(f"(uintptr_t){sym} != 0x{w['address']:x}ull")
        check = (f"for (uint32_t j=0;j<{w['bytes']//4}u;++j) "
                 f"if ({sym}[j]!=vision_input_ref_{i}[j]) return fail(%u,j);")
        post_checks.append(check % (20 + i))
        addresses.append((w["address"], w["address"] + w["bytes"], section))
        link_sections.append({"section": section, "address": w["address"]})
        interval_rows.append({"name": w["name"], "address": w["address"],
                              "bytes": w["bytes"], "sha256": w["sha256"]})
    output_section = ".dram_vision_output"
    status_section = ".dram_vision_status"
    asm.append(fill(output_section, "vision_output", expected["bytes"],
                    expected["initial_sentinel_byte"]))
    asm.append(fill(status_section, "vision_status", packet["status_word"]["bytes"], 0))
    for row, section in ((expected, output_section),
                         (packet["status_word"], status_section)):
        addresses.append((row["address"], row["address"] + row["bytes"], section))
        link_sections.append({"section": section, "address": row["address"]})
    if addresses != sorted(addresses) or any(a[1] > b[0] for a, b in zip(addresses, addresses[1:])):
        raise ValueError("overlapping or non-monotonic DDR3 windows")
    if addresses[0][0] < 0x90000000 or addresses[-1][1] > 0xC0000000:
        raise ValueError("DDR3 windows outside isolated host payload range")
    if packet["status_word"].get("expected_u32") != 0 or (expected["bytes"] != 1572864 and not probe):
        raise ValueError("vision output/status contract changed")
    if not probe and not re.fullmatch(r"[0-9a-f]{64}", packet["source_quantization_id"]):
        raise ValueError("source quantization ID malformed")
    c = r'''#include <stdint.h>
#define CTRL ((uintptr_t)0x00040000u)
#define IMEM ((uintptr_t)0x00020000u)
static inline uint32_t rd(uintptr_t a) { return *(volatile uint32_t *)a; }
static inline void wr(uintptr_t a,uint32_t v) { *(volatile uint32_t *)a=v; }
static inline uint64_t cycle(void) { uint64_t n; __asm__ volatile("rdcycle %0" : "=r"(n)); return n; }
static void tx(char c) {
  const uintptr_t u=0x10020000u;
  for (unsigned i=0;i<100000u;++i) if (!(rd(u)&0x80000000u)) break;
  wr(u,(uint32_t)(unsigned char)c);
}
static void begin(char c) { const uintptr_t u=0x10020000u;
  wr(u+0x18u,4340u); wr(u+0x08u,1u); tx(c); }
static void h32(uint32_t x) { const char d[]="0123456789abcdef";
  for (int n=28;n>=0;n-=4) tx(d[(x>>n)&15]); }
static void h64(uint64_t x) { h32((uint32_t)(x>>32));h32((uint32_t)x); }
static int fail(uint32_t code,uint32_t index) { begin('F');h32(code);h32(index);tx('\n');return 1; }
'''
    c += "\n".join(declarations) + "\n"
    c += f'''int main(void) {{
  if ({" || ".join(addr_checks)}) return fail(1u,0u);
  wr(CTRL+0x18u,0u);
  uint32_t status=rd(CTRL+0x08u);
  if (status!=1u && status!=5u) return fail(2u,status);
  /* Do not read DRAM operand/output lines on Rocket before Atlas DMA.
     Rocket cache is not coherent with Atlas writes; pre-reading output
     sentinel could make the post-run verification see stale cache data. */
  wr(CTRL+0x10u,0u);wr(CTRL+0x14u,0u);wr(CTRL+0x04u,0u);
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  uint64_t start=cycle();
  for (uint32_t j=0;j<{variant['program_bytes']//4}u;++j) wr(IMEM+4u*j,vision_program[j]);
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  wr(CTRL+0x18u,1u);
  uint64_t end;
  for (;;) {{
    status=rd(CTRL+0x08u);
    end=cycle();
    if (status==5u) break;
    if (status!=0u && status!=1u) return fail(5u,status);
    if (end-start>{POLL_DEADLINE_CYCLES}ull) return fail(6u,status);
  }}
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  if (rd(CTRL+0x18u)!=0u) return fail(7u,rd(CTRL+0x18u));
  uint32_t dbg1=rd(CTRL+0x14u), instret=rd(CTRL+0x04u);
  __asm__ volatile("fence iorw,iorw" ::: "memory");
  if (!dbg1 || !instret || end<=start) return fail(8u,dbg1);
  for (uint32_t j=0;j<{expected['bytes']//4}u;++j)
    if (vision_output[j]!=vision_expected[j]) return fail(9u,j);
  {"\n  ".join(post_checks)}
  if (vision_status[0]!=0u) return fail(30u,vision_status[0]);
  begin('V');h64(start);h64(end);h32(dbg1);h32(instret);tx('\\n');
  return 0;
}}
'''
    args.out_c.write_text(c)
    args.out_s.write_text("\n".join(asm))
    receipt = {
        "schema": "atlas.firesim.vision_qproj_host_source.v1",
        "packet_sha256": sha(args.manifest),
        "qualification_status": packet["qualification_status"],
        "variant": args.variant,
        "program_sha256": variant["program_sha256"],
        "program_bytes": variant["program_bytes"],
        "generated_atlas_dma": variant.get("generated_atlas_dma", variant.get("generated_dma")),
        "model_cycles": (variant["model_two_seed"][0]["cycles"] if probe else
                         next(iter(variant["model_two_seed_receipts"].values()))["cycles"]),
        "source_valid_macs": packet.get("source_valid_macs"),
        "source_quantization_id": packet.get("source_quantization_id"),
        "source_sha256": sha(args.out_c),
        "assembly_sha256": sha(args.out_s),
        "link_sections": link_sections,
        "dram_inputs": interval_rows,
        "output_address": expected["address"],
        "output_bytes": expected["bytes"],
        "output_sha256": expected["sha256"],
        "system_window_boundary": SYSTEM_BOUNDARY,
        "system_window_clock_id": "chiptop0_host_core_mcycle",
        "system_window_clock_hz": TARGET_CLOCK_HZ,
        "atlas_clock_hz": TARGET_CLOCK_HZ,
        "poll_deadline_cycles": POLL_DEADLINE_CYCLES,
        "system_window_includes": "per_invocation_imem_load_host_dispatch_and_atlas_dma",
        "validation_outside_system_window": True,
        "cache_coherence_strategy": "FESVR_PT_LOAD_before_Rocket; no CPU operand/output reads before Atlas DMA; postrun readback only",
    }
    args.out_receipt.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
