#!/usr/bin/env python3
"""Qualify a physical U250 source-derived K64 DRAM diagnostic capture."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


HOST_SHA = "c79787334ebb925ded72ddf1217decf01b997815c105e3cfc474afb4c8725da9"
BIT_SHA = "b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174"
MANIFEST_SHA = "82e290c4c94f9dca8d9f5f29ec96922dee13be09eaf7763f556198992978cee7"
PROGRAM_SHA = "8c7160ab7757e2293ad200620c17484725c15a6b39a9875eddcf2d898839b999"
EXPECTED_OUTPUT_SHA = "c0925900e4c72124ff290b6d379a6d18da3aab371de4f6b16dad3a61c2f0ca68"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def counters(path: Path, expected_cycles: int) -> dict:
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
    if value("atlas_roi_c00_markers") != 2 or sum(bins) != raw or raw != expected_cycles + 1:
        raise ValueError("Raw Atlas C00 ROI count or histogram is inconsistent")
    if bins[0] < 1:
        raise ValueError("Missing measured idle tail for C00 boundary correction")
    corrected = bins.copy()
    corrected[0] -= 1
    if sum(corrected) != expected_cycles:
        raise ValueError("Corrected histogram does not match DBG1")
    return {
        "first_c00_target_cycle": first_marker,
        "last_sample_target_cycle": int(last[1]),
        "c00_markers": 2,
        "raw_roi_cycles": raw,
        "raw_bins": bins,
        "target_cycles": expected_cycles,
        "bins": corrected,
        "mxu0_compute_busy_cycles": sum(corrected[i] for i in range(8) if i & 1),
        "mxu1_compute_busy_cycles": sum(corrected[i] for i in range(8) if i & 2),
        "vpu_busy_cycles": sum(corrected[i] for i in range(8) if i & 4),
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
    p.add_argument("--source-manifest", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    if sha(args.host_elf) != HOST_SHA or sha(args.bitstream) != BIT_SHA:
        raise ValueError("Host ELF or U250 bitstream changed")
    if sha(args.source_manifest) != MANIFEST_SHA:
        raise ValueError("Compiler source manifest changed")
    source = json.loads(args.source_manifest.read_text())
    if source["program"]["sha256"] != PROGRAM_SHA:
        raise ValueError("Program does not match compiler source manifest")
    if source["expected_output"]["sha256"] != EXPECTED_OUTPUT_SHA:
        raise ValueError("Expected output does not match compiler manifest")
    uart = args.capture / "uartlog"
    log = uart.read_text(errors="replace").replace("\r", "")
    matches = re.findall(r"(?m)^K([0-9a-f]{8})([0-9a-f]{8})$", log)
    if len(matches) != 1 or "\nF\n" in log:
        raise ValueError("Validated K64 UART record missing or failure marker present")
    dbg1, instret = (int(value, 16) for value in matches[0])
    if dbg1 != 16036 or instret != 105:
        raise ValueError(f"Unexpected physical K64 DBG1/C01: {dbg1}/{instret}")
    if "*** FAILED *** simulation timed out" not in log:
        raise ValueError("Expected post-UART HTIF exit timeout record absent")
    observed = counters(args.capture / "AUTOCOUNTERFILE0.csv", dbg1)
    receipt = {
        "schema": "atlas.firesim.u250_k64_dram_hardware_receipt.v1",
        "queue_job_id": 4051,
        "backend": "FireSim U250 hardware",
        "configuration_id": "ee290-pinned-u250-15mhz-15event-k64-dram",
        "workload_scope": "diagnostic",
        "stage_id": "expert.0.mlp.down_k64_dram_older_quantization",
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "source_manifest_sha256": MANIFEST_SHA,
        "program_sha256": PROGRAM_SHA,
        "host_elf_sha256": HOST_SHA,
        "bitstream_sha256": BIT_SHA,
        "output_sha256": EXPECTED_OUTPUT_SHA,
        "output_hash_scope": "host compared all 512 output and 1536 input words against expected arrays",
        "output_validated": True,
        "target_cycles": dbg1,
        "instret": instret,
        "target_clock_hz": 500_000_000,
        "fpga_host_clock_hz": 15_000_000,
        "occupancy": observed,
        "boundary_correction": "subtract one measured idle tail C00 cycle from raw ROI/bin0",
        "compiled_dma_load_bytes": 6144,
        "compiled_dma_store_bytes": 2048,
        "observed_dma_request_bytes": None,
        "observed_fased_transactions": None,
        "traffic_path_evidence": "exact Atlas DMA program changed DDR3 output PT_LOAD sentinel to validated result via pinned SerialTL-to-FASED topology",
        "simulator_clean_exit": False,
        "simulator_exit_detail": "post-UART HTIF stdout/exit timed out at configured cycle bound",
        "evidence_sha256": {path.name: sha(path) for path in args.capture.iterdir()
                            if path.is_file() and path.resolve() != args.out.resolve()},
    }
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"queue_job_id": 4051, "target_cycles": dbg1, "instret": instret,
                      "bins": observed["bins"]}))


if __name__ == "__main__":
    main()
