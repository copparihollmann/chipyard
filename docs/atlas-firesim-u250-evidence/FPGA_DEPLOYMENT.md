# First physical U250 FireSim run

This checklist applies to the three pinned `FireSimEE290TetheredConfig` U250
builds under `/scratch/copparihollmann/tasks/atlas-firesim-u250/u250_{15,25,50}`
on as3. Their 15 passive Atlas AutoCounters and FRFCFS sg093 DDR3 model are
identical except for the requested **FPGA host clock** target. Atlas target
cycles are C00/DBG1 cycles and are reported independently of that host clock.

## Artifact gate

1. Require `resume.exit=0`, `build/vivado_proj/firesim.bit`, the final routed
   timing report, and no Vivado implementation/bitstream errors. Confirm the
   Xilinx part is `xcu250-figd2104-2l-e`; record bitstream SHA256, Vivado 2023.1
   source/build hashes, timing WNS/WHS, and the exact 15-event AutoCounter
   header SHA `9224ed63f2a7ccb587c47f58dab46deeae1959cc7debaaf4e9f3c2b585ac690d`.
2. Pair the bitstream with a driver built from that same header (script
   `scripts/atlas-firesim-build-u250-driver.sh`). Record driver SHA256 and
   shared-library resolution on the runtime host. Do not pair it with the
   later 25-event **metasim-only** DMA observer: that overlay has no U250
   bitstream in these three jobs.
   The 15-event driver SHA256 is
   `c9769d71d10ac5c465e36b5bdd60ff7c2d49772dac159a7522e969a52aaae5a3`.
   Its `libriscv.so` and `libdwarf.so.1` are staged with it under the garden
   task `.tmp/u250-runtime/`; the ELF's `$ORIGIN` RPATH resolves the adjacent
   links, and `ldd` found no missing libraries on Garden.
3. Copy each successful `.bit` and metadata into the managed garden task
   `.tmp/u250-bitstreams/` without altering the as3 source artifact. Preserve
   the `firesim.bit`/driver/host-ELF hashes through any later transfer.

## Runtime-host gate

Garden is the shared FireSim U250 runtime host. Its system inventory
`/opt/firesim-db.json` names a single `xcu250_0`: serial
`Xilinx/21320733400TA`, BDF `42:00.0`. The root-owned
`/usr/local/bin/firesim-queue` service runs as the authorized FireSim runner
and serializes all Garden FPGA jobs. The `agustin` account belongs to the
`firesim` submission group. Read-only queue job `4043` evidence shows a
successful `runworkload-full` flash of `localhost` slot 0 at that exact BDF,
followed by run and teardown. Millennium `a17` has two separate U250 cards
with another user's images; **do not use those cards for this task**.

Use only `firesim-queue runworkload-full` on Garden, with a one-entry immutable
HWDB artifact, explicit `--hw-config`, SHA-pinned bitstream/driver archives and
ELF, declared `sim_slot_0` consumed files, a low-priority bounded timeout,
and the task-local FireSim source/deploy tree. The queue owns the whole
`kill → infrasetup → runworkload → kill` lifecycle and defers cancellation
while a flash is in progress. Never call `firesim-fpga-util.py` or standalone
`firesim infrasetup` for this shared card. A successful queue teardown kills
the simulator but does not restore the previous FPGA image; that is the normal
shared-card queue contract. Previous user bitstream files remain intact.

The first package lives in managed task `.tmp/u250-queue/`: a standard
`xilinx_alveo_u250/{firesim.bit,firesim.mcs,metadata}` tar, a matched
15-event driver bundle, one-entry HWDB, runtime YAML targeting Garden
`localhost`, and a K32 workload JSON. The runtime YAML passes the pinned
FRFCFS sg093 DDR3 timing parameters, `+max-cycles=100000000`, and a 1000-cycle
AutoCounter read rate. Queue job `4044` failed in config parsing before any
flash because the task source copy lacked `config_build_recipes.yaml`.
That file was added from the pinned FireSim sample. The queue job history and
the first qualified physical result are recorded below.

Each U250 run receives a distinct `configuration_id` and measured host rate.
Golden Gate/Verilator metasim receipts cannot be relabeled as hardware results.

## Bounded test order

1. **K32 compiler gate:** 188-byte Atlas program; host validates all 512
   outputs. Compare clean/profiler reference DBG1=474/C01=46, require exactly
   two C00 markers, raw bin sum and the verified one-cycle idle-tail
   correction, and no target failure. This tests the deployed driver/counters.
