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
   links, and `ldd` found no missing libraries there. Recheck `ldd` on a17.
3. Copy each successful `.bit` and metadata into the managed garden task
   `.tmp/u250-bitstreams/` without altering the as3 source artifact. Preserve
   the `firesim.bit`/driver/host-ELF hashes through any later transfer.

## Runtime-host gate

The true U250 runtime host is Millennium `a17`, accessible from garden. Its
existing `fpga_db.json` identifies two `xcu250` slots: BDF `04:00.0`, serial
`Xilinx/21330497N036A`, and BDF `09:00.0`, serial `Xilinx/21330497N008A`.
Both existing slot bitstream headers say `xcu250-figd2104-2L-e`, matching our
Vivado part. Recheck this inventory and active simulations immediately before
programming, and select **one** BDF. These slots currently hold another
user's bitstreams (the two existing slot files have SHA256
`1411e18780306d9153a3b3c6d4851298adae7833f079803537e2ae27fc283dc7`);
preserve their files and configuration, and record the selected slot's prior
image/serial for restoration. Garden's separate
`firesim-tailscale` host has `xcvu19p-fsvb3824-2-e` images and is incompatible
with the U250 build. No FPGA should be flashed solely from a generic XDMA PCI
device ID.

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

The a17 BDF-scoped `firesim-fpga-util.py --bitstream` path disconnects and
reconnects PCIe and requires sudo; currently `sudo -n` requires a password.
Its unprivileged `--serial` full-bit path warns that a warm reboot is needed
and is insufficient for a guaranteed immediate PCIe run/restore. Do not
program until the selected slot has a working privileged BDF rescan path or
an operator available for that recovery. Verify the prior image's hash and
the Atlas image's hash before either programming operation.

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
