#!/usr/bin/env python3
"""Generate a FireSim host for compiler-produced MLP prepack and producer0.

The host initializes the complete 1 MiB VMEM to zero, applies only the
source-verified sparse writes, runs two independent Atlas-MLIR binaries, and
checks both output regions. SerialTL uploads are outside each DBG1 window.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def sha(data: bytes | bytearray) -> str:
    return hashlib.sha256(data).hexdigest()


def blob(root: Path, name: str, digest: str, size: int) -> bytes:
    rel = Path(name)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Unsafe package path: {name}")
    data = (root / rel).read_bytes()
    if len(data) != size or len(data) % 4 or sha(data) != digest:
        raise ValueError(f"Package blob mismatch: {name}")
    return data


def c_array(name: str, data: bytes) -> str:
    words = [int.from_bytes(data[i : i + 4], "little") for i in range(0, len(data), 4)]
    rows = ["  " + ", ".join(f"0x{word:08x}u" for word in words[i : i + 8])
            for i in range(0, len(words), 8)]
    return f"static const uint32_t {name}[{len(words)}] = {{\n" + ",\n".join(rows) + "\n};\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output-c", required=True, type=Path)
    parser.add_argument("--skip-vmem-zero-fill", action="store_true",
                        help="Stage declared writes only; requires separate arbitrary-background model proof")
    args = parser.parse_args()
    root = args.manifest.parent
    manifest = json.loads(args.manifest.read_text())
    if manifest.get("schema") != "merlin.smolvla_quantized_chain_mlp_sparse_loader.v1":
        raise ValueError("Expected connected MLP sparse loader manifest")
    if (manifest.get("initial_vmem_fill_byte") != 0
            or manifest.get("vmem_capacity_bytes") != 1 << 20
            or manifest.get("imem_capacity_bytes") != 1 << 16
            or manifest.get("requires_dram") is not False
            or manifest.get("dma_instruction_count") != 0):
        raise ValueError("Unsupported connected MLP memory contract")
    phases = manifest["phases"][:2]
    if [phase["phase"] for phase in phases] != ["prepack_m0_activation", "producer_m0_k00"]:
        raise ValueError("Expected prepack and producer0 as first two compiler phases")
    if phases[1]["writes"]:
        raise ValueError("Producer0 must consume prepack state with no new writes")
    state = bytearray(1 << 20)
    arrays = []
    writes = []
    occupied = []
    for i, region in enumerate(phases[0]["writes"]):
        addr, size = region["physical_address"], region["bytes"]
        if addr % 4 or size % 4 or addr < 0 or addr + size > 1 << 20:
            raise ValueError(f"VMEM write region {i} exceeds 1 MiB")
        occupied.append((addr, addr + size))
        data = blob(root, region["file"], region["sha256"], size)
        state[addr : addr + size] = data
        name = f"write_{i}"
        arrays.append(c_array(name, data))
        writes.append(f"  for (unsigned i = 0; i < {size // 4}; ++i) wr(VMEM_BASE + 0x{addr:x}u + 4*i, {name}[i]);")
    ordered = sorted(occupied)
    if any(a[1] > b[0] for a, b in zip(ordered, ordered[1:])):
        raise ValueError("Overlapping VMEM write regions")
    if sha(state) != phases[0]["prelaunch_full_vmem_sha256"]:
        raise ValueError("Sparse writes do not reconstruct phase0 prelaunch VMEM")
    for i, phase in enumerate(phases):
        program = blob(root, phase["program"], phase["program_sha256"], phase["program_bytes"])
        if len(program) > 1 << 16:
            raise ValueError(f"Phase {i} exceeds 64 KiB IMEM")
        arrays.append(c_array(f"program_{i}", program))
        output = phase["expected_output"]
        addr, size = output["physical_address"], output["bytes"]
        if addr % 4 or size % 4 or addr < 0 or addr + size > 1 << 20:
            raise ValueError(f"Phase {i} expected output exceeds VMEM")
        data = blob(root, output["file"], output["sha256"], size)
        arrays.append(c_array(f"expected_{i}", data))
        if i == 0:
            state[addr : addr + size] = data
            if sha(state) != phase["postlaunch_full_vmem_sha256"]:
                raise ValueError("Phase0 output does not reconstruct model poststate")
            if phase["postlaunch_full_vmem_sha256"] != phases[1]["prelaunch_full_vmem_sha256"]:
                raise ValueError("Producer0 prelaunch does not follow prepack")

    initial_fill = ("  /* ATLAS_INIT_SPARSE_ONLY: omitted VMEM bytes are unclaimed. */"
                    if args.skip_vmem_zero_fill else
                    "  /* ATLAS_INIT_FULL_ZERO: all 1 MiB VMEM bytes are written. */\n"
                    "  for (unsigned i = 0; i < (1u << 18); ++i) wr(VMEM_BASE + 4*i, 0);")
    source = """#include <stdint.h>