2. **DDR3 route:** the 176-byte compiler synthetic probe preloads 2 KiB source
   and 2 KiB sentinel as separate ELF PT_LOAD regions, executes one Atlas DMA
   load and store around VPU ReLU, and validates all 512 output words. Its
   metasim DBG1=8,064/C01=43 is a path-specific reference, not an FPGA timing
   prediction. The committed 25-event metasim proof recorded exact DMA A/D
   handshakes; these 15-event FPGA images cannot independently count those
   handshakes. FASED transactions and output checks remain necessary.
3. **Source-derived DRAM K64 down tile:** the Merlin/Atlas-MLIR program is
   424 bytes, with four DDR3 operand blobs and an output sentinel in separate
   PT_LOAD ranges at `0x90000000` through `0x90040000`. The as3 ELF
   `.tmp/k64-dram-host.riscv` checks 512 output words and 1,536 input words.
   The independent model predicts output SHA
   `c0925900e4c72124ff290b6d379a6d18da3aab371de4f6b16dad3a61c2f0ca68`,
   C01=105, and 6,144/2,048 DMA load/store bytes. Its direct-AXI DBG1=6,280
   is not a U250/FASED timing prediction. This is an older-scale [122,116]
   down-only diagnostic, not the pinned full TorchAO chain.
4. **Compute occupancy:** run pinned true-chain N128 baseline/lookahead as
   paired compiler schedules, then connected MLP and qualified MXU0/MXU1/VPU
   isolates. Require exact output and C00/DBG1/bin parity per program. Report
   8-bin MXU0/MXU1/VPU compute-busy duty and overlap separately from useful
   MAC/valid-lane utilization and from host staging or DDR3 transfer time.

Each test has a finite status/target-cycle limit. If a host HTIF exit does not
finish after complete UART and counters, preserve the complete evidence before
stopping that run. A resident diagnostic, a source-derived DRAM tile, and a
full SmolVLA action chunk are distinct coverage scopes; only measured source
phases contribute to each respective latency claim.

## Physical Garden U250 status, 2026-11-11

Queue jobs `4044` and `4045` failed before FPGA programming. Job `4046`
programmed the card, then stopped at a task-local sudo-helper version
mismatch; all eleven helpers now match the installed Garden versions without
changing installed files. Job `4047` completed infrasetup but failed a
consumed-ELF filename check before running the simulator. Job `4048` ran the
compiler-generated K32 image and emitted UART `J`, which the pinned ELF writes
only after checking all 512 output words, DBG1=474, and C01=46. Its
AutoCounter file was not archived because the workload JSON used a lowercase
glob. The exact uppercase output glob is now `AUTOCOUNTERFILE*.csv`.

Job `4049` proved a 50-million-target-cycle startup bound is too short: no
C00 marker appeared. Job `4050` repeated the unchanged K32 ELF and bitstream
with the original 500-million-target-cycle bound. Its archived AutoCounter
CSV reports first C00 at local target cycle 100,404,000, two C00 markers,
raw ROI 475 cycles and bins `[121,94,0,0,260,0,0,0]`. The independently
verified single idle-tail boundary correction yields 474 DBG1 cycles and
bins `[120,94,0,0,260,0,0,0]`; MXU0/MXU1/VPU command issues are `5/0/4`.
The task-local physical receipt and raw CSV are in
`.tmp/physical-u250/4050/`, with the compact receipt copied beside this
document. The simulator timed out later in HTIF stdout/exit; its UART output
and Atlas ROI passed. Queue `DONE` is a control-plane result, not evidence of
a clean target exit. K32 has no direct Atlas DMA and does not qualify DDR3
kernel throughput.

