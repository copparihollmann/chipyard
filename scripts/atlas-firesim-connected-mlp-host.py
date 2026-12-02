#!/usr/bin/env python3
"""Generate a Rocket host for compiler-produced connected MLP Atlas programs."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checked(root: Path, row: dict) -> bytes:
    relative = Path(row["file"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Unsafe packet path")
    raw = (root / relative).read_bytes()
    if len(raw) != row["bytes"] or sha(raw) != row["sha256"]:
        raise ValueError(f"Packet blob differs: {relative}")
    return raw


def c_words(name: str, raw: bytes) -> str:
    if len(raw) % 4:
        raise ValueError("Word array is unaligned")
    words = struct.unpack(f"<{len(raw) // 4}I", raw)
    rows = [f"static const uint32_t {name}[{len(words)}] = {{"]
    for start in range(0, len(words), 8):
        rows.append("  " + ", ".join(f"0x{word:08x}u" for word in words[start:start + 8]) + ",")
    rows.append("};")
    return "\n".join(rows)


def generate(packet: dict, root: Path, count: int) -> tuple[str, dict]:
    phases = packet["phases"][:count]
    if (packet["schema"] != "atlas.firesim.connected_mlp_compiler_prefetch_host_packet.v1"
            or packet["vmem_bytes"] != 1048576 or packet["imem_limit_bytes"] != 65536
            or packet["initial_vmem_fill_byte"] != 0xCD
            or packet["requires_dram"] or packet["atlas_dma_bytes"]
            or len(packet["phases"]) != 66 or count not in (2, 66)
            or [p["phase"] for p in phases[:2]]
            != ["prepack_m0_activation", "producer_m0_k00"]):
        raise ValueError("Unexpected resident connected MLP packet")
    if count == 66 and phases[-1]["phase"] != "down_m0_n00_k2048":
        raise ValueError("Full connected MLP lacks down phase")
    text = [
        "#include <stdint.h>",
        "#define VMEM ((uintptr_t)0x20000000u)",
        "#define IMEM ((uintptr_t)0x00020000u)",
        "#define CTRL ((uintptr_t)0x00040000u)",
        "static inline uint32_t rd(uintptr_t a) { return *(volatile uint32_t *)a; }",
        "static inline void wr(uintptr_t a, uint32_t v) { *(volatile uint32_t *)a = v; }",
        "static uint32_t expected_vmem[262144];",
    ]
    phase_rows = []
    declared_bytes = 1048576 + 65536
    for index, phase in enumerate(phases):
        program = checked(root, phase["program"])
        if len(program) % 4 or len(program) > 65536:
            raise ValueError(f"Program exceeds IMEM: {index}")
        markers = sum(
            (word & 0x7F) == 0x73 and (word >> 20) == 0xC00 and ((word >> 12) & 7) == 2
            for (word,) in struct.iter_unpack("<I", program)
        )
        if markers != 2:
            raise ValueError(f"Program {index} lacks two C00 markers")
        text.append(c_words(f"program_{index}", program))
        declared_bytes += len(program)
        for kind in ("writes", "expected_outputs"):
            spans = []
            for j, span in enumerate(phase[kind]):
                raw = checked(root, span)
                address = span["vmem_byte"]
                if address % 4 or len(raw) % 4 or address < 0 or address + len(raw) > 1048576:
                    raise ValueError(f"VMEM span out of bounds: {index}/{kind}/{j}")
                name = f"{kind}_{index}_{j}"
                text.append(c_words(name, raw))
                spans.append(f"  {{0x{address:05x}u, {name}, {len(raw) // 4}u}},")
                if kind == "writes":
                    declared_bytes += len(raw)
            text.append(
                f"static const Span {kind}_{index}[{max(len(spans), 1)}] = {{\n"
                + ("\n".join(spans) if spans else "  {0u, 0, 0u},") + "\n};"
            )
        phase_rows.append(
            f"  {{program_{index}, {len(program)//4}u, writes_{index}, {len(phase['writes'])}u, "
            f"expected_outputs_{index}, {len(phase['expected_outputs'])}u, "
            f"{phase['target_cycles_dbg1_model']}u, {phase['instret_model']}u}},"
        )
    text.insert(7, "typedef struct {uint32_t offset; const uint32_t *data; uint32_t words;} Span;")
    text.append("typedef struct {const uint32_t *program; uint32_t program_words; "
                "const Span *writes; uint32_t write_count; const Span *outputs; "
                "uint32_t output_count, dbg1, instret;} Phase;")
    text.append(f"static const Phase phases[{count}] = {{\n" + "\n".join(phase_rows) + "\n};")
    text.append(f"static const uint32_t phase_count = {count}u;")
    text.append(r"""
