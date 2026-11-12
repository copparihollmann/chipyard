#!/usr/bin/env python3
"""Build a SHA-checked Rocket host for profiled, resident SmolVLA gate images.

The Atlas programs and operands come only from the compiler/model packet. This
script emits host staging/checking code; it never creates Atlas instructions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path


PACKET_SHA = "64ef01aa67a18befe8c535989bac70b041bb3ff4f7e13e968a10d0d529a23d37"
MODEL_SHA = "97611c6abfd873386a83c700975eed9b5423e72d0b7db9b80e400e6e2b09f2bb"
COMPILE_SHA = "24b5c495f0eeb9e94d496eae57ae25a2fdd1ce48ad1c316772dc17b5fb0016fc"
VMEM_SIZE = 1 << 20
IMEM_SIZE = 1 << 16
OUTPUT_START = 0xB9000
OUTPUT_SIZE = 0x40000
PHASE_GROUPS = (14, 14, 4)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checked_file(root: Path, item: dict) -> bytes:
    path = root / item["file"]
    data = path.read_bytes()
    if len(data) != item["bytes"] or digest(data) != item["sha256"]:
        raise ValueError(f"Packet blob changed: {path}")
    if len(data) % 4 or item["vmem_byte"] % 4:
        raise ValueError(f"Unaligned packet blob: {path}")
    if item["vmem_byte"] + len(data) > VMEM_SIZE:
        raise ValueError(f"Packet blob exceeds VMEM: {path}")
    return data


def word_array(name: str, data: bytes) -> str:
    words = struct.unpack(f"<{len(data) // 4}I", data)
    lines = [f"static const uint32_t {name}[{len(words)}] = {{"]
    for start in range(0, len(words), 8):
        lines.append("  " + ", ".join(f"0x{word:08x}u" for word in words[start : start + 8]) + ",")
    lines.append("};")
    return "\n".join(lines)


def validate(packet_path: Path, model_path: Path, compile_path: Path) -> tuple[dict, dict, list[dict], dict[str, bytes]]:
    if digest(packet_path.read_bytes()) != PACKET_SHA or digest(model_path.read_bytes()) != MODEL_SHA:
        raise ValueError("Pinned packet or model receipt changed")
    if digest(compile_path.read_bytes()) != COMPILE_SHA:
        raise ValueError("Pinned compiler manifest changed")
    packet = json.loads(packet_path.read_text())
    model = json.loads(model_path.read_text())
    compiled = json.loads(compile_path.read_text())
    if (packet["schema"] != "merlin.smolvla_gate_full_three_phase_profiled_host_packet.v1"
            or packet["model_receipt_sha256"] != MODEL_SHA
            or packet["compile_manifest_sha256"] != COMPILE_SHA
            or packet["mixed_units"] or packet["vmem_limit_bytes"] != VMEM_SIZE
            or packet["imem_limit_bytes"] != IMEM_SIZE
            or packet["mode_flag"] != "--atlas-bringup-no-dram"
            or packet["profile_flag"] != "--bringup-profile-kernel-cycles"
            or packet["selected_rtl_revision"] != "0079c0541111197741a231c002e3843fa6f545b2"
            or packet["activation"]["vmem_byte"] != 0x1000
            or packet["output_initial"]["vmem_byte"] != OUTPUT_START
            or packet["output_expected"]["vmem_byte"] != OUTPUT_START
            or [p["bytes"] for p in packet["phase_uploads"]] != [659456, 659456, 188416]
            or any(p["vmem_byte"] != 0x18000 for p in packet["phase_uploads"])
            or [x["phase"] for x in packet["phase_uploads"]] != [0, 1, 2]
            or len(packet["entries"]) != 32):
        raise ValueError("Unsupported full-gate packet layout")
    if (model["total_images"] != 32 or model["requires_dram"]
            or model["dma_instruction_count"] or model["private_pack_scratch"] != [0, 2048]
            or model["vmem_rehydrated_between_launches"]
            or model["kernel_cycle_profile"]["schema"] != "atlas.dbg1_c00_delta32.v1"
            or model["valid_useful_macs"] != 73728000
            or model["compute_cycles_excluding_upload"] != 365504
            or model["instret_sum"] != 46260
            or [sample["omitted_vmem_background_byte"] for sample in model["samples"]] != [0xCD, 0x5A]
            or any(s["kernel_cycles_dbg1_sum"] != 365280 for s in model["samples"])):
        raise ValueError("Full-gate model proof changed")
    if (compiled["selected_rtl_revision"] != packet["selected_rtl_revision"]
            or compiled["source_fixture_sha256"] != packet["source_fixture_sha256"]
            or len(compiled["entries"]) != 32):
        raise ValueError("Compiler/source provenance differs")
    root = packet_path.parent
    blobs: dict[str, bytes] = {}
    for name in ("activation", "output_initial", "output_expected"):
        blobs[name] = checked_file(root, packet[name])
    if blobs["output_initial"] != bytes([0xA5]) * OUTPUT_SIZE:
        raise ValueError("Output sentinel is not the required A5 pattern")
    for phase, item in enumerate(packet["phase_uploads"]):
        blobs[f"weight{phase}"] = checked_file(root, item)
    if (packet["activation"]["vmem_byte"] + len(blobs["activation"]) != 0x18000
            or 0x18000 + len(blobs["weight0"]) != OUTPUT_START
            or len(blobs["output_expected"]) != OUTPUT_SIZE):
        raise ValueError("Activation, weight, or output interval differs")
    entries = packet["entries"]
    tile_offsets: set[int] = set()
    for index, entry in enumerate(entries):
        phase = 0 if index < 14 else 1 if index < 28 else 2
        group = index if phase == 0 else index - 14 if phase == 1 else index - 28
        if (entry["phase"], entry["group"]) != (phase, group):
            raise ValueError("Group order differs from 14/14/4")
        compiled_entry = compiled["entries"][index]
        if (compiled_entry["program_sha256"] != entry["program_sha256"]
                or compiled_entry["program_bytes"] != entry["program_bytes"]
                or compiled_entry["output_oracle_hashes"]
                != [tile["sha256"] for tile in entry["output_tiles"]]):
            raise ValueError("Compiler entry does not bind host program/oracles")
        for sample in model["samples"]:
            observed = sample["phase_samples"][phase]["groups"][group]
            if (observed["program_sha256"] != entry["program_sha256"]
                    or observed["kernel_cycles_dbg1"] != entry["kernel_cycles_dbg1_model"]
                    or observed["instret"] != entry["instret_delta32_c01_model"]
                    or observed["output_tile_sha256"]
                    != [tile["sha256"] for tile in entry["output_tiles"]]):
                raise ValueError("Same-core model entry differs from host program/oracles")
        program = (root / entry["program_file"]).read_bytes()
        if (len(program) != entry["program_bytes"] or digest(program) != entry["program_sha256"]
                or len(program) > IMEM_SIZE or len(program) % 4):
            raise ValueError(f"Program changed: {entry['program_file']}")
        c00_reads = sum(
            (word & 0x7F) == 0x73 and (word >> 20) == 0xC00 and ((word >> 12) & 7) == 2
            for (word,) in struct.iter_unpack("<I", program)
        )
        if c00_reads != 2:
            raise ValueError(f"Program needs two profiled C00 reads: {entry['program_file']}")
        if len(entry["output_tiles"]) != 4:
            raise ValueError("Each group must produce four output tiles")
        for tile in entry["output_tiles"]:
            offset = tile["vmem_byte"] - OUTPUT_START
            if (tile["bytes"] != 2048 or offset < 0 or offset + 2048 > OUTPUT_SIZE
                    or offset % 2048 or offset in tile_offsets
                    or digest(blobs["output_expected"][offset : offset + 2048]) != tile["sha256"]):
                raise ValueError("Output tile coverage/oracle differs")
            tile_offsets.add(offset)
        blobs[f"program{index}"] = program
    if tile_offsets != set(range(0, OUTPUT_SIZE, 2048)):
        raise ValueError("32 programs do not cover entire output region")
    return packet, model, entries, blobs


def generate(packet: dict, entries: list[dict], blobs: dict[str, bytes], count: int) -> str:
    active = entries[:count]
    last_phase = active[-1]["phase"]
    chunks = ["#include <stdint.h>", "#define VMEM ((uintptr_t)0x20000000u)",
              "#define IMEM ((uintptr_t)0x00020000u)", "#define CTRL ((uintptr_t)0x00040000u)",
              "static inline uint32_t rd(uintptr_t a) { return *(volatile uint32_t *)a; }",
              "static inline void wr(uintptr_t a, uint32_t v) { *(volatile uint32_t *)a = v; }",
              "static uint32_t expected_vmem[262144];"]
    chunks.append(word_array("activation", blobs["activation"]))
    for phase in range(last_phase + 1):
        chunks.append(word_array(f"weight_{phase}", blobs[f"weight{phase}"]))
    chunks.append(word_array("expected_output", blobs["output_expected"]))
    for index in range(count):
        chunks.append(word_array(f"program_{index}", blobs[f"program{index}"]))
    chunks.append("""
