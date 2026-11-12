#!/usr/bin/env python3
"""Generate a two-case Rocket host for compiler MXU1 and VPU isolates."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path


PACKET_SHA = "9c6daab0da99309e2e0428f8682e1ee41d70355a8f3a003804f13ddf150c3bd6"


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def words(name: str, raw: bytes) -> str:
    values = struct.unpack(f"<{len(raw)//4}I", raw)
    rows = [f"static const uint32_t {name}[{len(values)}] = {{"]
    for i in range(0, len(values), 8):
        rows.append("  " + ", ".join(f"0x{v:08x}u" for v in values[i:i+8]) + ",")
    rows.append("};")
    return "\n".join(rows)


def read(root: Path, row: dict) -> bytes:
    rel = Path(row["file"])
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("Unsafe packet path")
    raw = (root / rel).read_bytes()
    if len(raw) != row["bytes"] or sha(raw) != row["sha256"] or len(raw) % 4:
        raise ValueError(f"Packet blob differs: {rel}")
    return raw


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--packet", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    if args.out.exists():
        p.error("host source output must be fresh")
    if sha(args.packet.read_bytes()) != PACKET_SHA:
        raise ValueError("Isolates packet manifest changed")
    packet = json.loads(args.packet.read_text())
    if (packet["schema"] != "atlas.firesim.u250_compiler_unit_isolates_packet.v1"
            or packet["vmem_fill_byte_each_case"] != 90
            or packet["vmem_bytes"] != 1048576 or packet["atlas_dma_bytes"]
            or [row["mode"] for row in packet["cases"]] != ["mxu1", "vpu_silu"]):
        raise ValueError("Isolates packet contract changed")
    code = [
        "#include <stdint.h>",
        "#define VMEM ((uintptr_t)0x20000000u)",
        "#define IMEM ((uintptr_t)0x00020000u)",
        "#define CTRL ((uintptr_t)0x00040000u)",
        "static inline uint32_t rd(uintptr_t a) { return *(volatile uint32_t *)a; }",
        "static inline void wr(uintptr_t a, uint32_t v) { *(volatile uint32_t *)a = v; }",
        "static uint32_t expected_vmem[262144];",
    ]
    rows = []
    staged = 0
    for i, case in enumerate(packet["cases"]):
        program = read(args.packet.parent, case["program"])
        input_raw = read(args.packet.parent, case["input_window"])
        output_raw = read(args.packet.parent, case["expected_window"])
        for label, raw in (("program", program), ("input", input_raw), ("output", output_raw)):
            code.append(words(f"{label}_{i}", raw))
        rows.append(
            f"  {{program_{i}, {len(program)//4}u, input_{i}, output_{i}, "
            f"0x{case['vmem_byte']:05x}u, {len(input_raw)//4}u, "
            f"{case['model_dbg1_cycles']}u, {case['model_instret']}u}},"
        )
        staged += 1048576 + 65536 + len(input_raw) + len(program)
    code.append("typedef struct {const uint32_t *program; uint32_t program_words; "
                "const uint32_t *input, *output; uint32_t offset, window_words, dbg1, instret;} Case;")
    code.append("static const Case cases[2] = {\n" + "\n".join(rows) + "\n};")
    code.append(r"""