static uint64_t host_cycle(void) { uint64_t n; __asm__ volatile("rdcycle %0" : "=r"(n)); return n; }
static void uart_tx(char c) {
  const uintptr_t uart = 0x10020000u;
  for (unsigned i = 0; i < 100000; ++i) if (!(rd(uart) & 0x80000000u)) break;
  wr(uart, (uint32_t)(unsigned char)c);
}
static void uart_begin(char c) {
  const uintptr_t uart = 0x10020000u;
  wr(uart + 0x18u, 4340u); wr(uart + 0x08u, 1u); uart_tx(c);
}
static void hex32(uint32_t v) {
  const char d[] = "0123456789abcdef";
  for (int shift = 28; shift >= 0; shift -= 4) uart_tx(d[(v >> shift) & 15]);
}
static void hex64(uint64_t v) { hex32((uint32_t)(v >> 32)); hex32((uint32_t)v); }
static int fail(uint32_t code, uint32_t phase, uint32_t detail) {
  uart_begin('F'); hex32(code); hex32(phase); hex32(detail); uart_tx('\n'); return 1;
}
static uint64_t stage(Span span) {
  uint64_t start = host_cycle();
  for (uint32_t i = 0; i < span.words; ++i) {
    expected_vmem[span.offset / 4u + i] = span.data[i];
    wr(VMEM + span.offset + 4u * i, span.data[i]);
  }
  return host_cycle() - start;
}
static int verify(uint32_t offset, uint32_t words, uint32_t phase) {
  for (uint32_t i = 0; i < words; ++i)
    if (rd(VMEM + offset + 4u * i) != expected_vmem[offset / 4u + i])
      return fail(1u, phase, offset + 4u * i);
  return 0;
}
int main(void) {
  uint64_t staging_mcycle = 0;
  uint32_t staged_bytes = 0, dbg1_sum = 0, instret_sum = 0;
  wr(CTRL + 0x18u, 0u);
  uint32_t status = rd(CTRL + 0x08u);
  if (status != 1u && status != 5u) return fail(2u, 0u, status);
  uint64_t start = host_cycle();
  for (uint32_t i = 0; i < 262144u; ++i) {
    expected_vmem[i] = 0xcdcdcdcdu;
    wr(VMEM + 4u * i, 0xcdcdcdcdu);
  }
  staging_mcycle += host_cycle() - start; staged_bytes += 1048576u;
  start = host_cycle();
  for (uint32_t i = 0; i < 16384u; ++i) wr(IMEM + 4u * i, 0u);
  staging_mcycle += host_cycle() - start; staged_bytes += 65536u;
  for (uint32_t index = 0; index < phase_count; ++index) {
    const Phase *p = &phases[index];
    for (uint32_t j = 0; j < p->write_count; ++j) {
      staging_mcycle += stage(p->writes[j]);
      staged_bytes += 4u * p->writes[j].words;
      if (verify(p->writes[j].offset, p->writes[j].words, index)) return 1;
    }
    wr(CTRL + 0x18u, 0u);
    status = rd(CTRL + 0x08u);
    if (status != 1u && status != 5u) return fail(3u, index, status);
    wr(CTRL + 0x10u, 0u); wr(CTRL + 0x14u, 0u); wr(CTRL + 0x04u, 0u);
    start = host_cycle();
    for (uint32_t j = 0; j < p->program_words; ++j) wr(IMEM + 4u * j, p->program[j]);
    __asm__ volatile("fence iorw,iorw" ::: "memory");
    staging_mcycle += host_cycle() - start; staged_bytes += 4u * p->program_words;
    wr(CTRL + 0x18u, 1u);
    uint32_t polls;
    for (polls = 0; polls < 300000u; ++polls) {
      status = rd(CTRL + 0x08u);
      if (status == 5u) break;
      if (status != 0u && status != 1u) return fail(4u, index, status);
    }
    if (polls == 300000u) return fail(5u, index, status);
    if (rd(CTRL + 0x18u) != 0u) return fail(6u, index, rd(CTRL + 0x18u));
    uint32_t dbg1 = rd(CTRL + 0x14u), instret = rd(CTRL + 0x04u);
    if (dbg1 != p->dbg1) return fail(7u, index, dbg1);
    if (instret != p->instret) return fail(8u, index, instret);
    dbg1_sum += dbg1; instret_sum += instret;
    for (uint32_t j = 0; j < p->output_count; ++j) {
      const Span *o = &p->outputs[j];
      for (uint32_t k = 0; k < o->words; ++k)
        expected_vmem[o->offset / 4u + k] = o->data[k];
      if (verify(o->offset, o->words, index)) return 1;
    }
    if (verify(0u, 262144u, index)) return 1;
    uart_begin('P'); hex32(index); hex32(dbg1); hex32(instret); uart_tx('\n');
  }
  uart_begin('S'); hex64(staging_mcycle); hex32(staged_bytes); uart_tx('\n');
  uart_begin('Z'); hex32(phase_count); hex32(dbg1_sum); hex32(instret_sum); uart_tx('\n');
  return 0;
}
""")
    receipt = {
        "schema": "atlas.firesim.connected_mlp_host_source.v1",
        "phases": count,
        "expected_dbg1_sum": sum(p["target_cycles_dbg1_model"] for p in phases),
        "expected_instret_sum": sum(p["instret_model"] for p in phases),
        "host_staging_bytes_declared": declared_bytes,
        "output_check_scope": "all 1 MiB VMEM bytes after each phase",
        "atlas_dma_bytes": 0,
    }
    return "\n\n".join(text) + "\n", receipt


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--packet", required=True, type=Path)
    p.add_argument("--phases", required=True, type=int, choices=(2, 66))
    p.add_argument("--out", required=True, type=Path)
    args = p.parse_args()
    if args.out.exists():
        p.error("host source output must be fresh")
    packet = json.loads(args.packet.read_text())
    source, receipt = generate(packet, args.packet.parent, args.phases)
    args.out.write_text(source)
    receipt["packet_sha256"] = sha(args.packet.read_bytes())
    receipt["source_sha256"] = sha(source.encode())
    args.out.with_suffix(".receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"source": str(args.out), **receipt}))


if __name__ == "__main__":
    main()
