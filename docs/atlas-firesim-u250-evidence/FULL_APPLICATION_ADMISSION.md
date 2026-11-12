# Admission for a full SmolVLA U250 performance run

The physical connected MLP result in
[`connected-mlp-prefetch/PHYSICAL_RESULT.md`](connected-mlp-prefetch/PHYSICAL_RESULT.md)
qualifies one resident source-derived tile and its passive compute occupancy.
The next full-application run must use the compiler-produced DRAM route and
its own source and numerical proof. The current 15-event bitstream cannot
attribute Atlas DMA request/response traffic inside DBG1; the 25-event U250
observer being built on as3 adds those events without changing taped-out
Atlas functional RTL.

## Required compiler handoff

For each ordered program or chunk, supply a machine-readable manifest that
binds these items by SHA256:

1. The pinned SmolVLA/TorchAO source capture, quantization ID, source shape,
   padding policy, Atlas-MLIR revision, registered pass flags, exact program
   binary and maximum IMEM bytes. No manually assembled Atlas instructions.
2. Exact DRAM operand address, byte count and binary payload; VMEM resident
   input/output regions; the expected Atlas DMA load/store command list and
   useful payload bytes. Physical addresses must avoid Rocket host ELF
   PT_LOAD ranges and fit the FASED DDR3 backing memory.
3. A numerical oracle for each externally visible output and the final
   action chunk, with output bytes/hash and source-valid MAC/lane work.
   Count padded issued work separately. Preserve intermediate values across
   chunk boundaries, including DRAM and VMEM residency.
4. A two-seed `npu_model` execution receipt for the same compiler program,
   exact output and instruction count, plus the model memory path and timing
   profile. Model cycles on its direct-AXI curve are a prediction for that
   curve; the U250 FASED DDR3 path has separate observed DBG1 cycles.
5. A phase graph that identifies all vision, language, expert and action-head
   regions of one 1/10/1 action chunk, and labels any host layout, predicate
   or numerical operation. A hybrid executor can be measured as hybrid, but
   it does not establish a full Atlas-native application run.

The published v6 source parameters occupy **738,571,064 bytes** across 802
ports. A static reachability audit found 269 ports and 99,927,632 logical
parameter bytes reachable from outputs, including 99,823,360 unique FP8
linear-weight bytes. Dead-parameter pruning is a compiler opportunity, not
yet a property of the current package. Until a new compiled manifest proves
that pruning, physical DDR3 admission must count the full 738,571,064-byte
payload **plus** its application arena, workspace and host ELF/PT_LOAD
regions; a 1.5 GiB arena figure alone does not include the external payload.

## Physical execution and acceptance

The Rocket host ELF is compiled through HTIF at `0x80000000`, with separate
PT_LOAD operand blobs in high DDR3 addresses; cached Rocket stores are not
used to stage Atlas DMA inputs. Before queue submission, inspect every ELF
segment for overlap with operand/output regions and verify bitstream, host
driver, packet and HWDB hashes. Run through Garden's managed
`firesim-queue runworkload-full` at low priority with a target-cycle and wall
time bound; the service owns flashing and teardown.

After each compiler program, require status ECALL, exact C01, Atlas output
hash and declared memory guards. Profile the kernel between its two C00
snapshots, using DBG1 as the target-cycle reference. Require exactly two C00
markers and eight passive occupancy bins whose corrected sum equals DBG1.
The observer has shown a one-cycle second-read idle tail per profiled program;
retain raw bins and apply the correction only if the same bound is observed
in the new image. Attribute MXU0/MXU1/VPU busy and their overlap to this
window.

For DRAM performance, also require the 25-event observer to show nonzero
Atlas DMA A/D handshakes in the same ROI. The first 25-event hardware control
adds `+profile-interval=10000` to sample FASED whole-host transactions. Its
32-byte TileLink Get/Put beat
counts must agree with the compiler's DMA commands and expected useful
payload, with bad-size/alignment, denied and corrupt counts at zero. FASED
DDR3 read/write transactions establish that the path reaches timed memory;
those whole-host counters are not kernel-attributed by themselves. Host ELF
fetches, VMEM/IMEM staging, output readback, queue setup and PCIe flashing
are reported outside DBG1, with their own measured bytes and time.

The existing physical K64 source diagnostic proves output correctness under
Atlas DMA, but its 15-event bitstream lacks the exact DMA handshake counters:
6,144 compiled input bytes, 2,048 output bytes, DBG1=16,036 and C01=105.
The earliest 25-event hardware gate is to rerun this unchanged compiler
binary and require 192 Get32 and 64 Put32 handshakes with matching D
responses before interpreting any full application's DRAM utilization.

The U250 FPGA host clock is 15 MHz in the current qualified image. The Atlas
target runs at 500 MHz; FPGA host clock, host simulation rate and Atlas
target-cycle counts remain separate fields. The simulator's known late HTIF
exit timeout is recorded separately from output and ROI validation.
