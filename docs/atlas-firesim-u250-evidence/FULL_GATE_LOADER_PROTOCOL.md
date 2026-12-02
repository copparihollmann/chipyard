# Physical U250 protocol for the complete SmolVLA gate diagnostic

This is a **preflight protocol**, not a claim that the complete gate has run on
the U250. The already validated physical 15 MHz, 15-event bitstream can observe
Atlas MXU0/MXU1/VPU compute occupancy. The compiler must deliver newly
profiled binaries and same-core model receipts before a host ELF is built.
The target is the source-derived M50×N2048×K720 gate in Merlin's
`gate_full_three_phase_mixed_compiler` fixture (32 N64 subgroup programs).
Its all-MXU0 counterpart is the one whose model reported 78.57% **broad**
MXU0 busy; that variant currently has compile/model manifests but no packaged
program binaries in this checkout. The fully packaged mixed-unit variant's
broad model busy is 75.23% MXU0 and 31.84% MXU1.

## Capacity and address contract

| Atlas resource | Exact planned use |
| --- | --- |
| IMEM | 64 KiB capacity; largest current mixed image 5,700 bytes; reload one program at `0x00020000` per group. |
| VMEM | Exactly 1,048,576 bytes at CPU `0x20000000` through `0x200fffff`; initialize once to `0xCD`. |
| Activation | 94,208 BF16 bytes at VMEM offset `0x01000..0x17fff`, packed by the source model as `(2,23,32,2,16)` from the M50/K720 capture. |
| Immutable FP8 weights | Phase0: 659,456 bytes; phase1: 659,456 bytes; phase2: 188,416 bytes. Upload to `0x18000` only at each phase boundary; largest phase ends exactly at output start `0xb9000`. |
| Persistent BF16 output | Prefill `0xb9000..0xf8fff` (262,144 bytes) to `0xA5`; 32 groups write four 2,048-byte tiles each, two M32 blocks × two N32 channels. Final output ends at `0xf9000`, inside VMEM. |
| Private scratch | `0x00000..0x007ff` (2 KiB) may change; model excludes it from protected full-state comparisons. |
| Atlas DRAM/DMA | Zero instructions/bytes in this resident gate. Host ELF arrays may reside in DDR3 and the Rocket host copies them by MMIO; that transfer is outside Atlas kernel ROI. |

The 32 groups are ordered 14 in phase0, 14 in phase1, and 4 in phase2. The
three weight uploads total **1,507,328 bytes**. The activation and output
addresses remain fixed across all launches. The source-valid gate work is
50×2048×720 = **73,728,000 MACs** across the complete diagnostic, independent
of padded M rows and N tiles. Source fixture, FP8 weights, physical packing,
per-program SHA, and four per-group oracle tile hashes must all be pinned to
the compiler's exact source manifest. The host ELF's PT_LOAD ranges must be
checked for overlap with MMIO and any DRAM operand range before deployment.

## Qualification gates before hardware execution

1. Recompile **all 32** virtual programs through the registered
   `--atlas-compile` pipeline with `profile-kernel-cycles=true`. Keep the
   source quantization, unit mapping and no-DRAM mode pinned. Reject an image
   unless it fits IMEM, has exactly the two intended profiled C00 reads, and
   has zero Atlas DMA. The current packaged mixed programs contain **zero**
   C00 reads; the 15-event U250 image cannot produce ROI bins for them.
2. Replay the 32 images on one retained-VMEM `npu_model` core for two distinct
   initialization seeds. Require exact per-group output hashes, the final
   262,144-byte output, protected VMEM state, DBG1/C01 for every group, and
   no host VMEM rehydration between groups. Profiled program hashes and model
   receipt SHA must be immutable in the hardware package. The previous
   unprofiled 320,960-cycle mixed model total is a reference, not a required
   exact value for newly profiled programs.
3. Prove at least the first **two** profiled groups on the physical U250 with
   retained VMEM, bounded status polling, all four output tiles per group and
   the cumulative four C00 markers. This checks repeated exec/ECALL, IMEM
   reload and the observer's expected one raw idle-tail cycle per program
   before committing to the complete 32-launch run.

## Host loader sequence

