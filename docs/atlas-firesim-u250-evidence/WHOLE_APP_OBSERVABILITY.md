# Per-kernel observability for whole-application FireSim runs

## Why job 4100 saw a 4-cycle ROI

The passive DMA25 observer (`scripts/atlas-firesim-profile-overlay.py`,
`build_observer`) defines:

```
atlas_profile_active <= mux(csrfile.io.execRun,
                            xor(atlas_profile_active, atlas_profile_c00_read), 0)
```

The ROI flag is cleared on every cycle in which Atlas is not executing. A C00
read in one launch therefore cannot open a window that survives a halt.

In job 4100, each of the two bracketing marker launches opened the ROI for
about 2 cycles before its ECALL. The total was 4 ROI cycles, and the DMA
counters read 0.

What does survive is the AutoCounter accumulators. They are never reset, so
every `atlas_roi_*` and `atlas_dma_*` event keeps adding across launches.

## Method that works on the current DMA25 bitstream (no rebuild)

1. **Profiled package with per-launch C00 pairs.** The compiler must emit
   `csrrs xN, 0xC00, x0` at kernel entry and again before the final ECALL in
   every Atlas image. That is the same encoding as the profiled vision images.
   - The pair must **not write C10/C11 (DBG0/DBG1)**.
   - The generated runtime owns DBG1 as an invocation sequence. Its
     `load_raw_program` rejects any image that writes those CSRs, and its
     epilogue copies DBG1 to DBG0 for completion matching.
   - The profiled vision images do write DBG1 (`csrrw 0xC11`), so they cannot
     go through the generated runtime unchanged.
   - Each launch then adds one ROI. The AutoCounter totals are the sum over
     all launches.
   - Expected marker count: `2 × (profiled launches) + 2` (the two bracketing
     marker launches). The one-cycle idle tail per pair is corrected as
     `pairs` cycles taken out of bin0.
2. **Attribution by time.**
   - `atlas-firesim-app-whole-runner.py` now records each call's absolute
     start, in 256-cycle units relative to the window start, together with
     its total, Atlas wait and host io cycles.
   - It also records host mcycle immediately before and after the pre-window
     C00 marker launch (UART `K` record).
   - `atlas-firesim-u250-app-whole-receipt.py` (`attribute()`) aligns the
     AutoCounter local cycle to host mcycle using the first marker sample.
     The uncertainty is one sample period plus the marker launch.
   - It then assigns every sample delta to the call active at that interval's
     midpoint and sums per region kind:
     - ROI cycles and occupancy bins (MXU0/MXU1/VPU busy);
     - Atlas DMA load/store bytes (32 × Get32/Put32) and error events.
   - Activity outside calls is reported separately.
   - A synthetic test reproduced the injected per-call totals exactly.
3. **Sampling.**
   - Use AutoCounter `read_rate` 10,000 for whole flows. Average v7 calls
     last about 10M cycles; calls shorter than a few samples are blurred into
     their neighbours, but per-kind sums stay correct.
   - The CSV is about 150 MB per 20G cycles.
   - DMA traffic outside a launch's C00 pair is not counted. Compiler markers
     should therefore enclose all of the image's DMA.

## Optional observer variant (needs an as3 rebuild, about 8 h)

A **sticky** ROI would allow whole-flow attribution for unprofiled packages:
- it would toggle only on C00 reads and ignore `execRun`, or it would be armed
  and disarmed by a host-visible MMIO write;
- alternatively, add a second, ungated bank of busy/DMA counters.

The time attribution above would then work with any package. This is not
required while the compiler emits per-launch C00 pairs. The user has fixed
the tethered SoC as the only target; this variant keeps that SoC and changes
only passive observer collateral.

## Device-resident builds

`--device-memory-map device-memory-map.json` switches the runner to a layout
in which the compiler owns the whole 32-bit Atlas DMA range
0x9000_0000–0xFFFF_FFFF:

- Each entry needs `address` and `bytes`. Optionally it can carry
  `init: {file}` (a file relative to the package) or
  `init: {parameters_offset}`.
- Entries with `init` are PT_LOADed; entries without it are not.
- The runner rejects entries that overlap each other or lie outside that
  range.

Host-only data moves above 4 GiB:
- I/O at 0x1_0000_0000;
- parameters at 0x1_0800_0000 + ABI offset.

That is inside the 0x8000_0000–0x1_7FFF_FFFF window that jobs 4081 and 4087
showed to be unique. A synthetic map links (task `.tmp/app-runner/resident-test/`).
The schema will be aligned to the compiler's actual `device-memory-map.json`
when it is published.

Above 4 GiB, only the 0x1_0000_0000 page has been read back directly. A
reach probe at about 0x1_3000_0000 should run before relying on the
parameter range.
