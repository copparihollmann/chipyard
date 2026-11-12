#!/usr/bin/env python3
"""Qualify physical U250 retained-VMEM SmolVLA gate groups and ROI bins."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


BIT_SHA = "b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174"
PACKET_SHA = "64ef01aa67a18befe8c535989bac70b041bb3ff4f7e13e968a10d0d529a23d37"
MODEL_SHA = "97611c6abfd873386a83c700975eed9b5423e72d0b7db9b80e400e6e2b09f2bb"
VARIANTS = {
    2: {"job": 4054, "source_sha": "90aec8edf6aded8a7de086343989f0199a8e2709c1a1824bbd42f9796da85ab4",
        "host_sha": "b8d890e500068f80d518f97818b034cff81b4279d3368cb4bea7b17439dd6ac6"},
    32: {"job": 4055, "source_sha": "58b792bdc6e6f45f6cd4d22880836c2c81a615ef62a0798ef19bcd85d5273670",
         "host_sha": "42aa992ecd46249047de9a9aaaa220ce9b538c7098c252792828834a9507f997"},
}
EVENTS = ("atlas_roi_cycles", "atlas_roi_c00_markers",
          *(f"atlas_bin_{i}" for i in range(8)), "atlas_mxu0_data_busy",
          "atlas_mxu1_data_busy", "atlas_mxu0_cmd_issue", "atlas_mxu1_cmd_issue",
          "atlas_vpu_cmd_issue")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def parse_uart(path: Path, entries: list[dict], generation: dict) -> dict:
    log = path.read_text(errors="replace").replace("\r", "")
    if re.search(r"(?m)^F[0-9a-f]{24}$", log):
        raise ValueError("Host reported a physical full-gate failure")
    groups = re.findall(r"(?m)^G([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)
    stages = re.findall(r"(?m)^S([0-9a-f]{16})([0-9a-f]{8})$", log)
    finals = re.findall(r"(?m)^Z([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)
    if len(groups) != len(entries) or len(stages) != 1 or len(finals) != 1:
        raise ValueError("Missing/duplicate group, stage, or final UART records")
    for index, (row, entry) in enumerate(zip(groups, entries)):
        phase_group, dbg1, instret = (int(field, 16) for field in row)
        if (phase_group != (entry["phase"] << 16) | entry["group"]
                or dbg1 != entry["kernel_cycles_dbg1_model"]
                or instret != entry["instret_delta32_c01_model"]):
            raise ValueError(f"Group {index} UART/DBG1/C01 differs from model")
    host_staging_mcycle = int(stages[0][0], 16)
    staged_bytes = int(stages[0][1], 16)
    if staged_bytes != generation["host_staging_bytes_declared"]:
        raise ValueError("Rocket host staging byte count differs")
    completed, dbg1_sum, instret_sum = (int(field, 16) for field in finals[0])
    if (completed != len(entries) or dbg1_sum != generation["expected_dbg1_sum"]
            or instret_sum != generation["expected_instret_sum"]):
        raise ValueError("Final UART totals differ from generated host contract")
    return {"completed_groups": completed, "target_cycles": dbg1_sum, "instret": instret_sum,
            "host_staging_write_mcycle": host_staging_mcycle,
            "host_staging_bytes": staged_bytes,
            "simulator_clean_exit": ('COMMAND_EXIT_CODE="0"' in log and "*** FAILED ***" not in log)}


def parse_auto(path: Path, entries: list[dict]) -> dict:
    with path.open(newline="") as stream:
        rows = csv.reader(stream)
        next(rows)
        next(rows)
        labels = next(rows)
        for _ in range(4):
            next(rows)
        indices = {name: next(i for i, label in enumerate(labels) if label.endswith(name))
                   for name in EVENTS}
        previous_marker = 0
        marker_samples: dict[int, int] = {}
        plateau: dict[int, dict] = {}
        last = None
        for row in rows:
            if len(row) != len(labels):
                continue
            marker = int(row[indices["atlas_roi_c00_markers"]])
            if marker < previous_marker or marker > previous_marker + 1:
                raise ValueError("AutoCounter skipped or reversed a C00 marker transition")
            if marker > previous_marker:
                marker_samples[marker] = int(row[1])
                previous_marker = marker
            values = {name: int(row[index]) for name, index in indices.items()}
            if marker and marker % 2 == 0:
                plateau[marker] = values
            last = values
    if (last is None or previous_marker != 2 * len(entries)
            or set(marker_samples) != set(range(1, 2 * len(entries) + 1))
            or set(plateau) != set(range(2, 2 * len(entries) + 1, 2))):
        raise ValueError("Incomplete sampled C00 transitions or host plateaus")
    prior = {name: 0 for name in EVENTS if name != "atlas_roi_c00_markers"}
    results = []
    for index, entry in enumerate(entries):
        after = plateau[2 * (index + 1)]
        diff = {name: after[name] - prior[name] for name in prior}
        if any(value < 0 for value in diff.values()):
            raise ValueError("AutoCounter event decreased between groups")
        raw = diff["atlas_roi_cycles"]
        bins = [diff[f"atlas_bin_{i}"] for i in range(8)]
        expected = entry["kernel_cycles_dbg1_model"]
        if raw != expected + 1 or sum(bins) != raw or bins[0] < 1:
            raise ValueError(f"Group {index} raw ROI/bin parity failed")
        corrected = bins.copy()
        corrected[0] -= 1
        if sum(corrected) != expected:
            raise ValueError(f"Group {index} corrected ROI/bin parity failed")
        results.append({
            "phase": entry["phase"], "group": entry["group"],
            "program_sha256": entry["program_sha256"],
            "target_cycles": expected, "instret": entry["instret_delta32_c01_model"],
            "raw_roi_cycles": raw, "raw_bins": bins, "bins": corrected,
            "mxu0_compute_busy_cycles": sum(corrected[i] for i in (1, 3, 5, 7)),
            "mxu1_compute_busy_cycles": sum(corrected[i] for i in (2, 3, 6, 7)),
            "vpu_busy_cycles": sum(corrected[i] for i in (4, 5, 6, 7)),
            "mxu0_vpu_overlap_cycles": corrected[5] + corrected[7],
            "mxu0_cmd_issue": diff["atlas_mxu0_cmd_issue"],
            "mxu1_cmd_issue": diff["atlas_mxu1_cmd_issue"],
            "vpu_cmd_issue": diff["atlas_vpu_cmd_issue"],
            "mxu0_data_busy_cycles": diff["atlas_mxu0_data_busy"],
            "mxu1_data_busy_cycles": diff["atlas_mxu1_data_busy"],
            "first_marker_target_cycle_sample": marker_samples[2 * index + 1],
            "second_marker_target_cycle_sample": marker_samples[2 * index + 2],
        })
        prior = {name: after[name] for name in prior}
    if any(last[name] != prior[name] for name in prior):
        raise ValueError("AutoCounter changed after final sampled ROI plateau")
    total_bins = [sum(group["bins"][i] for group in results) for i in range(8)]
    if (sum(total_bins) != sum(entry["kernel_cycles_dbg1_model"] for entry in entries)
            or last["atlas_roi_cycles"] != sum(total_bins) + len(entries)):
        raise ValueError("Complete histogram/DBG1 parity failed")
    return {"c00_markers": previous_marker, "marker_target_cycle_samples": marker_samples,
            "sample_period_target_cycles": 1000,
            "raw_roi_cycles": last["atlas_roi_cycles"],
            "raw_bins": [last[f"atlas_bin_{i}"] for i in range(8)],
            "target_cycles": sum(total_bins), "bins": total_bins,
            "groups": results}


def expected_output_hash(packet: dict, entries: list[dict], root: Path) -> str:
    sentinel = bytearray((root / packet["output_initial"]["file"]).read_bytes())
    full = (root / packet["output_expected"]["file"]).read_bytes()
    for entry in entries:
        for tile in entry["output_tiles"]:
            start = tile["vmem_byte"] - packet["output_initial"]["vmem_byte"]
            sentinel[start : start + 2048] = full[start : start + 2048]
    return hashlib.sha256(sentinel).hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--groups", type=int, choices=tuple(VARIANTS), required=True)
    p.add_argument("--queue-job-id", type=int, required=True)
    p.add_argument("--packet", type=Path, required=True)
    p.add_argument("--model-receipt", type=Path, required=True)
    p.add_argument("--generation-receipt", type=Path, required=True)
    p.add_argument("--host-source", type=Path, required=True)
    p.add_argument("--host-elf", type=Path, required=True)
    p.add_argument("--bitstream", type=Path, required=True)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    pin = VARIANTS[args.groups]
    if pin["job"] and args.queue_job_id != pin["job"]:
        raise ValueError("Queue job differs from pinned physical run")
    if (sha(args.packet) != PACKET_SHA or sha(args.model_receipt) != MODEL_SHA
            or sha(args.host_source) != pin["source_sha"]
            or sha(args.host_elf) != pin["host_sha"]
            or sha(args.bitstream) != BIT_SHA):
        raise ValueError("Source/model/host/bitstream SHA changed")
    packet = json.loads(args.packet.read_text())
    model = json.loads(args.model_receipt.read_text())
    generation = json.loads(args.generation_receipt.read_text())
    if (generation["packet_sha256"] != PACKET_SHA
            or generation["model_receipt_sha256"] != MODEL_SHA
            or generation["source_sha256"] != pin["source_sha"]
            or generation["groups"] != args.groups
            or model["valid_useful_macs"] != 73728000
            or model["dma_instruction_count"] != 0):
        raise ValueError("Generated host/model contract changed")
    entries = packet["entries"][: args.groups]
    uart = parse_uart(args.capture / "uartlog", entries, generation)
    auto = parse_auto(args.capture / "AUTOCOUNTERFILE0.csv", entries)
    if auto["target_cycles"] != uart["target_cycles"]:
        raise ValueError("Physical AutoCounter and UART target cycles differ")
    input_parts = [packet["activation"], packet["output_initial"]]
    input_parts += packet["phase_uploads"][: entries[-1]["phase"] + 1]
    input_hash = hashlib.sha256(b"".join(
        (args.packet.parent / part["file"]).read_bytes() for part in input_parts
    )).hexdigest()
    receipt = {
        "schema": "atlas.firesim.u250_full_gate_hardware_receipt.v1",
        "backend": "FireSim U250 hardware",
        "configuration_id": f"ee290-pinned-u250-15mhz-15event-gate-full-{args.groups}",
        "workload_scope": "diagnostic", "stage_id": "expert.0.mlp.gate_m50n2048k720",
        "phase_id": f"first_{args.groups}_n64_groups", "window_id": "atlas.dbg1_c00_delta32.v1",
        "queue_job_id": args.queue_job_id,
        "packet_sha256": PACKET_SHA, "model_receipt_sha256": MODEL_SHA,
        "host_source_sha256": pin["source_sha"], "host_elf_sha256": pin["host_sha"],
        "bitstream_sha256": BIT_SHA,
        "input_sha256": input_hash,
        "input_hash_scope": "activation, initial A5 output sentinel, then immutable phase weights concatenated in source order; physical VMEM initial fill CD",
        "output_sha256": expected_output_hash(packet, entries, args.packet.parent),
        "output_hash_scope": "complete 262144-byte persistent region after this prefix; every protected 1MiB VMEM word checked after each group by SHA-pinned host",
        "output_validated": True, "protected_vmem_validated_each_group": True,
        "private_pack_scratch_bytes": [0, 2048],
        "target_cycles": uart["target_cycles"], "instret": uart["instret"],
        "target_clock_hz": 500000000, "fpga_host_clock_hz": 15000000,
        "occupancy": auto,
        "boundary_correction": "subtract one measured idle-tail C00 cycle from raw bin0 per program, after exact marker and DBG1 checks",
        "source_valid_macs": args.groups * 2304000,
        "nominal_mxu0_peak_macs_per_cycle": 1024,
        "peak_basis": "structural_nominal",
        "work_count_scope": "source-valid gate MACs from M50xN64xK720 per program, not a hardware MAC counter",
        "atlas_dma_bytes": 0, "atlas_dram_bytes": 0,
        "host_mmio_staging_bytes": uart["host_staging_bytes"],
        "host_staging_write_mcycle": uart["host_staging_write_mcycle"],
        "host_staging_cycle_scope": "Rocket host CSR mcycle around VMEM/IMEM writes only; excludes readback, Atlas DBG1 ROI, and queue setup",
        "simulator_clean_exit": uart["simulator_clean_exit"],
        "evidence_sha256": {path.name: sha(path) for path in args.capture.iterdir()
                            if path.is_file() and path.resolve() != args.out.resolve()},
    }
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"queue_job_id": args.queue_job_id, "groups": args.groups,
                      "target_cycles": uart["target_cycles"], "instret": uart["instret"],
                      "bins": auto["bins"], "source_valid_macs": receipt["source_valid_macs"]}))


if __name__ == "__main__":
    main()
