#!/usr/bin/env python3
"""Generate a FireSim host ELF source from a Merlin sparse Atlas loader fixture.

The generated host loads only declared VMEM regions and the compiler-produced
IMEM image, runs Atlas, and checks every declared output word. The input
manifest and blobs remain the source of truth; this script does not construct
or optimize any Atlas instructions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


VMEM_BYTES = 1 << 20
IMEM_BYTES = 1 << 16


def load_blob(directory: Path, name: str, digest: str, words: int | None = None) -> bytes:
    if Path(name).name != name:
        raise ValueError(f"Expected a local blob filename: {name}")
    data = (directory / name).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"SHA-256 mismatch: {name}")
    if len(data) % 4 or (words is not None and len(data) != words * 4):
        raise ValueError(f"Unexpected aligned size: {name}")
    return data


def c_array(name: str, data: bytes) -> str:
    words = [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)]
    rows = ["  " + ", ".join(f"0x{word:08x}u" for word in words[i : i + 8])
            for i in range(0, len(words), 8)]
    return f"static const uint32_t {name}[{len(words)}] = {{\n" + ",\n".join(rows) + "\n};\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output-c", type=Path, required=True)
    parser.add_argument("--reference-dbg1", type=int, required=True,
                        help="Independent npu-model DBG1 delta for UART result marker")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    if manifest.get("schema") != "merlin.atlas_sparse_resident_loader.v1":
        raise ValueError("Unsupported Merlin sparse loader schema")
    directory = args.manifest.parent
    program = load_blob(directory, manifest["program_file"], manifest["program_sha256"],
                        manifest["program_imem_words"])
    if len(program) > IMEM_BYTES:
        raise ValueError("Atlas IMEM exceeds 64 KiB")
    inputs = []
    intervals = []
    for i, region in enumerate(manifest["input_regions"]):
        data = load_blob(directory, region["file"], region["sha256"], region["word_count"])
        addr = region["vmem_byte_address"]
        if addr % 4 or addr < 0 or addr + len(data) > VMEM_BYTES:
            raise ValueError(f"Input region {i} exceeds VMEM")
        intervals.append((addr, addr + len(data)))
        inputs.append((f"input_{i}", addr, data))
    expected = manifest["expected_output_region"]
    output = load_blob(directory, expected["file"], expected["sha256"], expected["word_count"])
    out_addr = expected["vmem_byte_address"]
    if out_addr % 4 or out_addr < 0 or out_addr + len(output) > VMEM_BYTES:
        raise ValueError("Output region exceeds VMEM")
    intervals.append((out_addr, out_addr + len(output)))
    ordered = sorted(intervals)
    if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:])):
        raise ValueError("Sparse VMEM regions overlap")

    arrays = [c_array("program_words", program)]
    arrays += [c_array(name, data) for name, _, data in inputs]
    arrays.append(c_array("expected_words", output))
    loads = "\n".join(
        f"  for (unsigned i = 0; i < {len(data) // 4}; ++i) wr(VMEM_BASE + 0x{addr:x}u + 4*i, {name}[i]);"
        for name, addr, data in inputs
    )
    source = """#include <stdint.h>
#include <stdio.h>

#define VMEM_BASE ((uintptr_t)0x20000000u)
#define IMEM_BASE ((uintptr_t)0x00020000u)
static inline uint32_t rd(uintptr_t addr) { return *(volatile uint32_t *)addr; }
static inline void wr(uintptr_t addr, uint32_t value) { *(volatile uint32_t *)addr = value; }
static void uart_tx(char byte) {
  const uintptr_t uart = 0x10020000u;
  for (unsigned i = 0; i < 100000; ++i) {
    if (!(rd(uart) & 0x80000000u)) break;
  }
  wr(uart, (uint32_t)(unsigned char)byte);
}
static void uart_marker(char marker) {
  const uintptr_t uart = 0x10020000u;
  wr(uart + 0x18u, 4340u); // 500 MHz peripheral clock / 115200 baud.
  wr(uart + 0x08u, 1u);
  uart_tx(marker);
}
static void uart_result(char marker, uint32_t cycles, uint32_t instret) {
  uart_marker(marker);
  const char hex[] = "0123456789abcdef";
  for (int shift = 28; shift >= 0; shift -= 4) uart_tx(hex[(cycles >> shift) & 15]);
  for (int shift = 28; shift >= 0; shift -= 4) uart_tx(hex[(instret >> shift) & 15]);
  uart_tx('\\n');
}
static int fail(const char *where, unsigned index, unsigned actual, unsigned expected) {
  uart_marker('F');
  printf("FAIL %s[%u] got=%08x expected=%08x\\n", where, index, actual, expected);
  return 1;
}
""" + "\n".join(arrays) + f"""
int main(void) {{
  wr(0x00040018u, 0);
  uint32_t status = rd(0x00040008u);
  if (status != 1 && status != 5) return fail("initial_status", 0, status, 1);
  wr(0x00040010u, 0);
  wr(0x00040014u, 0);
  wr(0x00040004u, 0);
  for (unsigned i = 0; i < {len(output) // 4}; ++i) wr(VMEM_BASE + 0x{out_addr:x}u + 4*i, 0xcdcdcdcdu);
{loads}
  for (unsigned i = 0; i < {len(program) // 4}; ++i) wr(IMEM_BASE + 4*i, program_words[i]);
  asm volatile("fence iorw,iorw" ::: "memory");
  wr(0x00040018u, 1);
  unsigned polls;
  for (polls = 0; polls < 300000; ++polls) {{
    status = rd(0x00040008u);
    if (status == 5) break;
    if (status != 0 && status != 1) return fail("run_status", polls, status, 5);
  }}
  if (polls == 300000) return fail("timeout_status", polls, status, 5);
  uint32_t cycles = rd(0x00040014u);
  uint32_t instret = rd(0x00040004u);
  for (unsigned i = 0; i < {len(output) // 4}; ++i) {{
    uint32_t actual = rd(VMEM_BASE + 0x{out_addr:x}u + 4*i);
    if (actual != expected_words[i]) return fail("atlas_output", i, actual, expected_words[i]);
  }}
  // K: output valid and DBG1 matches model; J: output valid, DBG1 is +1.
  // X: output valid, another DBG1 value. F is emitted by fail().
  uart_result(cycles == {args.reference_dbg1}u ? 'K' :
              cycles == {args.reference_dbg1 + 1}u ? 'J' : 'X', cycles, instret);
  printf("ATLAS_SPARSE_OK DBG1=%u INSTRET=%u POLLS=%u\\n", cycles, instret, polls);
  return 0;
}}
"""
    args.output_c.write_text(source)


if __name__ == "__main__":
    main()
