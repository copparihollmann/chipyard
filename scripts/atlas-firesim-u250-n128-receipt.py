#!/usr/bin/env python3
"""Qualify one physical U250 TorchAO true-chain N128 resident diagnostic."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


BIT_SHA = "b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174"
INPUT_SHA = "8596dbc579fb53dd38a8a6b18ad80ce7f5fe4434cb219c93a9a30680f77c6437"
OUTPUT_SHA = "51791eedb1e324de2f7f0c15314305c5cf17ed0b2b730cfdd42db306aa40bbda"
VARIANTS = {
    "baseline": {
        "job": 4052, "cycles": 20116, "instret": 2855,
        "source_model_receipt": "752db339e18703710c349b48af5c0adc31f9e939345e93287bf5cf9a91040dcf",
        "elf": "dedb591123bc5a83553a63faa6d34c77e8ca4cf841f9b085d356c4c046241cb7",
        "manifest": "036cbcf8ed4f919fa811d8c4dcd7fef02798176b735bfba8f5326d4364c2f084",
        "program": "c4df9e3d247660c141726ae31398a0fbcdfeaaed1ae079f059b1f87c8598c5af",
        "host_mmio_staging_bytes": 216224,
    },
    "lookahead": {
        "job": 4053, "cycles": 18948, "instret": 2947,
        "source_model_receipt": "a5aecf5c36d1b8795ea84f2de3b617fc473497fe5bf93037f997c28c22f3c4fa",
        "elf": "a3729c21a36c1061efc8dea33e469cad3a9dc64d8e5e3eb35f0d18348e69bfab",
        "manifest": "dea9e6d4245c120399ae5aef4084df52949f37cb1e0666b71d4f60bb333b01c5",
        "program": "e633b05924eba61f16077bca02e4ad6e1310243654d9c92b293c674d03978f52",
        "host_mmio_staging_bytes": 216592,
    },
}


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
    p.add_argument("--variant", choices=tuple(VARIANTS), required=True)
    p.add_argument("--queue-job-id", type=int, required=True)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--host-elf", type=Path, required=True)
    p.add_argument("--bitstream", type=Path, required=True)
    p.add_argument("--source-manifest", type=Path, required=True)
    p.add_argument("--source-model-receipt", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    expected = VARIANTS[args.variant]
    if expected["job"] and args.queue_job_id != expected["job"]:
        raise ValueError("Unexpected queue job for pinned variant")
    if sha(args.host_elf) != expected["elf"] or sha(args.bitstream) != BIT_SHA:
        raise ValueError("Host ELF or U250 bitstream changed")
    if sha(args.source_manifest) != expected["manifest"]:
        raise ValueError("Compiler source manifest changed")
    if sha(args.source_model_receipt) != expected["source_model_receipt"]:
        raise ValueError("Source-model work receipt changed")
    model = json.loads(args.source_model_receipt.read_text())
    if (model["valid_useful_macs_by_unit"] != {"0": 2304000, "1": 2304000}
            or model["nominal_mxu_peak_macs_per_cycle_by_unit"] != {"0": 1024, "1": 1024}
            or model["peak_basis"] != "structural_nominal"):
        raise ValueError("Source-model useful MAC or nominal peak changed")
    source = json.loads(args.source_manifest.read_text())
    if source["program_sha256"] != expected["program"]:
        raise ValueError("Program does not match compiler manifest")
    if source["expected_output_region"]["sha256"] != OUTPUT_SHA:
        raise ValueError("Expected output does not match compiler manifest")
    log = (args.capture / "uartlog").read_text(errors="replace").replace("\r", "")
    matches = re.findall(r"(?m)^([KJX])([0-9a-f]{8})([0-9a-f]{8})$", log)
    if len(matches) != 1 or matches[0][0] != "K" or "\nF\n" in log:
        raise ValueError("Validated exact-cycle N128 UART record missing")
    _, cycles_hex, instret_hex = matches[0]
    dbg1, instret = int(cycles_hex, 16), int(instret_hex, 16)
    if dbg1 != expected["cycles"] or instret != expected["instret"]:
        raise ValueError(f"Unexpected physical DBG1/C01: {dbg1}/{instret}")
    clean_exit = 'COMMAND_EXIT_CODE="0"' in log and "*** FAILED ***" not in log
    observed = counters(args.capture / "AUTOCOUNTERFILE0.csv", dbg1)
    receipt = {
        "schema": "atlas.firesim.u250_n128_hardware_receipt.v1",
        "queue_job_id": args.queue_job_id,
        "backend": "FireSim U250 hardware",
        "configuration_id": f"ee290-pinned-u250-15mhz-15event-n128-{args.variant}",
        "workload_scope": "diagnostic",
        "stage_id": "expert.0.mlp.gate_n128_quantized_chain",
        "phase_id": "gate_n128",
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "source_manifest_sha256": expected["manifest"],
        "program_sha256": expected["program"],
        "source_model_receipt_sha256": expected["source_model_receipt"],
        "host_elf_sha256": expected["elf"],
        "bitstream_sha256": BIT_SHA,
        "input_sha256": INPUT_SHA,
        "input_hash_scope": "manifest input-region bytes concatenated in order; output sentinel separate",
        "output_sha256": OUTPUT_SHA,
        "output_hash_scope": "host compared all 4096 output words against this expected output",
        "output_validated": True,
        "target_cycles": dbg1,
        "instret": instret,
        "target_clock_hz": 500_000_000,
        "fpga_host_clock_hz": 15_000_000,
        "occupancy": observed,
        "source_valid_macs_by_unit": {"MXU0": 2304000, "MXU1": 2304000},
        "nominal_peak_macs_per_cycle_by_unit": {"MXU0": 1024, "MXU1": 1024},
        "peak_basis": "structural_nominal",
        "work_count_scope": "source/model useful MACs, not hardware MAC event counts; 32x32x32 MACs per 32-cycle tile initiation is an uncalibrated structural upper bound",
        "boundary_correction": "subtract one measured idle tail C00 cycle from raw ROI/bin0",
        "atlas_dma_bytes": 0,
        "atlas_dram_bytes": 0,
        "host_mmio_staging_bytes_declared": expected["host_mmio_staging_bytes"],
        "full_prelaunch_vmem_hash_claimed": False,
        "simulator_clean_exit": clean_exit,
        "simulator_exit_detail": ("clean simulator exit" if clean_exit else
                                  "post-UART simulator exit did not complete cleanly"),
        "evidence_sha256": {path.name: sha(path) for path in args.capture.iterdir()
                            if path.is_file() and path.resolve() != args.out.resolve()},
    }
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"queue_job_id": args.queue_job_id, "variant": args.variant,
                      "target_cycles": dbg1, "instret": instret, "bins": observed["bins"]}))


if __name__ == "__main__":
    main()