The Garden `firesim-queue runworkload-full` job owns the U250 slot and
teardown. Use the existing SHA-pinned 15-event bitstream and matching driver;
do not program a card directly. Put source activation, the three immutable
weight blobs, expected output tiles and the 32 compiler binaries in the host
ELF's read-only DRAM image. Before the first Atlas launch, require status 1
or 5, write exec control 0, initialize all 1 MiB VMEM to `0xCD`, then write
the 94,208 activation bytes and 262,144 output sentinel bytes. Optionally
read back staged data; retain a SHA over every prelaunch region actually read.

For each phase, upload only its immutable weight blob to VMEM `0x18000`.
For each group in source order:

1. Require prior Atlas status 1 or 5 and exec control 0. Clear DBG0, DBG1
   and INSTRET; leave VMEM untouched apart from the phase weight update.
2. Write the exact program words to IMEM `0x00020000`, fence host writes,
   assert exec control 1, and poll status with a finite bound until ECALL
   status 5. Treat unexpected status or exhausted bound as a failed run.
3. Require exec control auto-cleared to 0. Read DBG1 and INSTRET and compare
   to that group’s pinned model receipt. Compare **all four** 2,048-byte
   output tiles with the independent target oracle, including M50 padded
   rows. Emit a compact UART record with phase/group, cycles, instruction
   count and output validity. Avoid success-path `printf`: existing host
   programs emitted valid UART results, then stalled in HTIF stdout/exit.
4. Preserve VMEM across the next group. Do not restore a model VMEM snapshot,
   reinitialize activation, or rewrite prior outputs.

At the end, compare the entire 262,144-byte persistent output region and
read back all protected VMEM bytes if claiming full-state physical parity.
If only output/guard regions are checked, label that narrower scope. Record
host upload and IMEM reload cycles/bytes separately from the sum of Atlas
DBG1 cycles. A finite queue timeout and target-cycle cap must account for
Rocket startup and the three host uploads; a 50-million-cycle cap previously
expired before the first Atlas C00 marker, whereas the qualified N128 run
reached its first marker around 101.6 million target cycles.

## Occupancy receipt

The 15-event passive observer toggles ROI on each compiler C00 read and
returns inactive when execRun drops. After 32 successful launches, require
**64 C00 marker events**, raw eight-bin sum equal to the raw ROI counter,
and raw ROI equal to the sum of all independently read DBG1 values plus
**32** measured idle-tail cycles. Subtract 32 only from raw idle bin 0, then
require the corrected eight-bin sum to equal summed DBG1. Keep raw and
corrected fields. Per-group bins may be formed from cumulative AutoCounter
plateaus only when a sampled host gap cleanly separates consecutive marker
pairs; the complete 32-program histogram needs no per-group interpolation.
The observer emits one row per 1,000 target cycles, so sampled host timing has
that precision. Halt after any marker/count or output mismatch and preserve
raw CSV/UART before queue teardown.

The physical histogram is based on RTL `mxu0.io.computeBusy`,
`mxu1.io.computeBusy` and `vpu.io.busy`. The model's 78.57%/75.23% MXU0
figures include weight pushes and pops. Compare them only as differently
defined measurements. A same-window model **compute-only** histogram is
required for direct duty comparison. Source-valid MACs divided by
1,024 MACs/cycle/unit is a structural nominal fraction, not calibrated
physical sustained throughput. This resident gate measures compute and
pipeline overlap; it provides no direct Atlas DMA or DDR3-streaming latency.

## First physical retained-VMEM gate, queue job 4054

The unit agent supplied the all-MXU0 source-derived 32-image packet with
two-seed, two-background same-core model proof. The exact packet SHA is
`64ef01aa67a18befe8c535989bac70b041bb3ff4f7e13e968a10d0d529a23d37`;
the model receipt SHA is
`97611c6abfd873386a83c700975eed9b5423e72d0b7db9b80e400e6e2b09f2bb`.
Its profiled programs have two C00 reads each. The task's
`scripts/atlas-firesim-u250-full-gate-host.py` generated an exact two-group
host ELF (SHA `b8d890e500068f80d518f97818b034cff81b4279d3368cb4bea7b17439dd6ac6`).
It initialized all 1 MiB VMEM bytes to `0xCD`, staged the 94,208-byte
activation, phase0's 659,456-byte weights and 262,144-byte A5 output
sentinel, then launched groups 0 and 1 with retained VMEM. After each launch
the host compared the four independent 2 KiB output tiles and every protected
VMEM word from offset `0x800` through `0xfffff`.

