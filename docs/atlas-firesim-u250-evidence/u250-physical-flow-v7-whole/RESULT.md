# Whole flow step 0 (v7) on the physical DMA25 U250: staged-hybrid baseline

This run executes root's v7 flow-denoise step 0 package end to end on the
physical U250 FireSim target, using the generated C application as-is. It
is the baseline for the device-residency work.

- **Package:** `/scratch/agustin/merlin/tasks/atlas-smolvla-cross-system-20261111/.tmp/flow-v7/compiled`
  - manifest SHA `99a72cad332ff1588355db4cba1c961851bf41fdd6af5577cd2962a907471b4d`
  - 1808 calls: 1757 Atlas, 51 host
  - parameters SHA `f85ca2c5…`
- **Run:** Garden queue job **4100** on DMA25 bitstream `523f568f…`.
  - Runner: `scripts/atlas-firesim-app-whole-runner.py`, ELF `53c9b5027d228332…`.
  - The ELF loads the 269 parameter ports that the calls reference: 99,962,936 B, at their ABI offsets from 0xA000_0000.
  - Every address is below 0x1_0000_0000, inside the measured 4 GiB unique DRAM.
- **Gate: PASSED.** All three outputs match the npu_model functional `actual.npz` **bit for bit**:
  - action `[1,50,32]`: 0 mismatched words of 1,600 (`844a3297…`);
  - KV passthrough: 0 of 1,157,120;
  - scalar: 0 of 1.

  The cross-check also holds: host io bytes equal the npu_model receipt exactly
  (host→device 747,950,144 B, device→host 449,954,384 B), and
  Atlas launches = 3466 (npu_model: 3466).

## Warm window

The boundary is `inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram`,
measured on host mcycle, which is the Atlas clock (500 MHz).

**18,183,587,716 target cycles = 36.37 s.**

| Component | Cycles | Share of window |
|---|---|---|
| warm_window | 18,183,587,716 | 100.00% |
| atlas_region_calls | 17,514,617,416 | 96.32% |
| atlas_wait_for_completion (runtime wait_ticks) | 3,764,409,662 | 20.70% |
| program_load_to_imem (runtime load_ticks) | 12,489,567 | 0.07% |
| launch_start (runtime start_ticks) | 2,202,127 | 0.01% |
| host_io_copy_to_device (io.write) | 2,528,342,534 | 13.90% |
| host_io_copy_from_device (io.read) | 1,540,218,865 | 8.47% |
| other_host_work_in_atlas_calls (conversion/packing/dispatch) | 9,666,954,661 | 53.16% |
| host_region_calls | 647,206,628 | 3.56% |
| between_calls_and_output_copies | 21,763,672 | 0.12% |
| of_which_progress_uart | 1,026 | 0.00% |

Notes on the components:

- **Atlas wait:** the runtime's `wait_ticks`. This is the time Atlas executes,
  including its DMA, while the host polls.
- **Program loads:** `load_ticks`. There were 1598 image loads
  and 1868 reuses, writing 413,922 IMEM words.
- **Host io copies:** `io.write` / `io.read` memcpy staging into the
  0x9000_0000 device window. This was 35,953 + 21,917 copies.
- **Other host work in Atlas calls:** what the generated region code does on
  the host core outside those three. This covers source-format conversion,
  packing, padding, BF16/FP8 marshalling, and checks.
- **Host regions:** the 51 byte-preserving and predicate regions.
- **Between calls:** call bookkeeping plus `application_invoke`'s output
  copies, including the 4.6 MB KV passthrough memcpy.

## By region kind

The "other host" column is total − wait − io.

| Region kind | Calls | Total cycles | Share | Atlas wait | Host io | Other host |
|---|---|---|---|---|---|---|
| accelerator/pointwise | 346 | 4,885,164,607 | 26.9% | 152,356,004 | 153,380,078 | 4,579,428,525 |
| accelerator/already_quantized | 148 | 4,655,950,147 | 25.6% | 998,618,084 | 477,491,228 | 3,179,840,835 |
| accelerator/layout_device | 771 | 4,537,808,538 | 25.0% | 1,557,572,043 | 2,969,725,765 | 10,510,730 |
| accelerator/exact_float_device | 180 | 1,390,904,034 | 7.6% | 804,592,321 | 244,083,948 | 342,227,765 |
| accelerator/select_keep_masked_softmax | 16 | 875,001,841 | 4.8% | 74,042,248 | 82,561,617 | 718,397,976 |
| host/host:byte-preserving | 49 | 647,128,051 | 3.6% | 0 | 0 | 647,128,051 |
| accelerator/pointwise_math | 83 | 492,503,431 | 2.7% | 19,253,102 | 20,827,707 | 452,422,622 |
| accelerator/activation_quantize_device | 180 | 434,433,791 | 2.4% | 150,678,554 | 115,240,581 | 168,514,656 |
| accelerator/reduction | 33 | 242,851,027 | 1.3% | 7,297,306 | 5,250,475 | 230,303,246 |
| host/host:exact-source-predicate | 2 | 78,577 | 0.0% | 0 | 0 | 78,577 |

## Memory

**FASED, whole simulation:**
- 98,323,040 read transactions / 656,955,490 beats;
- 44,447,968 write transactions / 297,924,380 beats.

These counts cover the whole simulation:
- FESVR loading of about 105 MB;
- the window's host memcpy staging;
- Atlas DMA;
- validation.

`rrespError` became 2 at FASED sample 2545, about 127M target cycles into
the run. That is during host start-up and binding, before the window
started. The outputs were exact.

**DMA25 Atlas DMA counters: not available for this package.**
- The two single-instruction C00 marker launches did register: marker
  samples appear at target cycles 131.5M and 18.315G.
- The observer's ROI counted only 4 cycles, however. The ROI does not stay
  open across Atlas halts and launches.
- So the A/D handshake counters cover only the marker instructions, and
  read 0.
- Kernel-attributed Atlas DMA bytes and the per-kernel occupancy bins
  **remain pending the profiled package**, which has C00 markers inside each
  kernel.
- Meanwhile, the device-side traffic is bounded by the staged host io: Atlas
  reads the 747,950,144 B the host stages and writes the
  449,954,384 B the host reads back, plus status pages.

## Reading

- The baseline is dominated by host-side work on the 500 MHz host core:
  - generated-code conversion and packing: 53%;
  - io staging copies: 22%;
  - host regions: 4%.
- Atlas execution, including its own DMA, is 21% of the window.
- IMEM program loads are negligible (0.07%).
- This is the expected profile of the staged hybrid. Removing host staging
  (device residency) attacks about 75% of the window.
