#!/usr/bin/env python3
"""Qualify a physical U250 K32 UART/AutoCounter capture.

The host ELF writes J only after checking all 512 output words, DBG1=474,
and C01=46. The FireSim manager may report DONE even when the simulator later
times out in HTIF stdout/exit, so that condition is recorded separately.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path


HOST_SHA = "1a77e1e7188e154f566fbb6142210e0ce3c8a599f3b5c42b636ac35138de8d54"
BIT_SHA = "b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174"
PROGRAM_SHA = "ed63e3e00061fb15e27f9ccbf2c3fcdf61b9979dbd24db7f1b07538d466bfaf6"
EXPECTED_OUTPUT_SHA = "2498c91e633773df9462b870a9cf5b53b6ae45586257816134450a6ace5db731"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def counters(path: Path) -> dict:
    with path.open(newline="") as stream:
        rows = csv.reader(stream)
        next(rows)
        next(rows)
        labels = next(rows)
        for _ in range(4):
            next(rows)
        marker_index = next(i for i, label in enumerate(labels) if label.endswith("atlas_roi_c00_markers"))
        first_marker = None
        last = None
        for row in rows:
            if first_marker is None and int(row[marker_index]) > 0:
                first_marker = int(row[1])
            last = row
    if last is None or first_marker is None:
        raise ValueError("Atlas C00 markers missing")
    data = dict(zip(labels, last))
    value = lambda suffix: int(next(v for k, v in data.items() if k.endswith(suffix)))
    bins = [value(f"atlas_bin_{i}") for i in range(8)]
    raw = value("atlas_roi_cycles")
    if value("atlas_roi_c00_markers") != 2 or raw != 475 or sum(bins) != raw:
        raise ValueError("Raw Atlas C00 ROI count or histogram is inconsistent")
    if bins[0] < 1:
        raise ValueError("Missing measured idle tail for C00 boundary correction")
    corrected = bins.copy()
    corrected[0] -= 1
    if sum(corrected) != 474:
        raise ValueError("Corrected histogram does not match DBG1")
    return {
        "first_c00_target_cycle": first_marker,
        "last_sample_target_cycle": int(last[1]),
        "c00_markers": 2,
        "raw_roi_cycles": raw,
        "raw_bins": bins,
        "target_cycles": 474,
        "bins": corrected,
        "mxu0_data_busy": value("atlas_mxu0_data_busy"),
        "mxu1_data_busy": value("atlas_mxu1_data_busy"),
        "mxu0_cmd_issue": value("atlas_mxu0_cmd_issue"),
        "mxu1_cmd_issue": value("atlas_mxu1_cmd_issue"),
        "vpu_cmd_issue": value("atlas_vpu_cmd_issue"),
    }


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--host-elf", type=Path, required=True)
    p.add_argument("--bitstream", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    if sha(args.host_elf) != HOST_SHA or sha(args.bitstream) != BIT_SHA:
        raise ValueError("Host ELF or U250 bitstream changed")
    uart = args.capture / "uartlog"
    log = uart.read_text(errors="replace")
    if "\nJ\n" not in log.replace("\r", "") or "\nF\n" in log.replace("\r", ""):
        raise ValueError("Validated K32 UART J marker missing or failure marker present")
    if "*** FAILED *** simulation timed out" not in log:
        raise ValueError("Expected post-UART HTIF exit timeout record absent")
    csv_path = args.capture / "AUTOCOUNTERFILE0.csv"
    result = counters(csv_path)
    receipt = {
        "schema": "atlas.firesim.u250_k32_hardware_receipt.v1",
        "queue_job_id": 4050,
        "backend": "FireSim U250 hardware",
        "configuration_id": "ee290-pinned-u250-15mhz-15event",
        "workload_scope": "diagnostic",
        "stage_id": "gate_k32",
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "program_sha256": PROGRAM_SHA,
        "host_elf_sha256": HOST_SHA,
        "bitstream_sha256": BIT_SHA,
        "output_sha256": EXPECTED_OUTPUT_SHA,
        "output_hash_scope": "host compared all 512 words against this expected output",
        "output_validated": True,
        "target_cycles": 474,
        "instret": 46,
        "target_clock_hz": 500_000_000,
        "fpga_host_clock_hz": 15_000_000,
        "occupancy": result,
        "boundary_correction": "subtract one measured idle tail C00 cycle from raw ROI/bin0",
        "host_ddr3_scratch_readback": True,
        "atlas_dma_bytes": 0,
        "fased_physical_transaction_counts_available": False,
        "simulator_clean_exit": False,
        "simulator_exit_detail": "post-UART HTIF stdout/exit timed out at configured cycle bound",
        "evidence_sha256": {path.name: sha(path) for path in args.capture.iterdir()
                            if path.is_file() and path.resolve() != args.out.resolve()},
    }
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"queue_job_id": 4050, "target_cycles": 474, "bins": result["bins"],
                      "first_c00_target_cycle": result["first_c00_target_cycle"]}))


if __name__ == "__main__":
    main()
