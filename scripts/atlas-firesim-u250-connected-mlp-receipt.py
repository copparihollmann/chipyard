#!/usr/bin/env python3
"""Qualify exact physical U250 connected-MLP output, ROI and occupancy."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


BIT_SHA = "b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174"
PACKET_SHA = "f27176cbcbd240d71c5f6658aa13b50d690265cf1cd5574281826cae0bb20ba9"
HOST = {
    2: ("043476f64fc4b5006d395278c8d67baa4dca3076912311d4cb355f2ddaa6d4fc",
        "2bf32d904e5a4d85ac7808a9f4e9fbdd8a7918fc7a0dbe6a3f20b34064a17676"),
    66: ("ea3ecd9ba5033041c945b99d597683a8abd675f04d93ef0b7ef5a03d52ddadec",
         "c7841b76e70b50e738e60e9a77cd1c8fe1a6c4fce46c79a8aeff12379a1127b2"),
}
EVENTS = ("atlas_roi_cycles", "atlas_roi_c00_markers",
          *(f"atlas_bin_{i}" for i in range(8)), "atlas_mxu0_data_busy",
          "atlas_mxu1_data_busy", "atlas_mxu0_cmd_issue", "atlas_mxu1_cmd_issue",
          "atlas_vpu_cmd_issue")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_uart(path: Path, phases: list[dict], generation: dict) -> dict:
    log = path.read_text(errors="replace").replace("\r", "")
    if re.search(r"(?m)^F[0-9a-f]{24}$", log):
        raise ValueError("Rocket host reported a physical connected MLP failure")
    runs = re.findall(r"(?m)^P([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)
    stages = re.findall(r"(?m)^S([0-9a-f]{16})([0-9a-f]{8})$", log)
    finals = re.findall(r"(?m)^Z([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)
    if len(runs) != len(phases) or len(stages) != 1 or len(finals) != 1:
        raise ValueError("Missing or duplicated per-phase, staging, or final UART records")
    for index, (raw, phase) in enumerate(zip(runs, phases, strict=True)):
        got_index, dbg1, instret = (int(field, 16) for field in raw)
        if (got_index != index or dbg1 != phase["target_cycles_dbg1_model"]
                or instret != phase["instret_model"]):
            raise ValueError(f"Physical DBG1/C01 mismatch in phase {index}")
    staging_ticks = int(stages[0][0], 16)
    staged_bytes = int(stages[0][1], 16)
    completed, dbg1_sum, instret_sum = (int(field, 16) for field in finals[0])
    if (completed != len(phases)
            or staged_bytes != generation["host_staging_bytes_declared"]
            or dbg1_sum != generation["expected_dbg1_sum"]
            or instret_sum != generation["expected_instret_sum"]):
        raise ValueError("Physical final sum/staging contract differs")
    return {"completed_phases": completed, "target_cycles": dbg1_sum,
            "instret": instret_sum, "host_staging_write_mcycle": staging_ticks,
            "host_staging_bytes": staged_bytes,
            "simulator_clean_exit": ('COMMAND_EXIT_CODE="0"' in log and "*** FAILED ***" not in log)}


def parse_auto(path: Path, phases: list[dict]) -> dict:
    with path.open(newline="") as stream:
        reader = csv.reader(stream)
        next(reader); next(reader)
        labels = next(reader)
        for _ in range(4):
            next(reader)
        indices = {name: next(i for i, label in enumerate(labels) if label.endswith(name))
                   for name in EVENTS}
        previous_marker = 0
        marker_samples = {}
        plateaus = {}
        last = None
        for row in reader:
            if len(row) != len(labels):
                continue
            marker = int(row[indices["atlas_roi_c00_markers"]])
            if marker < previous_marker or marker > previous_marker + 1:
                raise ValueError("AutoCounter skipped or reversed a C00 marker")
            if marker > previous_marker:
                marker_samples[marker] = int(row[1])
                previous_marker = marker
            values = {name: int(row[index]) for name, index in indices.items()}
            if marker and marker % 2 == 0:
                plateaus[marker] = values
            last = values
    if (last is None or previous_marker != 2 * len(phases)
            or set(marker_samples) != set(range(1, 2 * len(phases) + 1))
            or set(plateaus) != set(range(2, 2 * len(phases) + 1, 2))):
        raise ValueError("Incomplete C00 marker/plateau evidence")
    prior = {name: 0 for name in EVENTS if name != "atlas_roi_c00_markers"}
    rows = []
    for index, phase in enumerate(phases):
        after = plateaus[2 * (index + 1)]
        diff = {name: after[name] - prior[name] for name in prior}
        if any(value < 0 for value in diff.values()):
            raise ValueError("Counter decreased between phases")
        raw = diff["atlas_roi_cycles"]
        raw_bins = [diff[f"atlas_bin_{i}"] for i in range(8)]
        dbg1 = phase["target_cycles_dbg1_model"]
        if raw != dbg1 + 1 or sum(raw_bins) != raw or raw_bins[0] < 1:
            raise ValueError(f"Raw ROI/bin parity failed at phase {index}")
        bins = raw_bins.copy(); bins[0] -= 1
        if sum(bins) != dbg1:
            raise ValueError(f"Corrected ROI/bin parity failed at phase {index}")
        rows.append({
            "phase": phase["phase"], "program_sha256": phase["program"]["sha256"],
            "target_cycles": dbg1, "instret": phase["instret_model"],
            "raw_roi_cycles": raw, "raw_bins": raw_bins, "bins": bins,
            "mxu0_compute_busy_cycles": sum(bins[i] for i in (1, 3, 5, 7)),
            "mxu1_compute_busy_cycles": sum(bins[i] for i in (2, 3, 6, 7)),
            "vpu_busy_cycles": sum(bins[i] for i in (4, 5, 6, 7)),
            "mxu0_vpu_overlap_cycles": bins[5] + bins[7],
            "mxu0_data_busy_cycles": diff["atlas_mxu0_data_busy"],
            "mxu1_data_busy_cycles": diff["atlas_mxu1_data_busy"],
            "mxu0_cmd_issue": diff["atlas_mxu0_cmd_issue"],
            "mxu1_cmd_issue": diff["atlas_mxu1_cmd_issue"],
            "vpu_cmd_issue": diff["atlas_vpu_cmd_issue"],
            "first_marker_target_cycle_sample": marker_samples[2 * index + 1],
            "second_marker_target_cycle_sample": marker_samples[2 * index + 2],
        })
        prior = {name: after[name] for name in prior}
    if any(last[name] != prior[name] for name in prior):
        raise ValueError("AutoCounter changed after final sampled ROI plateau")
    bins = [sum(row["bins"][i] for row in rows) for i in range(8)]
    if sum(bins) != sum(p["target_cycles_dbg1_model"] for p in phases):
        raise ValueError("Aggregate corrected ROI/bin mismatch")
    return {"c00_markers": previous_marker, "marker_target_cycle_samples": marker_samples,
            "sample_period_target_cycles": 1000, "raw_roi_cycles": last["atlas_roi_cycles"],
            "raw_bins": [last[f"atlas_bin_{i}"] for i in range(8)],
            "target_cycles": sum(bins), "bins": bins, "phases": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phases", type=int, required=True, choices=(2, 66))
    parser.add_argument("--queue-job-id", type=int, required=True)
    parser.add_argument("--packet", type=Path, required=True)
    parser.add_argument("--model-receipt", type=Path, required=True)
    parser.add_argument("--generation-receipt", type=Path, required=True)
    parser.add_argument("--host-source", type=Path, required=True)
    parser.add_argument("--host-elf", type=Path, required=True)
    parser.add_argument("--bitstream", type=Path, required=True)
    parser.add_argument("--capture", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    pin_source, pin_elf = HOST[args.phases]
    if (sha(args.packet) != PACKET_SHA or sha(args.host_source) != pin_source
            or sha(args.host_elf) != pin_elf or sha(args.bitstream) != BIT_SHA):
        raise ValueError("Pinned packet, host, or bitstream changed")
    packet = json.loads(args.packet.read_text())
    model = json.loads(args.model_receipt.read_text())
    generation = json.loads(args.generation_receipt.read_text())
    if (packet["model_receipt_sha256"] != sha(args.model_receipt)
            or packet["schema"] != "atlas.firesim.connected_mlp_compiler_prefetch_host_packet.v1"
            or packet["source_useful_mac_count"] != 96468992
            or packet["atlas_dma_bytes"] != 0
            or model["target_cycles_sum_excluding_uploads"] != 206572
            or generation["packet_sha256"] != PACKET_SHA
            or generation["source_sha256"] != pin_source
            or generation["phases"] != args.phases):
        raise ValueError("Model/packet/host generation differs")
    phases = packet["phases"][:args.phases]
    uart = parse_uart(args.capture / "uartlog", phases, generation)
    auto = parse_auto(args.capture / "AUTOCOUNTERFILE0.csv", phases)
    if auto["target_cycles"] != uart["target_cycles"]:
        raise ValueError("UART DBG1 and AutoCounter corrected ROI disagree")
    bins = auto["bins"]
    cycles = uart["target_cycles"]
    source_macs = 2 * 32 * 32 * 720 if args.phases == 2 else packet["source_useful_mac_count"]
    receipt = {
        "schema": "atlas.firesim.u250_connected_mlp_compiler_prefetch.v1",
        "backend": "firesim_u250_physical",
        "configuration_id": f"ee290-pinned-u250-15mhz-15event-connected-mlp-prefetch-{args.phases}",
        "workload_scope": "diagnostic",
        "stage_id": "expert.0.mlp.connected_m0_down_n0_full_k2048",
        "phase_id": "prepack_producer0" if args.phases == 2 else "complete_connected_tile",
        "window_id": f"sum_of_{args.phases}_atlas.dbg1_c00_delta32.v1_intervals",
        "queue_job_id": args.queue_job_id,
        "packet_sha256": PACKET_SHA,
        "model_receipt_sha256": sha(args.model_receipt),
        "host_source_sha256": pin_source,
        "host_elf_sha256": pin_elf,
        "bitstream_sha256": BIT_SHA,
        "input_sha256": phases[0]["prelaunch_full_vmem_sha256"],
        "input_hash_scope": "constructed full 1MiB CD+staged writes; each staged region read back, full input hash not directly sampled",
        "output_sha256": phases[-1]["postlaunch_full_vmem_sha256"],
        "output_hash_scope": "model-expected full 1MiB VMEM, every word physically read back after every phase",
        "output_validated": True,
        "full_vmem_validated_each_phase": True,
        "target_cycles": cycles, "instret": uart["instret"],
        "target_clock_hz": 500000000, "fpga_host_clock_hz": 15000000,
        "occupancy": auto,
        "boundary_correction": "one observed second-C00 idle-tail cycle removed from bin0 per phase; raw retained",
        "mxu0_compute_busy_fraction": sum(bins[i] for i in (1, 3, 5, 7)) / cycles,
        "mxu1_compute_busy_fraction": sum(bins[i] for i in (2, 3, 6, 7)) / cycles,
        "vpu_busy_fraction": sum(bins[i] for i in (4, 5, 6, 7)) / cycles,
        "mxu0_vpu_overlap_fraction": (bins[5] + bins[7]) / cycles,
        "source_valid_macs": source_macs,
        "nominal_mxu0_peak_macs_per_cycle": 1024,
        "source_useful_mxu0_peak_fraction": source_macs / (1024 * cycles),
        "peak_basis": "structural_nominal",
        "work_count_scope": "captured first-flow expert MLP m0/down-n0 source valid MACs for selected phases",
        "atlas_dma_bytes": 0, "atlas_dram_bytes": 0,
        "host_mmio_staging_bytes": uart["host_staging_bytes"],
        "host_staging_write_mcycle": uart["host_staging_write_mcycle"],
        "host_staging_cycle_scope": "Rocket mcycle around VMEM/IMEM writes; excludes readbacks and queue setup",
        "simulator_clean_exit": uart["simulator_clean_exit"],
        "evidence_sha256": {p.name: sha(p) for p in args.capture.iterdir() if p.is_file()},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"receipt": str(args.out), "queue_job_id": args.queue_job_id,
                      "target_cycles": cycles, "bins": bins,
                      "mxu0_compute_busy_fraction": receipt["mxu0_compute_busy_fraction"],
                      "vpu_busy_fraction": receipt["vpu_busy_fraction"]}))


if __name__ == "__main__":
    main()
