# Whole flow step 0 (v7) on the direct-AXI EE290Sim U250 image

This run executes the root v7 flow-step-0 package on the primary
`FireSimEE290SimConfig` image (backend `firesim_ee290sim_direct_axi4`) and
compares it with tethered job 4100.

- **Run:** queue job **4153**, bitstream `8f0e5cca…`. The runner ELF is
  unchanged from the tethered comparison point, `flow-v7-whole-v2` (`b5fa0a17…`).
- **Gate: PASSED.** The action, KV passthrough and scalar outputs are bit-identical to
  npu_model functional `actual.npz`, the same as job 4100.
- **Exit:** clean, with `COMMAND_EXIT_CODE=0`.
- **I/O bytes:** host I/O staging is unchanged — 747,950,144 B in and
  449,954,384 B out.

## Warm window

The boundary is `inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram`,
measured on host mcycle at 500 MHz, the same clock as Atlas.

| Component | Direct AXI (4153) | Share | Tethered (4100) | Share |
|---|---|---|---|---|
| warm_window | 11,030,907,051 | 100.0% | 18,183,587,716 | 100.0% |
| atlas_region_calls | 10,735,969,271 | 97.3% | 17,514,617,416 | 96.3% |
| atlas_wait_for_completion (runtime wait_ticks) | 1,670,747,759 | 15.1% | 3,764,409,662 | 20.7% |
| program_load_to_imem (runtime load_ticks) | 9,131,095 | 0.1% | 12,489,567 | 0.1% |
| launch_start (runtime start_ticks) | 1,218,553 | 0.0% | 2,202,127 | 0.0% |
| host_io_copy_to_device (io.write) | 848,564,824 | 7.7% | 2,528,342,534 | 13.9% |
| host_io_copy_from_device (io.read) | 500,034,465 | 4.5% | 1,540,218,865 | 8.5% |
| other_host_work_in_atlas_calls (conversion/packing/dispatch) | 7,706,272,575 | 69.9% | 9,666,954,661 | 53.2% |
| host_region_calls | 287,707,910 | 2.6% | 647,206,628 | 3.6% |
| between_calls_and_output_copies | 7,229,870 | 0.1% | 21,763,672 | 0.1% |
| of_which_progress_uart | 726 | 0.0% | 1,026 | 0.0% |

The window is **11,030,907,051 cycles = 22.06 s**, against 18,183,587,716 on the
tethered image: **1.65× faster**.

| Component | Speedup over tethered |
|---|---|
| Atlas execution | 2.25× |
| Host I/O copies | ~3.0× |
| Host regions | 2.25× |
| Host-side conversion/packing inside Atlas calls | 1.25× |

The host conversion component is mostly CPU compute, so it gained least and
now dominates at 69.9% of the window.

## Run bank

The new observer counts Atlas activity across every launch, from execution-gated
and ungated counters. It is aligned to the host calls within
±10,421 cycles.

**Window totals:**
- Atlas run cycles: 1,670,657,923. This matches the runtime's `wait_ticks`.
- Launches: 3467, which is the 3,466 application launches plus 1 marker.
- Atlas DMA: 1,037,020,224 B loaded and 461,274,912 B stored,
  0.897 B per Atlas-run cycle. There were 0 DMA errors.
- Busy cycles: MXU1 7,209,768, VPU 64,236,298, MXU0 0.

By region kind:

| Region kind | Launches | Atlas run cycles | DMA bytes | B/run cycle | MXU1 busy | VPU busy |
|---|---|---|---|---|---|---|
| accelerator/exact_float_device | 697 | 635,898,423 | 121,381,664 | 0.191 | 0 | 44,608 |
| accelerator/layout_device | 1150 | 543,680,041 | 712,005,696 | 1.310 | 0 | 34,044,518 |
| accelerator/already_quantized | 148 | 325,228,623 | 502,095,872 | 1.544 | 7,209,768 | 5,830,228 |
| accelerator/activation_quantize_device | 980 | 86,533,438 | 36,326,080 | 0.420 | 0 | 21,392,380 |
| accelerator/pointwise | 346 | 47,548,424 | 76,099,584 | 1.600 | 0 | 837,980 |
| accelerator/select_keep_masked_softmax | 16 | 22,805,389 | 37,748,736 | 1.655 | 0 | 860,160 |
| accelerator/pointwise_math | 95 | 6,398,718 | 9,257,856 | 1.447 | 0 | 970,952 |
| accelerator/reduction | 33 | 2,563,856 | 3,379,200 | 1.318 | 0 | 255,024 |
| between_calls | 2 | 1,011 | 448 | 0.443 | 0 | 448 |

`exact_float_device` regions spend 0.64G Atlas cycles with almost no DMA and no
vector or matrix busy. They are scalar-bound, which makes them the largest
Atlas-side target after host staging is removed. `already_quantized` (qlinear)
moves 502 MB at 1.54 B/cycle with MXU1 busy for 7.2M cycles.

Per-kernel C00 occupancy for profiled packages is still pending, because the
compiler's profiling option has not landed yet.
