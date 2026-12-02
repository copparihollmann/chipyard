# Atlas DMA to FASED DDR3 topology proof

The 176-byte Atlas-MLIR generated synthetic topology probe loads 2,048 bytes
from DDR3, applies BF16 ReLU with VPU, and stores 2,048 bytes back to DDR3.
The Rocket host ELF preloads source and output sentinel into separate DDR3
segments before Atlas starts. Both clean and 25-event passively profiled
Golden Gate Verilator metasim validated all 512 output words, all 512 input
words, DBG1=8,064 target cycles, and C01=43 instructions.

Inside the exact C00-to-C00 ROI, the Atlas DMA TileLink A channel accepted 64
aligned 32-byte Gets and 64 PutFull writes, with matching 64 AccessAckData and
64 AccessAck responses. No denied, corrupt, unaligned, wrong-sized, or other
opcode events occurred. The 8-bin occupancy histogram sums to DBG1 after the
measured one-cycle idle-tail correction. The pinned ChipTop0 SerialTL route has
one ChipTop1 AXI-to-FASED timing bridge, and its DDR3 read/write counters
increased while this host ran. FASED samples cover the whole host program;
they are not transaction-level timestamps gated by the Atlas ROI.

The full hashes, counts, timing configuration, output oracle, source revision,
and limitations are in [proof.json](proof.json). The 8,064 FireSim target
cycles are specific to the tethered SerialTL/FASED path and cannot be equated
to the npu-model direct-AXI 3,190-cycle curve. This probe qualifies topology,
not SmolVLA performance. The proof ran in software metasim; U250 bitstreams
are a separate gate.
The two simulator processes were stopped after complete validated UART output
because the following host HTIF exit stalled. Exit 137 records this
post-measurement termination.
