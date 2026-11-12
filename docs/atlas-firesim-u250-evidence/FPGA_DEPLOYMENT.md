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
3. Copy each successful `.bit` and metadata into the managed garden task
   `.tmp/u250-bitstreams/` without altering the as3 source artifact. Preserve
   the `firesim.bit`/driver/host-ELF hashes through any later transfer.

## Runtime-host gate

Verify a **physical `xcu250` U250** on the chosen PCIe host using inventory or
Vivado hardware identification, then record its BDF/serial and ensure the slot
is idle. Garden's `firesim-tailscale` host has two XDMA endpoints, but their
existing bitstream headers identify `xcvu19p-fsvb3824-2-e`, a different part;
it is not yet qualified for these U250 images. as1–as4 showed no Xilinx PCI
device. No FPGA should be flashed solely from a generic XDMA PCI device ID.

Use the pinned FireSim Xilinx Alveo U250 run-farm flow to load the matched
bitstream, map the chosen BDF, and run the matching driver. The installed
`firesim-fpga-util.py` programs an FPGA and rebinds PCIe; run it only after the
part/BDF check and with the selected slot. Stage in an isolated task directory,
leaving other users' bitstreams and run directories intact. The driver needs
the same FRFCFS timing plusargs as metasim (`.tmp/ddr3-16g-4r-500mhz.plusargs`)
and `+autocounter-readrate=1000` with a per-run CSV path. Preserve UART,
AutoCounter, FASED statistics, driver log, exact command, and bitstream/ELF
hashes. A successful U250 run gets a new `configuration_id` and measured
host rate; metasim receipts cannot be relabeled as hardware results.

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
