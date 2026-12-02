# Connected SmolVLA expert MLP prefix: FireSim metasim

The pinned compiler-generated resident prefix runs two connected phases on
ChipTop0: BF16 activation prepack, then the first MXU0 producer tile. The
producer consumes the cache validated after prepack. Both phases passed exact
output checks in clean and passively profiled metasim, with C00 ROI cycle and
C01 instruction counts matching the four-seed npu-model reference.

| Phase | DBG1 target cycles | C01 | MXU0 compute duty | VPU busy duty | MXU0+VPU overlap |
| --- | ---: | ---: | ---: | ---: | ---: |
| Prepack | 5,576 | 511 | 0% | 54.0% | 0% |
| Producer | 3,694 | 417 | 85.30% | 17.51% | 5.03% |

The 8-bin target-cycle histogram, raw one-cycle tail correction, exact program
and output hashes, source model provenance, DDR3 topology evidence, and clean
run parity are recorded in [proof.json](proof.json). The shared diagnostic
receipts and workload manifest are adjacent. The shared aggregator validated
both phases as one complete **diagnostic prefix** totaling 9,270 target cycles.

The host staged 254,976 declared VMEM bytes through Rocket MMIO. Compiler
model replays tested two nonzero backgrounds and two init seeds with the same
outputs and counters; FireSim did not hash every omitted VMEM byte. Atlas DMA
traffic inside these kernels is zero. Whole-host FASED reads/writes prove the
configured DDR3 route is active but do not measure DDR3 streaming by this
resident MLP kernel. Rocket host staging cycles are recorded separately and
are not board transfer latency or full-layer inference latency. These are
Verilator Golden Gate metasim results, not U250 bitstream measurements.
Both simulators were stopped after the complete validated UART record because
the subsequent host HTIF exit did not finish; their recorded exit 137 is a
post-measurement termination, not an Atlas kernel failure.
