#!/usr/bin/env python3
"""Generate a small RISC-V host self-test from the compiler's K32 board fixture.

The host runs on the unmodified Shuttle core. Its code and constants live in
the tethered DDR3 model; it programs Atlas through the same MMIO addresses as
the board runner. This script only generates C. Compile with the pinned RISC-V
toolchain and htif_nano.specs so FireSim FESVR can load and collect the result.
"""

from __future__ import annotations

import argparse
import hashlib
import re
from pathlib import Path


COUNTS = {
    "activation_words": 512,
    "weight_words": 256,
    "expected_words": 512,
    "image_words": 47,
}


def parse_words(text: str, label: str) -> list[int]:
    matches = re.findall(rf"^set {label} \{{([^}}]*)\}}$", text, re.MULTILINE)
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one {label} list")
    words = [int(token, 16) for token in matches[0].split()]
    if len(words) != COUNTS[label]:
        raise ValueError(f"{label}: expected {COUNTS[label]} words, got {len(words)}")
    return words


def array(name: str, words: list[int]) -> str:
    values = [f"0x{word:08x}u" for word in words]
    rows = ["  " + ", ".join(values[i : i + 8]) for i in range(0, len(values), 8)]
    return f"static const uint32_t {name}[{len(words)}] = {{\n" + ",\n".join(rows) + "\n};\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runner-tcl", type=Path, required=True)
    parser.add_argument("--program-bin", type=Path, required=True)
    parser.add_argument("--output-c", type=Path, required=True)
    args = parser.parse_args()
    script = args.runner_tcl.read_text()
    words = {name: parse_words(script, name) for name in COUNTS}
    program = args.program_bin.read_bytes()
    if len(program) != 188:
        raise ValueError("Expected the 188-byte profiled K32 compiler image")
    if program != b"".join(w.to_bytes(4, "little") for w in words["image_words"]):
        raise ValueError("The runner image differs from program.bin")
    if hashlib.sha256(program).hexdigest() != "ed63e3e00061fb15e27f9ccbf2c3fcdf61b9979dbd24db7f1b07538d466bfaf6":
        raise ValueError("Unrecognized K32 program binary")

    prelude = """#include <stdint.h>
#include <stdio.h>

static inline uint32_t rd(uintptr_t addr) { return *(volatile uint32_t *)addr; }
static inline void wr(uintptr_t addr, uint32_t value) { *(volatile uint32_t *)addr = value; }
static void uart_marker(char marker) {
  const uintptr_t uart = 0x10020000u;
  wr(uart + 0x18u, 4340u); // 500 MHz peripheral clock / 115200 baud.
  wr(uart + 0x08u, 1u);    // TX enable.
  for (unsigned i = 0; i < 100000; ++i) {
    if (!(rd(uart) & 0x80000000u)) break;
  }
  wr(uart, (uint32_t)(unsigned char)marker);
}
static int fail(const char *where, unsigned actual, unsigned expected) {
  uart_marker('F');
  printf("FAIL %s got=%08x expected=%08x\\n", where, actual, expected);
  return 1;
}
"""
    body = """int main(void) {
  const uintptr_t scratch = 0x90000000u;
  wr(scratch, 0x51a7c0deu);
  // Force the scratch line out of a write-back D-cache before reading it.
  // A fence alone orders CPU operations but need not issue an AXI write.
  for (unsigned i = 1; i <= 32; ++i) {
    wr(scratch + (uintptr_t)i * 0x4000u, 0x51a7c0deu ^ i);
  }
  asm volatile("fence rw,rw" ::: "memory");
  if (rd(scratch) != 0x51a7c0deu) return fail("ddr3", rd(scratch), 0x51a7c0deu);

  wr(0x00040018u, 0);
  uint32_t status = rd(0x00040008u);
  if (status != 1 && status != 5) return fail("initial_status", status, 1);
  wr(0x00040010u, 0);
  wr(0x00040014u, 0);
  wr(0x00040004u, 0);
  for (unsigned i = 0; i < 512; ++i) wr(0x20084000u + 4*i, activation_words[i]);
  for (unsigned i = 0; i < 256; ++i) wr(0x20084800u + 4*i, weight_words[i]);
  for (unsigned i = 0; i < 512; ++i) wr(0x20084c00u + 4*i, 0xa5a5a5a5u);
  for (unsigned i = 0; i < 47; ++i) wr(0x00020000u + 4*i, image_words[i]);
  wr(0x00040018u, 1);
  unsigned polls;
  for (polls = 0; polls < 10000; ++polls) {
    status = rd(0x00040008u);
    if (status == 5) break;
    if (status != 0 && status != 1) return fail("run_status", status, 5);
  }
  if (polls == 10000) return fail("timeout_status", status, 5);
  if (rd(0x00040018u) != 0) return fail("exec_after_ecall", rd(0x00040018u), 0);
  uint32_t cycles = rd(0x00040014u);
  uint32_t instret = rd(0x00040004u);
  if (rd(0x00040010u) != 1) return fail("dbg0", rd(0x00040010u), 1);
  for (unsigned i = 0; i < 512; ++i) {
    uint32_t actual = rd(0x20084c00u + 4*i);
    if (actual != expected_words[i]) return fail("atlas_output", actual, expected_words[i]);
  }
  // One UART0 byte is a bounded side channel if HTIF stdout is slow.  K/J
  // both mean every output word passed; K is DBG1=475, J is DBG1=474.
  uart_marker(instret == 46 && cycles == 475 ? 'K' :
              instret == 46 && cycles == 474 ? 'J' : 'X');
  printf("DDR3_RW_OK\\n");
  printf("ATLAS_K32_OK DBG1=%u INSTRET=%u POLLS=%u\\n", cycles, instret, polls);
  return 0;
}
"""
    output = prelude + "\n" + "\n".join(array(k, words[k]) for k in COUNTS) + "\n" + body
    args.output_c.write_text(output)


if __name__ == "__main__":
    main()