Physical UART recorded exact per-group DBG1=11,415 and C01=1,446, then
summed DBG1=22,830/C01=2,892 and 2,075,960 staged bytes. Four C00 markers
and a sampled host gap separated the launches. Each group's raw ROI was
11,416 with one measured idle tail; the corrected eight-bin histogram was
`[1501,3626,0,0,1984,4304,0,0]`. Thus MXU0 `computeBusy` was
7,930/11,415 = **69.47%**, VPU `busy` was 6,288/11,415 = **55.09%**, and
their simultaneous busy bin was 4,304/11,415 = **37.70%**. MXU1 had no
matmul compute activity in this all-MXU0 source variant. The two groups were
identical in target cycles and occupancy. The source-valid 4,608,000 MACs
for these two groups are 19.71% of the uncalibrated 1,024-MAC/cycle MXU0
structural nominal bound over their DBG1 sum. These distinct percentages
measure different things.

The host recorded 0xA56F8F Rocket `mcycle` ticks around its VMEM/IMEM writes;
those ticks exclude readback and are separate from Atlas DBG1. The
simulator still timed out after successful UART at the 200-million-target-
cycle cap despite this host having **no success-path `printf`**. The earlier
idea that `printf` alone caused the exit stall is disproven. The Garden queue
completed teardown and released the slot. The SHA-bound compact receipt is
`u250-physical-full-gate-prefix2/receipt.json`; raw AutoCounter CSV/UART
remain in task `.tmp/physical-u250/4054/`. The 32-launch physical run is
still a separate gate.

## Complete physical gate, queue job 4055

The same source packet and 15-event 15 MHz U250 bitstream then ran all
**32** compiler-produced N64 group programs in 14/14/4 phase order. The
SHA-pinned host ELF was
`42aa992ecd46249047de9a9aaaa220ce9b538c7098c252792828834a9507f997`.
It initialized 1 MiB VMEM once to `0xCD`, staged activation and the A5
output sentinel once, uploaded the three immutable FP8 weight phases, and
kept all Atlas-produced output tiles in VMEM. It reloaded IMEM per program;
after each ECALL it verified exact DBG1/C01, all four independent output
tiles, and every protected VMEM word from `0x800` through `0xfffff`.
No model VMEM snapshot was written between launches.

UART emitted exactly 32 `G` success records and final `Z` with **365,280
DBG1 target cycles** and **46,260 C01 instructions**, matching the two-seed
profiled same-core model. The host declared 3,097,424 VMEM/IMEM write bytes
and reported 0x107F28E Rocket `mcycle` ticks around those writes. Its
readbacks, queue setup and Atlas kernel cycles are separate costs. Exactly
64 compiler C00 markers were sampled. Every group independently had raw
ROI=11,416 and corrected ROI=DBG1=11,415 with one measured idle tail in
bin0. Summed corrected eight-bin histogram:

| Bin index | Active units | Target cycles |
| ---: | --- | ---: |
| 0 | none | 48,032 |
| 1 | MXU0 | 116,032 |
| 2 | MXU1 | 0 |
| 3 | MXU0 + MXU1 | 0 |
| 4 | VPU | 63,488 |
| 5 | MXU0 + VPU | 137,728 |
| 6 | MXU1 + VPU | 0 |
| 7 | MXU0 + MXU1 + VPU | 0 |

Thus physical RTL MXU0 `computeBusy` was **253,760/365,280 = 69.47%**;
VPU `busy` was **201,216/365,280 = 55.09%**; MXU0 and VPU were
simultaneously busy **137,728/365,280 = 37.70%**. MXU1 `computeBusy` was
zero in this all-MXU0 source schedule. The 73,728,000 source-valid gate MACs
give **19.71%** of the uncalibrated 1,024-MAC/cycle MXU0 structural nominal
peak over DBG1. The prior model's 78.57% broad MXU0 busy includes weight
push/pop, so it is a different event than RTL `computeBusy` and a different
quantity from source-useful throughput. This is a complete **gate fraction**
diagnostic, still resident with zero Atlas DMA; it does not give a full
SmolVLA action-chunk latency or DDR3-streamed performance.

The 500-million-target-cycle simulator cap was reached after all success
UART and AutoCounter records because HTIF exit remained incomplete. The
Garden queue finished teardown and released the FPGA slot. A compact
SHA-bound receipt is at `u250-physical-full-gate-32/receipt.json`; raw
AutoCounter CSV/UART are in task `.tmp/physical-u250/4055/`.
