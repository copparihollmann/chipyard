# Physical U250 connected expert MLP tile

The pinned TorchAO source fixture for first flow-step expert layer 0 was
compiled into 66 Atlas programs through Merlin and the registered Atlas-MLIR
pipeline. The sequence prepacked one resident activation, ran 64 gate/up/SiLU
producer tiles, and ran one full-K down tile. This is the captured M0 and
down-N0 connected tile. It is a diagnostic subset of SmolVLA, not a full
action chunk.

The fresh two-seed `npu_model` replay reproduced every compiler program,
independent output oracle, DBG1/C01 pair, and exact 1 MiB VMEM state at every
phase. The [packet](host-packet.tar.gz) preserves 66 SHA-checked compiler
programs and sparse immutable host writes, with a manifest SHA256 of
`f27176cbcbd240d71c5f6658aa13b50d690265cf1cd5574281826cae0bb20ba9`.
All programs fit the taped-out 64 KiB IMEM limit; the resident VMEM footprint
fits 1 MiB. No Atlas DMA instruction occurs in these kernels.

Garden's managed `firesim-queue` used the physical U250, pinned EE290 chip0,
15 MHz FPGA host bitstream SHA
`b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174`,
and its passive 15-event observer. Job 4057 proved prepack plus producer0
before job 4059 ran all 66 phases. The Rocket host initialized VMEM to `0xCD`
once, staged only source operand/sentinel regions and later immutable weights,
reloaded each unchanged compiler program into IMEM, and retained all Atlas
intermediates. After every phase it checked DBG1, C01, declared output
regions, and **every word of the full 1 MiB VMEM** against the exported
model-derived state. Per-phase UART success was required before accepting
the aggregate counters.

| Physical interval | DBG1 target cycles | C01 instructions | MXU0 compute busy | MXU1 compute busy | VPU busy | MXU0+VPU overlap |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Prepack | 3,290 | 487 | 0% | 0% | 91.58% | 0% |
| Producer 0 | 3,034 | 418 | 81.15% | 0% | 21.33% | 5.17% |
| Down tile | 9,106 | 1,548 | 66.06% | 0% | 93.49% | 64.34% |
| Complete 66 phases | **206,572** | **28,779** | **79.19%** | **0%** | **25.62%** | **7.70%** |

The complete corrected eight-bin histogram, indexed as MXU0 + 2×MXU1 +
4×VPU, is `[5961,147677,0,0,37027,15907,0,0]`. Its bins sum exactly to
206,572 DBG1 cycles. The raw passive observer counted 206,638 cycles across
132 C00 markers; each phase had one measured second-marker idle-tail cycle in
bin 0. The correction removes exactly 66 such cycles and retains the raw
values in the [full receipt](physical-full66-receipt.json). The
[prefix receipt](physical-prefix2-receipt.json) independently passed the
same four-marker and exact output checks.

The source contains 96,468,992 valid MXU0 MACs. Dividing by 1,024
MACs/cycle times the 206,572 DBG1 cycles yields **45.61%** of a *structural
nominal* useful-work bound. This is distinct from 79.19% `computeBusy` duty:
the latter counts time the RTL compute engine is active, including padded
work, while the numerator of the useful-work bound counts only source-valid
MACs. The nominal bound has not been calibrated to sustained silicon peak.
The prior all-gate 32-group physical result (19.71% useful, 69.47% MXU0
compute duty) is a different workload.

The host staged 4,517,556 VMEM/IMEM bytes outside the 66 DBG1 intervals and
recorded 26,100,212 Rocket `mcycle` ticks around those writes. That timing
excludes readback and queue setup; it is not an Atlas DMA measurement. The
FASED DDR3 topology supplies the Rocket host, but these Atlas kernels have
zero direct DMA/DRAM bytes. They do not measure DDR3-streamed connected-tile
or full-model latency. The simulator later reached its known HTIF exit
timeout after all result records; the receipt marks `simulator_clean_exit`
false. Queue teardown completed and released the card.
