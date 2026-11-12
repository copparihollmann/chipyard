#!/usr/bin/env python3
"""Build a Rocket host for a compiler-generated Atlas K64 DRAM diagnostic.

The input panels and output sentinel occupy separate ELF PT_LOAD segments.
FESVR preloads them into DDR3 before Rocket starts, so Atlas DMA sees the
declared source state without depending on CPU cache coherence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def array(name: str, data: bytes, attrs: str) -> str:
    if len(data) % 4:
        raise ValueError(f"{name} is not word aligned")
    values = [int.from_bytes(data[i:i + 4], "little") for i in range(0, len(data), 4)]
    rows = ["  " + ", ".join(f"0x{value:08x}u" for value in values[i:i + 8])
            for i in range(0, len(values), 8)]
    return f"{attrs}uint32_t {name}[{len(values)}] = {{\n" + ",\n".join(rows) + "\n};\n"


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--output-c", type=Path, required=True)
    args = p.parse_args()
    manifest = json.loads(args.manifest.read_text())
    if (manifest.get("schema") != "merlin.atlas_sparse_dram_loader.v1"
            or manifest.get("diagnostic_kind") != "pretrained_down_only_k64_older_quantization"
            or manifest["program"]["bytes"] != 424
            or manifest["model_reference"]["dma_load_bytes"] != 6144
            or manifest["model_reference"]["dma_store_bytes"] != 2048):
        raise ValueError("Unexpected compiled K64 DRAM diagnostic")
    folder = args.manifest.parent
    program_entry = manifest["program"]
    program_path = folder / program_entry["path"]
    if sha(program_path) != program_entry["sha256"]:
        raise ValueError("Compiled program hash mismatch")
    regions = manifest["dram_write_regions"]
    expected_layout = (
        ("activation_panel_0", 0x90000000, 2048),
        ("weight_panel_0", 0x90000800, 1024),
        ("activation_panel_1", 0x90001000, 2048),
        ("weight_panel_1", 0x90001800, 1024),
        ("output_prefill", 0x90040000, 2048),
    )
    if [(r["name"], r["physical_address"], r["bytes"]) for r in regions] != list(expected_layout):
        raise ValueError("K64 panel layout changed")
    blobs = {}
    for region in regions:
        path = folder / region["path"]
        data = path.read_bytes()
        if len(data) != region["bytes"] or sha(path) != region["sha256"]:
            raise ValueError(f"DRAM panel changed: {region['name']}")
        blobs[region["name"]] = data
    expected = manifest["expected_output"]
    expected_path = folder / expected["path"]
    if (expected["physical_address"] != 0x90040000 or expected["bytes"] != 2048
            or sha(expected_path) != expected["sha256"]):
        raise ValueError("Independent output oracle changed")
    if blobs["output_prefill"] != bytes([0xA5]) * 2048:
        raise ValueError("Output sentinel changed")

    sections = []
    for name, _, _ in expected_layout:
        qualifier = "volatile " if name == "output_prefill" else "volatile const "
        sections.append(array(name, blobs[name],
                              f'__attribute__((used, section(".dram_{name}"), aligned(32))) {qualifier}'))
    reference = "".join(array(f"expected_{name}", blobs[name], "static const ")
                        for name, _, _ in expected_layout[:4])
    reference += array("expected_output", expected_path.read_bytes(), "static const ")
    program = array("program_image", program_path.read_bytes(), "static const ")
    source = """#include <stdint.h>
#include <stdio.h>

#define IMEM_BASE ((uintptr_t)0x00020000u)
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
  printf("ATLAS_K64_DRAM_FAIL %s[%u]\\n", where, index);
  return 1;
}
""" + "\n".join(sections) + reference + program + """
int main(void) {
  if ((uintptr_t)activation_panel_0 != 0x90000000u ||
      (uintptr_t)weight_panel_0 != 0x90000800u ||
      (uintptr_t)activation_panel_1 != 0x90001000u ||
      (uintptr_t)weight_panel_1 != 0x90001800u ||
      (uintptr_t)output_prefill != 0x90040000u)
    return fail("linker_address", 0);
  wr(0x00040018u, 0);
  uint32_t status = rd(0x00040008u);
  if (status != 1 && status != 5) return fail("initial_status", status);
  wr(0x00040010u, 0); wr(0x00040014u, 0); wr(0x00040004u, 0);
  for (unsigned i = 0; i < sizeof(program_image)/sizeof(program_image[0]); ++i)
    wr(IMEM_BASE + 4*i, program_image[i]);
  asm volatile("fence iorw,iorw" ::: "memory");
  wr(0x00040018u, 1);
  unsigned polls;
  for (polls = 0; polls < 300000; ++polls) {
    status = rd(0x00040008u);
    if (status == 5) break;
    if (status != 0 && status != 1) return fail("run_status", status);
  }
  if (polls == 300000) return fail("timeout_status", status);
  uint32_t dbg1 = rd(0x00040014u);
  uint32_t instret = rd(0x00040004u);
  asm volatile("fence iorw,iorw" ::: "memory");
  for (unsigned i = 0; i < 512; ++i)
    if (output_prefill[i] != expected_output[i]) return fail("dram_output", i);
  for (unsigned i = 0; i < 512; ++i)
    if (activation_panel_0[i] != expected_activation_panel_0[i]) return fail("act0_input", i);
  for (unsigned i = 0; i < 256; ++i)
    if (weight_panel_0[i] != expected_weight_panel_0[i]) return fail("weight0_input", i);
  for (unsigned i = 0; i < 512; ++i)
    if (activation_panel_1[i] != expected_activation_panel_1[i]) return fail("act1_input", i);
  for (unsigned i = 0; i < 256; ++i)
    if (weight_panel_1[i] != expected_weight_panel_1[i]) return fail("weight1_input", i);
  uart_begin(instret == 105u ? 'K' : 'X');
  uart_hex32(dbg1); uart_hex32(instret); uart_tx('\\n');
  printf("ATLAS_K64_DRAM_OK DBG1=%u INSTRET=%u\\n", dbg1, instret);
  return 0;
}
"""
    args.output_c.write_text(source)


if __name__ == "__main__":
    main()
