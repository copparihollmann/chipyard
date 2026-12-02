# Atlas taped-out target on FireSim U250

This configuration keeps ChipTop0 at the pinned `EE290SimPeripheralConfig` used
by `TetheredEE290Config`. ChipTop0 has no direct AXI memory port: its off-chip
transactions cross the 32-bit SerialTL link into the coreless ChipTop1 bringup
host. ChipTop1 exposes the AXI memory port to the FireSim FASED bridge. The
host's UART-TSI port is driven by a FireSim TSI bridge so FESVR can load and
read memory; using the simulation-only DPI `SimTSI` endpoint would leave the
FPGA build without a host loader. FESVR can preload the host ELF through the
`MainMemory_1` loadmem widget. Runtime Shuttle fetches and accesses still
traverse ChipTop0 SerialTL and the FASED DDR3 path; count only those target
transactions as DDR3 traffic evidence.

`FireSimEE290TetheredConfig` changes harness binders and I/O cell models only.
It ties the ChipTop0 JTAG pins inactive in the FireSim harness so the
simulation-only DPI `SimJTAG` module does not enter FPGA synthesis.
It disables TileLink assertion monitors in both chips for FireSim synthesis;
the pinned monitor implementation otherwise emits 131,087-bit literals that
Verilator cannot parse. This removes read-only checks, not TileLink datapaths.
The uninstrumented `AtlasCore` FIRRTL module from FireSim elaboration is
byte-identical to the same module in `TetheredEE290Config` elaboration at pinned
Chipyard commit `245f2a9d203be685176cc01e26e28029c5593202`:
`c9e3c4d36de6213924ad5b95c12e4b86c4b8a61ebf4e2cddc351c5aa6b16d2c7`.
The ChipTop0 wrapper differs in its FireSim I/O cell implementations.

The passive profiler is applied to generated FIRRTL by
`scripts/atlas-firesim-profile-overlay.py`. It adds an AtlasCore-local active
register that starts after the first compiler-profile C00 read and stops on the
second. AutoCounter events report ROI cycles, the two C00 markers, eight
compute-busy combinations indexed by `MXU0 + 2*MXU1 + 4*VPU`, two MXU
data-busy counts, and MXU0/MXU1/VPU command-valid cycle counts. The event nodes are gated
in target logic; sampling the AutoCounter bridge is not used to define ROI.
The compiler's DBG1 delta is the reference for the corrected ROI cycles; a
run is valid only when the marker count is two and the corrected eight bins
sum to DBG1. The overlay is a separate build variant, so the clean target
remains available for cycle and output parity checks.

The MXU bin bits use the taped-out RTL `computeBusy` signal, defined by the
sequencers as `p0IsCompute || anyComputeInFlight`. `dataBusy` is a separate
`pushBusy || popBusy` signal. The pinned npu-model's original MXU `busy_cycles`
counts any live operation, including weight and activation push, compute, and
pop. Those model and FireSim duties have different meanings. A provisional
model compute-only replay is much closer, but its sampling edge and whole
program window differ, so exact occupancy parity is not claimed. The raw
AutoCounter fields named `*_cmd_issue` actually sample `io.cmd.valid`; they
are valid cycles, not proven accepted issues.

The first K32 metasim exposed a one-cycle boundary offset in the overlay:
raw AutoCounter reported 475 cycles and raw bins `[121,94,0,0,260,0,0,0]`,
while both clean and instrumented host programs reported DBG1=474 and
INSTRET=46 after comparing all 512 output words. The second C00 read is
placed after `atlas.complete`; its extra raw sample is idle. The receipt
keeps raw counts and explicitly subtracts one from bin 0 and ROI cycles,
yielding 474 and bins `[120,94,0,0,260,0,0,0]`. The correction requires
exactly two markers, a nonzero raw idle bin, and corrected parity with DBG1.
`scripts/atlas-firesim-k32-proof.py` enforces those gates and records both
clean and profiled FASED transactions. Apply the same correction to another
compiler image only after independent DBG1/AutoCounter parity is demonstrated.