#include <stdio.h>

#define VMEM_BASE ((uintptr_t)0x20000000u)
#define IMEM_BASE ((uintptr_t)0x00020000u)
static inline uint32_t rd(uintptr_t addr) { return *(volatile uint32_t *)addr; }
static inline void wr(uintptr_t addr, uint32_t value) { *(volatile uint32_t *)addr = value; }
/* HOST_STAGE_CYCLE_V1: Rocket mcycle; excludes Atlas DBG1 kernel windows. */
static inline uint64_t host_cycle(void) {
  uint64_t value;
  asm volatile("csrr %0, mcycle" : "=r"(value));
  return value;
}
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
  printf("ATLAS_MLP_FAIL %s[%u]\\n", where, index);
  return 1;
}
static int check_region(uintptr_t addr, const uint32_t *expected, unsigned words) {
  for (unsigned i = 0; i < words; ++i)
    if (rd(VMEM_BASE + addr + 4*i) != expected[i]) return fail("output", i);
  return 0;
}
static int run_phase(const uint32_t *program, unsigned program_words,
                     uintptr_t output_addr, const uint32_t *expected,
                     unsigned output_words, uint32_t *cycles, uint32_t *instret) {
  wr(0x00040018u, 0);
  uint32_t status = rd(0x00040008u);
  if (status != 1 && status != 5) return fail("initial_status", status);
  wr(0x00040010u, 0);
  wr(0x00040014u, 0);
  wr(0x00040004u, 0);
  for (unsigned i = 0; i < program_words; ++i) wr(IMEM_BASE + 4*i, program[i]);
  asm volatile("fence iorw,iorw" ::: "memory");
  wr(0x00040018u, 1);
  unsigned polls;
  for (polls = 0; polls < 300000; ++polls) {
    status = rd(0x00040008u);
    if (status == 5) break;
    if (status != 0 && status != 1) return fail("run_status", status);
  }
  if (polls == 300000) return fail("timeout_status", status);
  *cycles = rd(0x00040014u);
  *instret = rd(0x00040004u);
  return check_region(output_addr, expected, output_words);
}
""" + "\n".join(arrays) + f"""
int main(void) {{
  wr(0x00040018u, 0);
  uint32_t status = rd(0x00040008u);
  if (status != 1 && status != 5) return fail("initial_status", status);
  uint64_t staging_start = host_cycle();
{initial_fill}
{chr(10).join(writes)}
  uint64_t staging_cycles = host_cycle() - staging_start;
  uint32_t cycles0, instret0, cycles1, instret1;
  if (run_phase(program_0, {phases[0]['program_bytes'] // 4},
                0x{phases[0]['expected_output']['physical_address']:x}u,
                expected_0, {phases[0]['expected_output']['bytes'] // 4},
                &cycles0, &instret0)) return 1;
  if (run_phase(program_1, {phases[1]['program_bytes'] // 4},
                0x{phases[1]['expected_output']['physical_address']:x}u,
                expected_1, {phases[1]['expected_output']['bytes'] // 4},
                &cycles1, &instret1)) return 1;
  if (check_region(0x{phases[0]['expected_output']['physical_address']:x}u,
                   expected_0, {phases[0]['expected_output']['bytes'] // 4})) return 1;
  uart_begin(cycles0 == {phases[0]['target_cycles_dbg1_model']}u &&
             instret0 == {phases[0]['instret_model']}u &&
             cycles1 == {phases[1]['target_cycles_dbg1_model']}u &&
             instret1 == {phases[1]['instret_model']}u ? 'K' : 'X');
  uart_hex32(cycles0); uart_hex32(instret0);
  uart_hex32(cycles1); uart_hex32(instret1);
  uart_hex32((uint32_t)(staging_cycles >> 32));
  uart_hex32((uint32_t)staging_cycles);
  uart_tx('\\n');
  printf("ATLAS_MLP_TWO_PHASE_OK C0=%u I0=%u C1=%u I1=%u\\n",
         cycles0, instret0, cycles1, instret1);
  return 0;
}}
"""
    args.output_c.write_text(source)


if __name__ == "__main__":
    main()