static uint64_t host_cycle(void) { uint64_t n; __asm__ volatile("rdcycle %0" : "=r"(n)); return n; }
static void uart_tx(char c) {
  const uintptr_t uart=0x10020000u;
  for (unsigned i=0;i<100000;++i) if (!(rd(uart)&0x80000000u)) break;
  wr(uart,(uint32_t)(unsigned char)c);
}
static void uart_begin(char c) {
  const uintptr_t uart=0x10020000u;
  wr(uart+0x18u,4340u); wr(uart+0x08u,1u); uart_tx(c);
}
static void hex32(uint32_t v) {
  const char d[]="0123456789abcdef";
  for (int shift=28;shift>=0;shift-=4) uart_tx(d[(v>>shift)&15]);
}
static void hex64(uint64_t v) { hex32((uint32_t)(v>>32)); hex32((uint32_t)v); }
static int fail(uint32_t code,uint32_t index,uint32_t detail) {
  uart_begin('F');hex32(code);hex32(index);hex32(detail);uart_tx('\n');return 1;
}
int main(void) {
  uint64_t staging_mcycle=0;
  uint32_t staged_bytes=0,dbg1_sum=0,instret_sum=0;
  for (uint32_t index=0;index<2u;++index) {
    const Case *c=&cases[index];
    wr(CTRL+0x18u,0u);
    uint32_t status=rd(CTRL+0x08u);
    if (status!=1u && status!=5u) return fail(2u,index,status);
    uint64_t start=host_cycle();
    for (uint32_t j=0;j<262144u;++j) {
      expected_vmem[j]=0x5a5a5a5au; wr(VMEM+4u*j,0x5a5a5a5au);
    }
    staging_mcycle+=host_cycle()-start;staged_bytes+=1048576u;
    start=host_cycle();
    for (uint32_t j=0;j<16384u;++j) wr(IMEM+4u*j,0u);
    staging_mcycle+=host_cycle()-start;staged_bytes+=65536u;
    start=host_cycle();
    for (uint32_t j=0;j<c->window_words;++j) {
      expected_vmem[c->offset/4u+j]=c->input[j];
      wr(VMEM+c->offset+4u*j,c->input[j]);
    }
    staging_mcycle+=host_cycle()-start;staged_bytes+=4u*c->window_words;
    for (uint32_t j=0;j<c->window_words;++j)
      if (rd(VMEM+c->offset+4u*j)!=c->input[j]) return fail(3u,index,c->offset+4u*j);
    wr(CTRL+0x10u,0u);wr(CTRL+0x14u,0u);wr(CTRL+0x04u,0u);
    start=host_cycle();
    for (uint32_t j=0;j<c->program_words;++j) wr(IMEM+4u*j,c->program[j]);
    __asm__ volatile("fence iorw,iorw" ::: "memory");
    staging_mcycle+=host_cycle()-start;staged_bytes+=4u*c->program_words;
    wr(CTRL+0x18u,1u);
    uint32_t polls;
    for (polls=0;polls<300000u;++polls) {
      status=rd(CTRL+0x08u);
      if (status==5u) break;
      if (status!=0u && status!=1u) return fail(4u,index,status);
    }
    if (polls==300000u) return fail(5u,index,status);
    if (rd(CTRL+0x18u)!=0u) return fail(6u,index,rd(CTRL+0x18u));
    uint32_t dbg1=rd(CTRL+0x14u),instret=rd(CTRL+0x04u);
    if (dbg1!=c->dbg1) return fail(7u,index,dbg1);
    if (instret!=c->instret) return fail(8u,index,instret);
    dbg1_sum+=dbg1;instret_sum+=instret;
    for (uint32_t j=0;j<c->window_words;++j)
      expected_vmem[c->offset/4u+j]=c->output[j];
    for (uint32_t j=0;j<262144u;++j)
      if (rd(VMEM+4u*j)!=expected_vmem[j]) return fail(1u,index,4u*j);
    uart_begin('U');hex32(index);hex32(dbg1);hex32(instret);uart_tx('\n');
  }
  uart_begin('S');hex64(staging_mcycle);hex32(staged_bytes);uart_tx('\n');
  uart_begin('Z');hex32(2u);hex32(dbg1_sum);hex32(instret_sum);uart_tx('\n');
  return 0;
}
""")
    source = "\n\n".join(code) + "\n"
    args.out.write_text(source)
    receipt = {"schema": "atlas.firesim.u250_unit_isolates_host_source.v1",
               "packet_sha256": PACKET_SHA, "source_sha256": sha(source.encode()),
               "cases": [x["mode"] for x in packet["cases"]],
               "expected_dbg1_sum": sum(x["model_dbg1_cycles"] for x in packet["cases"]),
               "expected_instret_sum": sum(x["model_instret"] for x in packet["cases"]),
               "host_staging_bytes_declared": staged, "atlas_dma_bytes": 0}
    args.out.with_suffix(".receipt.json").write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps(receipt))


if __name__ == "__main__":
    main()