The intended platform config is
`FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config`: FASED DDR3,
four ranks, eight banks, 16 GiB, FR-FCFS scheduler window eight, queue depth
eight, and 32 outstanding reads/writes. ChipTop1 uses 500 MHz bus clocks.
FASED's default timing registers assume 1 GHz; generate a runtime config at
500 MHz before interpreting latency. The U250 `--frequency` setting controls
the FPGA host clock and must be reported separately from target cycles and
the simulated memory clock. The pinned FireSim runtime-config generator throws
`must be inside Builder context` before accepting parameters. Use
`scripts/atlas-firesim-ddr3-runtime.py` to derive explicit timing plusargs
from the bundled Micron 4096Mb x8 `sg093` JSON. The generated manifest records
the source and plusarg hashes; pass those plusargs to every simulator run. The
first plusarg permits FASED to retain its elaborated non-timing defaults while
the explicit DDR3 timing registers are overridden. Without it, FASED rejects
the partial register set before simulation starts.

`scripts/atlas-firesim-host-smoke.py` converts the compiler-generated K32
board fixture to a RISC-V host test. Compile its generated C with the pinned
`riscv64-unknown-elf-gcc` and `htif_nano.specs`; the host runs from DDR3,
checks a scratch DDR3 word, programs Atlas IMEM/VMEM over MMIO, checks ECALL,
DBG1, instruction count, and every output word. This is a metasim qualification
image, separate from physical board use.
After the output check, it emits one byte on ChipTop0 UART0 at `0x10020000`
before HTIF stdout. `K` means all output words matched, DBG1 was 475, and
INSTRET was 46; `J` means the same with DBG1 474; `X` means outputs matched but
one of those reference counters differed; `F` means a host-side check failed.
This marker is diagnostic only: a qualified receipt still needs the exact
DBG1 value and clean/profiled output parity.

For the pinned Merlin/TorchAO N128 quantized-chain workload, use
`scripts/atlas-firesim-sparse-host.py --manifest <Merlin sparse-loader manifest>
--reference-dbg1 <independent model delta> --output-c <task-tmp C file>`. It checks all blob hashes and the 64 KiB IMEM /
1 MiB VMEM bounds, then emits host code that writes the compiler image and
only the declared VMEM regions and verifies every declared output word. The
current sparse fixture has 11,424 IMEM bytes, 94,208 activation bytes, 94,208
weight bytes, and 16,384 output bytes. It does not claim the full-VMEM hash
from the npu-model run, which used an explicit 0xCD fill across all 1 MiB.
Its UART0 result is written after every output word passes: `K` means DBG1
matches the supplied independent model delta, `J` means model+1, `X` means
another DBG1 value, and `F` means a host check failed. A successful result
continues with two eight-digit ASCII hexadecimal words for DBG1 and INSTRET,
then a newline, so both counters are available even if the later HTIF stdout
stalls. The pinned FireSim UART0 bridge enqueues the previous `txData`
register value on the eighth data bit and drops bit 7 of each byte. An earlier
binary-payload diagnostic exposed this (`0x94` was captured as `0x14`); the
ASCII payload uses seven-bit characters and leaves the in-flight FPGA builds
unchanged. The raw and
boundary-corrected AutoCounter bins must still be checked independently.
`scripts/atlas-firesim-sparse-proof.py` validates those bins against exact
DBG1, clean/profiled output and INSTRET parity, FASED transactions, and the
Merlin blob hashes. Its receipt reports host staging writes separately and
marks the 1 MiB VMEM fill and DDR3-streamed layer latency unqualified.
After qualification, `scripts/atlas-firesim-sparse-measurement.py` converts
the proof and Merlin sparse manifest to the shared
`atlas.smolvla.measurement.v1` receipt using
`docs/atlas-n128-diagnostic-workload.json`. Both baseline and lookahead are
separate configurations of the single
`expert.0.mlp.gate_n128_quantized_chain/gate_n128` diagnostic, so
they cannot fill a whole action chunk. The receipt records logical host
staging bytes with unmeasured transfer seconds, `transfer_timing_qualified:
false`, and zero direct Atlas DRAM/DMA bytes inside the DBG1 kernel window.
FASED DDR3 transactions for the host remain separate. Metasim has no FPGA
host-clock measurement; no 50/25/15 MHz value may be used as the Atlas clock.
The physical board's baseline can use the same Atlas program and produce the
same DBG1 delta, but its full-VMEM staging has a different input/output state
hash scope and no DDR3 path. The shared aggregator must leave its cross-system
cycle delta null until those memory and state scopes match.