typedef struct {
  const uint32_t *program;
  uint32_t program_words, phase, group, dbg1, instret;
  uint32_t output_offsets[4];
} Entry;
""")
    rows = []
    for index, entry in enumerate(active):
        offsets = ", ".join(f"0x{tile['vmem_byte']:05x}u" for tile in entry["output_tiles"])
        rows.append(f"  {{program_{index}, {len(blobs[f'program{index}']) // 4}u, "
                    f"{entry['phase']}u, {entry['group']}u, {entry['kernel_cycles_dbg1_model']}u, "
                    f"{entry['instret_delta32_c01_model']}u, {{{offsets}}}}},")
    chunks.append(f"static const Entry entries[{count}] = {{\n" + "\n".join(rows) + "\n};")
    weights = ", ".join(f"weight_{p}" for p in range(last_phase + 1))
    sizes = ", ".join(f"{len(blobs[f'weight{p}']) // 4}u" for p in range(last_phase + 1))
    chunks.append(f"static const uint32_t *const weights[] = {{{weights}}};")
    chunks.append(f"static const uint32_t weight_words[] = {{{sizes}}};")
    chunks.append(f"static const uint32_t group_count = {count}u;")
    chunks.append("""
static uint64_t host_cycle(void) { uint64_t n; __asm__ volatile("rdcycle %0" : "=r"(n)); return n; }
static void uart_tx(char c) {
  const uintptr_t uart = 0x10020000u;
  for (unsigned i = 0; i < 100000; ++i) if (!(rd(uart) & 0x80000000u)) break;
  wr(uart, (uint32_t)(unsigned char)c);
}
static void uart_begin(char c) {
  const uintptr_t uart = 0x10020000u;
  wr(uart + 0x18u, 4340u);
  wr(uart + 0x08u, 1u);
  uart_tx(c);
}
static void hex32(uint32_t v) {
  const char d[] = "0123456789abcdef";
  for (int shift = 28; shift >= 0; shift -= 4) uart_tx(d[(v >> shift) & 15]);
}
static void hex64(uint64_t v) { hex32((uint32_t)(v >> 32)); hex32((uint32_t)v); }
static int fail(unsigned code, unsigned phase, unsigned group, unsigned detail) {
  uart_begin('F'); hex32(code); hex32((phase << 16) | group); hex32(detail); uart_tx('\\n');
  return 1;
}
static uint64_t stage(uint32_t offset, const uint32_t *data, uint32_t words) {
  uint64_t start = host_cycle();
  for (uint32_t i = 0; i < words; ++i) {
    expected_vmem[offset / 4 + i] = data[i];
    wr(VMEM + offset + 4 * i, data[i]);
  }
  return host_cycle() - start;
}
static int verify_region(uint32_t offset, uint32_t words, unsigned phase, unsigned group) {
  for (uint32_t i = 0; i < words; ++i) {
    uint32_t actual = rd(VMEM + offset + 4 * i);
    if (actual != expected_vmem[offset / 4 + i])
      return fail(1, phase, group, offset + 4 * i);
  }
  return 0;
}
static int verify_protected_vmem(unsigned phase, unsigned group) {
  // The compiler/model allows only the private 0..2047-byte PACK scratch to change.
  return verify_region(2048, 262144 - 512, phase, group);
}
int main(void) {
  uint64_t staged_host_cycles = 0;
  uint32_t staged_bytes = 0;
  uint32_t dbg1_sum = 0, instret_sum = 0;
  wr(CTRL + 0x18u, 0);
  uint32_t status = rd(CTRL + 0x08u);
  if (status != 1 && status != 5) return fail(2, 0, 0, status);
  uint64_t begin = host_cycle();
  for (uint32_t i = 0; i < 262144; ++i) {
    expected_vmem[i] = 0xcdcdcdcdu;
    wr(VMEM + 4 * i, 0xcdcdcdcdu);
  }
  staged_host_cycles += host_cycle() - begin;
  staged_bytes += 1048576u;
  staged_host_cycles += stage(0x1000u, activation, 23552u);
  staged_bytes += 94208u;
  begin = host_cycle();
  for (uint32_t i = 0; i < 65536; ++i) {
    expected_vmem[0xb9000u / 4 + i] = 0xa5a5a5a5u;
    wr(VMEM + 0xb9000u + 4 * i, 0xa5a5a5a5u);
  }
  staged_host_cycles += host_cycle() - begin;
  staged_bytes += 262144u;
  if (verify_region(0x1000u, 23552u, 0, 0)) return 1;
  if (verify_region(0xb9000u, 65536u, 0, 0)) return 1;
  unsigned last_phase = 3;
  for (uint32_t index = 0; index < group_count; ++index) {
    const Entry *e = &entries[index];
    if (e->phase != last_phase) {
      staged_host_cycles += stage(0x18000u, weights[e->phase], weight_words[e->phase]);
      staged_bytes += weight_words[e->phase] * 4u;
      if (verify_region(0x18000u, weight_words[e->phase], e->phase, e->group)) return 1;
      last_phase = e->phase;
    }
    wr(CTRL + 0x18u, 0);
    status = rd(CTRL + 0x08u);
    if (status != 1 && status != 5) return fail(3, e->phase, e->group, status);
    wr(CTRL + 0x10u, 0); wr(CTRL + 0x14u, 0); wr(CTRL + 0x04u, 0);
    begin = host_cycle();
    for (uint32_t i = 0; i < e->program_words; ++i) wr(IMEM + 4 * i, e->program[i]);
    __asm__ volatile("fence iorw,iorw" ::: "memory");
    staged_host_cycles += host_cycle() - begin;
    staged_bytes += 4u * e->program_words;
    wr(CTRL + 0x18u, 1);
    uint32_t polls;
    for (polls = 0; polls < 300000; ++polls) {
      status = rd(CTRL + 0x08u);
      if (status == 5) break;
      if (status != 0 && status != 1) return fail(4, e->phase, e->group, status);
    }
    if (polls == 300000) return fail(5, e->phase, e->group, status);
    if (rd(CTRL + 0x18u) != 0) return fail(6, e->phase, e->group, rd(CTRL + 0x18u));
    uint32_t dbg1 = rd(CTRL + 0x14u), instret = rd(CTRL + 0x04u);
    if (dbg1 != e->dbg1) return fail(7, e->phase, e->group, dbg1);
    if (instret != e->instret) return fail(8, e->phase, e->group, instret);
    dbg1_sum += dbg1; instret_sum += instret;
    for (unsigned tile = 0; tile < 4; ++tile) {
      uint32_t at = e->output_offsets[tile];
      for (unsigned word = 0; word < 512; ++word)
        expected_vmem[(at / 4) + word] = expected_output[(at - 0xb9000u) / 4 + word];
      if (verify_region(at, 512, e->phase, e->group)) return 1;
    }
    if (verify_protected_vmem(e->phase, e->group)) return 1;
    uart_begin('G'); hex32((e->phase << 16) | e->group); hex32(dbg1); hex32(instret); uart_tx('\\n');
  }
  uart_begin('S'); hex64(staged_host_cycles); hex32(staged_bytes); uart_tx('\\n');
  uart_begin('Z'); hex32(group_count); hex32(dbg1_sum); hex32(instret_sum); uart_tx('\\n');
  return 0;
}
""")
    return "\n\n".join(chunks) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packet", type=Path, required=True)
    parser.add_argument("--model-receipt", type=Path, required=True)
    parser.add_argument("--compile-manifest", type=Path, required=True)
    parser.add_argument("--groups", type=int, choices=(2, 32), required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    packet, model, entries, blobs = validate(args.packet, args.model_receipt, args.compile_manifest)
    source = generate(packet, entries, blobs, args.groups)
    if args.out.exists():
        raise ValueError("Host source output must be a fresh path")
    args.out.write_text(source)
    active = entries[: args.groups]
    receipt = {
        "schema": "atlas.firesim.u250_full_gate_host_source.v1",
        "packet_sha256": PACKET_SHA,
        "model_receipt_sha256": MODEL_SHA,
        "compile_manifest_sha256": COMPILE_SHA,
        "source_sha256": digest(source.encode()),
        "program_sha256": [entry["program_sha256"] for entry in active],
        "groups": args.groups,
        "expected_dbg1_sum": sum(entry["kernel_cycles_dbg1_model"] for entry in active),
        "expected_instret_sum": sum(entry["instret_delta32_c01_model"] for entry in active),
        "output_check_scope": "all protected VMEM bytes 0x800..0xfffff after each group; private 0..0x7ff excluded",
        "host_staging_bytes_declared": (VMEM_SIZE + packet["activation"]["bytes"]
                                        + packet["output_initial"]["bytes"]
                                        + sum(packet["phase_uploads"][p]["bytes"]
                                              for p in range(active[-1]["phase"] + 1))
                                        + sum(entry["program_bytes"] for entry in active)),
        "atlas_dma_bytes": 0,
    }
    args.out.with_suffix(".receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"source": str(args.out), "sha256": receipt["source_sha256"],
                      "groups": args.groups, "expected_dbg1_sum": receipt["expected_dbg1_sum"],
                      "host_staging_bytes_declared": receipt["host_staging_bytes_declared"]}))


if __name__ == "__main__":
    main()
