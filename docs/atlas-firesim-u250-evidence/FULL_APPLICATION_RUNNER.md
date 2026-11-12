# FireSim host runner for the generated Merlin C application

This note describes how the native Merlin/Atlas C application package
(`compile-flow-bf16-v6` shape) runs on the EE290 FireSim U250 target. It
covers the target that executes it, the memory map, the timing boundary, and
the gates that remain before a physical run. The generator is
`scripts/atlas-firesim-app-slice-runner.py`.

## What runs where

- **Host core.** ChipTop0's host core (the RV64 Shuttle tile) runs the
  generated C. Atlas runs beside it. FireSim has one 500 MHz target clock:
  `FireSim-generated.const.h` contains a single `ClockInfo`,
  `clock_500.0MHz`, with ratio 1/1. Host `rdcycle` and Atlas DBG1 are
  therefore the same clock, and the clock ratio for `system_window` is 1.
- **Atlas MMIO.** IMEM is at 0x20000 with 64 KiB capacity, and CSR is at
  0x40000. The package header defaults `ATLAS_IMEM_BYTES` to 128 KiB, so the
  runner passes `imem_capacity_bytes = 0x10000` to `atlas_host_init`. The
  largest image in v6 is 32,016 B.
- **Package source.** The generated `handoff/application_combined.c` is
  `#include`d unmodified. Its constants are `static`, so they must be in the
  same translation unit.
  - `application_bind` binds all 1856 region contexts.
  - The runner then replays calls `[first, last]` using exactly the operand
    expressions of the generated `application_driver_run`, copied from the
    parsed call blocks and the 1264-entry `buffers` table.
  - Every call is bracketed by `rdcycle`. `atlas_host_set_clock(rdcycle)`
    enables the runtime's own per-launch timings.
- **Host calls.** The 83 host calls (transpose/gather/select/mask/concat)
  run on the host core inside the same timed interval.
- **Device staging.** `io.write` and `io.read` are bounds-checked `memcpy`
  calls into the absolute Atlas DRAM window. The compiled Atlas programs and
  the generated C both use absolute addresses from 0x9000_0000; v6 spans
  0x9000_0000–0x9069_F000.
- **Parameter binding.** `application_bind_parameters` is not run on
  target. It would SHA-256 all 738,571,064 parameter bytes on the host core.
  The runner's ELF receipt pins `parameters.bin` by SHA instead.

## Target DRAM and explicit address map

The configured target DRAM is **16 GiB, 0x8000_0000–0x4_8000_0000**. The
evidence for that:

- `FireSimEE290TetheredConfig` ChipTop1 sets `WithExtMemSize(16 GiB)`.
- The FASED model is `FRFCFS16GBQuadRank`. The FASED bridge address space is
  2^35.
- The Glossy linker script declares `DRAM LENGTH = 16384M`.
- ChipTop0's SerialTL manager advertises 32 GiB at 0x8000_0000. Only the
  lower 16 GiB is backed.
- `scripts/atlas-firesim-dram-reach-probe.py` tests reachability on the
  physical image. It reads FESVR-loaded distinct patterns at DRAM offsets
  2, 4, 8, 12 and 16 GiB−4 KiB.

The Atlas DMA address is `Cat(dmaBaseReg, reg)`, where `dmaBaseReg` is set by
`DMA_CONFIG`. Without `DMA_CONFIG`, a program reaches only 0x8000_0000–0xFFFF_FFFF.

| Region | Start | End (excl.) | Bytes | Notes |
| --- | --- | --- | --- | --- |
| Host ELF, `application_context`, stack | 0x8000_0000 | 0x9000_0000 | 256 MiB reserved | The layer-0 slice ELF ends at 0x8152_1000. The context holds the 9,263,360 B workspace and 2.5 MB of scratch. |
| Atlas device DMA window | 0x9000_0000 | 0x9400_0000 | 64 MiB | v6 uses 0x9000_0000–0x9069_F000. `io` callbacks reject accesses outside this window. |
| `parameters.bin` | 0xA000_0000 | 0xCC05_B338 | 738,571,064 | FESVR PT_LOAD at ABI offsets. Slice builds load only the ports the slice reads. |
| Declared modeled arena (reserved) | 0x1_0000_0000 | 0x1_6000_0000 | 1.5 GiB | Admission accounting only. The C driver arena is the 9.26 MB workspace. |
| Slice/app inputs, outputs, golden | 0x1_8000_0000 | as needed | — | Live-in and expected live-out tensors. |

The generator rejects a plan if any of these regions overlap or leave the
16 GiB DRAM. It also checks the linked ELF:

- the host image must end below the device window;
- every parameter and golden section must be PT_LOAD-backed.

The full set of reserved regions totals 2.70 GB, which fits easily in 16 GiB.

## Timing boundary

The boundary is `inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram`,
measured on host `mcycle` at 500 MHz.

**Outside the window:**
- FESVR PT_LOAD of the parameters, inputs and golden data;
- `application_bind`;
- copying slice live-ins into the arena.

**Inside the window:**
- every call's `io.write` staging, IMEM program load (`ensure_loaded`),
  start, poll and `io.read`;
- host-region work;
- the gaps between calls.

Validation runs after the end stamp. The UART reports:
- per-call cycles (`T`);
- the window, launches, image loads, IMEM words and staged I/O bytes (`W`);
- per-output mismatch counts (`O`);
- `D` or `E` at the end.

The v6 runtime writes `DBG1 = sequence` before each launch, and v6 was not
compiled with `profile-kernel-cycles`. As a result the C00 ROI and occupancy
bins are not attributable per launch. Occupancy needs a profiled package
build.

## Slice ready now

The layer-0 `lm_expert` slice is calls 209–313:
- 100 Atlas calls and 5 host calls;
- 16 parameter ports, 6,272,668 B;
- live-ins `op281r0`, `op5r0`, `op11r0` and `op318r0`;
- live-out `op582r0` (144,000 B).

It builds and links to `app-slice-209-313.riscv`. Its plan is in the task
`.tmp/app-runner/slice-209-313/plan.json`. It has **not** been run on the
FPGA, for these reasons:

1. **No golden tensors.** v6 ships no live-in or expected-output tensors.
   With `--golden-dir`, the runner loads `<name>.bin` for the live-ins and
   checks the live-outs. Without golden data, the live-ins are zero and
   nothing is validated.
2. **Masked softmax.** Call 278 (`region_287`) is the masked softmax that
   still fails functionally in `npu_model`, and it lies inside this slice.
   The pre-softmax sub-slice 209–276 can be built with `--calls 209:276`
   once golden tensors for it exist.
3. **Coherence.** The generated staging uses cached host `memcpy`, so it
   relies on host/Atlas-DMA coherence. `scripts/atlas-firesim-coherence-probe.py`
   tests this with the unchanged K64 program:
   - cached input staging over PT_LOAD garbage;
   - pre-read output sentinel lines and dirty output lines.

   This chip uses `WithBroadcastManager`, which should make Atlas DMA
   coherent. If the probe fails, the runner needs `coherent = 0` with a
   cache-maintenance hook, and none exists for this core yet.

## Whole-application admission

The whole application can be admitted once the compiler track delivers an
executable flow step. That step must:
- pass end to end in `npu_model`;
- dump golden inputs and outputs;
- preferably be built with `profile-kernel-cycles` for occupancy.

The same generator then runs with `--calls 0:1855 --full-parameters`. The
738 MB PT_LOAD makes the ELF about 750 MB. FESVR loads that before the
window. In earlier jobs, FESVR loading was a small cost next to the fixed
~100M-cycle startup, but a 738 MB load has not been measured yet.