The paired N128 metasim diagnostic passed clean and profiled runs for both
compiler schedules. Baseline: DBG1 20,116, INSTRET 2,855, corrected bins
`[4264,3056,84,136,6852,2816,268,2640]`. VPU PACK lookahead: DBG1 18,948,
INSTRET 2,947, bins `[3340,2836,44,136,6520,3124,396,2552]`. Both checked
all 4,096 output words and produced the same declared input/output hashes.
The lookahead saves 1,168 target cycles (5.81%) over the same DDR3 host path
and DBG1 window. Its binary differs, so the comparison is a paired compiler
schedule result, not a clean-versus-instrumented perturbation test. The
host's FASED transaction totals also differ slightly between schedules
because the host ELF and Atlas IMEM image sizes differ; they are outside the
Atlas DBG1 kernel window. All phase receipts retain the raw AutoCounter
one-cycle tail and corrected bins separately.
Durable proof, shared measurement receipts, and paired aggregate are under
`docs/atlas-firesim-u250-evidence/`; each proof records SHA-256 hashes of the
UART output, AutoCounter CSV, FASED CSV, simulator logs, and DDR3 timing
plusargs. Raw simulator logs remain in the isolated as3 task `.tmp/` because
they are large and include host boot traces.

## Required gates before Vivado launch

1. Elaborate both configs and confirm the uninstrumented AtlasCore hashes
   match; ensure no `SerialRAM` or DPI `SimTSI` module in the FireSim target.
2. Confirm exactly one FASED bridge, one TSI bridge, and all 15 Atlas
   AutoCounter events in Golden Gate output.
3. In metasim, load a small compiler-generated Atlas program through TSI,
   check output and DBG1, and prove a read and write initiated on the
   SerialTL/ChipTop1 AXI path traverses FASED with model latency. A bridge
   annotation alone is insufficient proof of timed traffic.
4. Run clean and instrumented variants of the same image and input. Require
   identical output, target cycles, instruction count, and stable memory
   transaction behavior. Then launch isolated 50/25/15 MHz Vivado jobs
   concurrently, each with a 12-logical-CPU affinity and `set jobs 12`.

The launcher also accepts `--provisional` after a JSON evidence file when
Golden Gate and byte-level AtlasCore parity pass, TSI and FASED bridges exist,
FASED initializes its DDR3 timing registers, and target reads are observed.
This starts the three independent synthesis candidates while a slow UART-TSI
metasim continues. Their bitstreams and performance receipts remain
unqualified until gates 3 and 4 pass; any defect requires rebuilding from
corrected collateral.

## Vivado 2023.1 implementation resume

The first simultaneous 50/25/15 MHz as3 jobs all completed `synth_1` and
then stopped before placement at `Common 17-110 Invalid property value` in
the pinned U250 `strategy_CONGESTION` implementation Tcl. A property probe
against the installed Vivado 2023.1 project showed that the empty
`OPT_DESIGN.DIRECTIVE` and `POST_ROUTE_PHYS_OPT_DESIGN.DIRECTIVE` values are
rejected. The run exposes the directive and extra-option properties under
`STEPS.*.ARGS.*`; the original file uses the older names. The synthesized
Atlas logic and DDR3/counter configuration are unaffected.

`scripts/atlas-firesim-vivado-implementation-2023.1.tcl` preserves the pinned
strategy and implementation/timing gates, uses the actual `ARGS` properties,
and omits empty directives. The launch script copies it into each isolated
job only after verifying the original `implementation.tcl` SHA-256
`226a40204c0a77c4e64a4abe8457baafe17171499c9f539e5a492279427379d9`.
For the first three jobs, `scripts/atlas-firesim-vivado-resume-2023.1.tcl`
opens the existing project, checks `synth_1` completion, and runs only the
implementation and post-implementation scripts.
`scripts/atlas-firesim-vivado-resume-worker.sh` keeps the original 12-core
affinity per job and records `resume.exit` separately from the original
`build.exit=1`; the original failure logs are retained. A resumed bitstream
remains unqualified until placement, routing, timing, and the runtime proof
all pass.

Until gate 3 passes, any receipt must leave
`memory_path_proof.traffic_reaches_bridge=false`, and no result may be labeled
`firesim_ddr3`. Use a distinct `memory_path_id` for this
ChipTop0-SerialTL-ChipTop1-AXI-FASED route, including a hash of the runtime
DDR3 configuration. It is not equivalent to an npu-model direct-AXI path.
