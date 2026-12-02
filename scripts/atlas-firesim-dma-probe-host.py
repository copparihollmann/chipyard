#!/usr/bin/env python3
"""Build a host C source for the compiler-generated Atlas DMA topology probe.

The DRAM input and output sentinel are separate ELF PT_LOAD segments. FESVR
preloads them before the Rocket host boots, avoiding cached CPU stores that
could otherwise hide data from the noncoherent Atlas DMA client.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def words(path: Path) -> list[int]:
    data = path.read_bytes()
    if len(data) % 4:
        raise ValueError(f"Unaligned input blob: {path}")
    return [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]


def array(name: str, values: list[int], *, attributes: str = "") -> str:
    rows = ["  " + ", ".join(f"0x{value:08x}u" for value in values[i:i + 8])
            for i in range(0, len(values), 8)]
    return (f"{attributes}uint32_t {name}[{len(values)}] = {{\n"
            + ",\n".join(rows) + "\n};\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output-c", required=True, type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    if (manifest.get("schema") != "atlas.dma_fased_topology_probe.v1"
            or manifest.get("dma_instruction_count") != 2
            or manifest.get("dma_load_bytes") != 2048
            or manifest.get("dma_store_bytes") != 2048
            or manifest.get("program_bytes") != 176
            or not manifest.get("model_verified")):
        raise ValueError("Unexpected compiled Atlas DMA topology probe")
    program, input_blob, expected_blob = (Path(manifest[key]) for key in
                                          ("program", "dram_input", "dram_expected"))
    for path, digest_key in ((program, "program_sha256"),
                             (input_blob, "dram_input_sha256"),
                             (expected_blob, "dram_expected_sha256")):
        if sha(path) != manifest[digest_key]:
            raise ValueError(f"Compiler blob SHA mismatch: {path}")
    source_address = int(manifest["dram_input_cpu_address"], 16)
    output_address = int(manifest["dram_output_cpu_address"], 16)
    if (source_address != 0x81000800 or output_address != 0x81001000
            or source_address % 32 or output_address % 32):
        raise ValueError("DRAM probe addresses changed or are unaligned")
    program_words, input_words, expected_words = map(words, (program, input_blob, expected_blob))
    if len(input_words) != len(expected_words) or len(input_words) != 512:
        raise ValueError("Unexpected 2 KiB probe buffers")
    sentinel = manifest["initial_output_fill_byte"]
    if sentinel != 0xA5:
        raise ValueError("Unexpected output sentinel")
    output_words = [0xA5A5A5A5] * 512
    preloaded = (
        array("dma_input", input_words,
              attributes='__attribute__((used, section(".dma_input"), aligned(32))) volatile const ')
        + array("dma_output", output_words,
                attributes='__attribute__((used, section(".dma_output"), aligned(32))) volatile ')
        + array("expected_input", input_words, attributes="static const ")
        + array("expected_output", expected_words, attributes="static const ")
        + array("program_image", program_words, attributes="static const ")
    )
    source = """#include <stdint.h>
#include <stdio.h>

#define IMEM_BASE ((uintptr_t)0x00020000u)
#define SRC_ADDR ((uintptr_t)0x81000800u)
#define OUT_ADDR ((uintptr_t)0x81001000u)
static inline uint32_t rd(uintptr_t addr) { return *(volatile uint32_t *)addr; }
static inline void wr(uintptr_t addr, uint32_t value) { *(volatile uint32_t *)addr = value; }
static void uart_tx(char byte) {
  const uintptr_t uart = 0x10020000u;
  for (unsigned i = 0; i < 100000; ++i) if (!(rd(uart) & 0x80000000u)) break;
  wr(uart, (uint32_t)(unsigned char)byte);
}
static void uart_begin(char marker) {
  const uintptr_t uart = 0x10020000u;
  wr(uart + 0x18u, 4340u);
  wr(uart + 0x08u, 1u);
  uart_tx(marker);
}
static void uart_hex32(uint32_t value) {
  const char hex[] = "0123456789abcdef";
  for (int shift = 28; shift >= 0; shift -= 4) uart_tx(hex[(value >> shift) & 15]);
}
static int fail(const char *where, unsigned index) {
  uart_begin('F');
  printf("ATLAS_DMA_PROBE_FAIL %s[%u]\\n", where, index);
  return 1;
}
""" + preloaded + f"""
int main(void) {{
  if ((uintptr_t)dma_input != SRC_ADDR || (uintptr_t)dma_output != OUT_ADDR)
    return fail("linker_address", 0);
  wr(0x00040018u, 0);
  uint32_t status = rd(0x00040008u);
  if (status != 1 && status != 5) return fail("initial_status", status);
  wr(0x00040010u, 0);
  wr(0x00040014u, 0);
  wr(0x00040004u, 0);
  for (unsigned i = 0; i < {len(program_words)}; ++i)
    wr(IMEM_BASE + 4*i, program_image[i]);
  asm volatile("fence iorw,iorw" ::: "memory");
  wr(0x00040018u, 1);
  unsigned polls;
  for (polls = 0; polls < 300000; ++polls) {{
    status = rd(0x00040008u);
    if (status == 5) break;
    if (status != 0 && status != 1) return fail("run_status", status);
  }}
  if (polls == 300000) return fail("timeout_status", status);
  uint32_t dbg1 = rd(0x00040014u);
  uint32_t instret = rd(0x00040004u);
  asm volatile("fence iorw,iorw" ::: "memory");
  for (unsigned i = 0; i < 512; ++i)
    if (dma_output[i] != expected_output[i]) return fail("dram_output", i);
  for (unsigned i = 0; i < 512; ++i)
    if (dma_input[i] != expected_input[i]) return fail("dram_input", i);
  uart_begin(instret == 43u ? 'K' : 'X');
  uart_hex32(dbg1); uart_hex32(instret); uart_tx('\\n');
  printf("ATLAS_DMA_PROBE_OK DBG1=%u INSTRET=%u\\n", dbg1, instret);
  return 0;
}}
"""
    args.output_c.write_text(source)


if __name__ == "__main__":
    main()
