# Physical U250 MXU1 and VPU isolates

Garden `firesim-queue` job 4064 ran two source-derived, compiler-generated
resident diagnostics on the pinned EE290 U250 image. The [host packet](host-packet.tar.gz)
binds the Merlin/Atlas-MLIR programs, source windows, exact independent output
oracles, and two-seed/two-background `npu_model` checks. The bitstream SHA256
is `b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174`.
The FPGA host clock is 15 MHz; the Atlas target clock is 500 MHz.

| Compiler diagnostic | DBG1 target cycles | C01 instructions | Eight-bin occupancy | RTL unit busy |
| --- | ---: | ---: | --- | ---: |
| MXU1 K720 tile | 2,506 | 269 | `[1724,0,782,0,0,0,0,0]` | MXU1 `782/2506 = 31.21%` |
| First-flow expert SiLU×up | 30,045 | 2,099 | `[9117,0,0,0,20928,0,0,0]` | VPU `20928/30045 = 69.66%` |

Each output and every word of the 1 MiB VMEM matched the expected state after
its program. The host reset VMEM to the model-qualified `0x5A` background and
staged the declared guarded source window for each case. The per-case output,
DBG1, and C01 results matched the pinned model receipts. The passive observer
captured two C00 markers per program and counted one extra idle-tail cycle at
each second marker. The [receipt](physical-receipt.json) preserves raw bins;
removing exactly one bin-0 cycle per case gives bins summing to each DBG1 value.

The MXU1 case has 737,280 source-valid MACs and 753,664 issued padded MACs.
The VPU case has 327,680 source-valid BF16 lane operations. These work counts
come from the source and compiler manifest. Pinned RTL gives the VPU 16 lanes,
including 16 parallel `TanhRec` lanes and LUT ports; its structural nominal
useful-work fraction for this case is `327680/(16×30045) = 68.16%`. This is a
nominal issue-capacity bound, not a measured sustained peak. MXU1 useful-work
rate also remains uncalibrated. The 31.21% and 69.66% values in the table are
RTL occupancy, which counts time active rather than source-valid work.

Both diagnostics have zero direct Atlas DMA/DRAM traffic. Rocket staged
2,680,088 VMEM/IMEM bytes outside the Atlas DBG1 intervals; the staging-write
counter excludes readback and queue setup. These runs isolate compute engines
and do not measure a DRAM-streamed layer or complete SmolVLA action chunk.
The simulator reached the known late HTIF exit timeout after reporting both
validated cases; the receipt records `simulator_clean_exit=false`.