The source-derived K64 DRAM workload ran as queue job `4051` on the same
15-event bitstream. Its pinned ELF loaded four BF16/FP8 operand panels and an
output sentinel into DDR3, then ran the 424-byte Merlin/Atlas-MLIR program.
UART `K00003ea400000069` was emitted after verifying all 512 output and 1,536
input words; DBG1 was 16,036 target cycles and C01 was 105. Two C00 markers
and raw 16,037 bins `[15458,188,0,0,391,0,0,0]` yielded corrected bins
`[15457,188,0,0,391,0,0,0]`. MXU0 compute-busy duty was 1.17%, VPU 2.44%,
MXU1 and overlap zero. This small DDR3 diagnostic spends most of its ROI
waiting on movement/latency; it does not measure a full model layer. The
compiler declares 6,144 load and 2,048 store bytes, but the current 15-event
hardware image does not observe Atlas DMA A/D byte counts. The physical K64
receipt is copied beside this document, with raw CSV in task
`.tmp/physical-u250/4051/`. Its host HTIF exit also timed out after UART;
the queue finished teardown. A separate 15 MHz U250 build
of the previously metasim-qualified 25-event passive DMA observer was launched
on as3 in `u250_15_dma25/`, pinned generated-SV SHA
`11abaa2e0a983033ac0e5179519bfc7f35f9a3e7182b731adfdc7fb91efbf2e3`,
with exactly 12 logical CPUs. It preserves the 15-event 15/25/50 MHz builds
and does not edit taped-out Atlas functional RTL. The 25-event bitstream is
not yet available. On the 15-event image, the eight bins measure MXU0/MXU1/VPU
compute-busy overlap inside DBG1; DMA A/D and FASED whole-host transaction
counts are not available from the current physical K32 capture.

The pinned TorchAO true-chain N128 resident gate ran as queue jobs `4052`
(baseline) and `4053` (VPU PACK lookahead) on the same 15 MHz physical U250
image. Each host compared all 4,096 output words with the same expected bytes,
and the source input and expected output region hashes match across variants.
The compiler programs differ; the lookahead schedule moves a ready VPU PACK
earlier. Both programs fit the 64 KiB IMEM limit and use no Atlas DMA. The
host uploaded 216,224/216,592 declared bytes through MMIO for baseline/
lookahead; this time is outside the Atlas DBG1 interval and is not a DDR3
streamed layer measurement.

| Physical U250 N128 variant | DBG1 target cycles | C01 | MXU0 compute busy | MXU1 compute busy | VPU busy | all-three overlap |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| baseline `4052` | 20,116 | 2,855 | 8,648 (42.99%) | 3,128 (15.55%) | 12,576 (62.52%) | 2,640 (13.12%) |
| lookahead `4053` | 18,948 | 2,947 | 8,648 (45.64%) | 3,128 (16.51%) | 12,592 (66.46%) | 2,552 (13.47%) |

Lookahead saved **1,168 Atlas target cycles (5.81%)**, giving 1.06164×
target-cycle speedup. The physical baseline corrected eight-bin histogram is
`[4264,3056,84,136,6852,2816,268,2640]`; lookahead is
`[3340,2836,44,136,6520,3124,396,2552]`. In each run exactly two C00
markers were observed, and one measured idle tail cycle was removed from raw
bin 0 before requiring the bin sum to equal DBG1. The source fixture supplies
2,304,000 valid MACs per MXU (4,608,000 total) and an uncalibrated structural
nominal peak of 1,024 MACs per target cycle per MXU. The resulting
source-valid/structural-peak fractions are 11.19% per MXU for baseline and
11.87% for lookahead. These work counts come from the pinned model/source
receipt; the 15-event FPGA bitstream does not count completed MACs. RTL
`computeBusy` excludes some weight push/pop service counted by npu_model's
broad `busy_cycles`, so those percentages have different meanings. Raw CSVs
and UART logs are in task `.tmp/physical-u250/{4052,4053}/`; compact
SHA-bound receipts are beside this document. Both UART checks succeeded and
both simulators later timed out during HTIF exit after the result was emitted.

The existing bitstream can run the complete source-derived
M50×N2048×K720 gate as 32 resident launches: each compiled image is at most
5,700 bytes, the retained VMEM is 1 MiB, and the three immutable weight
uploads total 1,507,328 bytes over three phases. The packaged 32 programs
currently contain **no C00 profile reads**, so the 15-event ROI observer would
produce no occupancy bins for them. They must first be recompiled through the
registered Atlas-MLIR pipeline with `profile-kernel-cycles=true`, then
requalified for the same output and retained-VMEM state. A host loop must
upload each phase's weights, reload IMEM for each group, and preserve VMEM
across launches. The model's 78.57% all-MXU0 busy includes weight push/pop;
it is not directly comparable to physical `computeBusy`. A compute-only
model histogram over matching C00 windows is needed for signal-level
comparison. This full gate remains a resident compute diagnostic with zero
Atlas DMA.
