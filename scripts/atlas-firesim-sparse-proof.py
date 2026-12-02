#!/usr/bin/env python3
"""Validate a Merlin sparse Atlas workload on clean and profiled FireSim.

The host's UART0 result consists of one validation marker followed by exact
eight-digit ASCII hex DBG1 and INSTRET words. This is a resident-kernel proof, not a
DDR3-streamed layer or whole-model inference latency measurement.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_uart(path: Path, model_dbg1: int) -> dict:
    raw = path.read_bytes()
    payload = raw[:18]
    if (len(payload) != 18 or payload[0:1] not in (b"K", b"J")
            or payload[-1:] != b"\n"
            or any(byte not in b"0123456789abcdef" for byte in payload[1:17])):
        raise ValueError(f"Sparse output/DBG1 UART gate failed: {raw[:18]!r}")
    marker = raw[0:1].decode()
    cycles = int(payload[1:9], 16)
    instret = int(payload[9:17], 16)
    if cycles != model_dbg1 + (marker == "J"):
        raise ValueError("UART DBG1 does not agree with its result marker")
    return {"marker": marker, "dbg1_cycles": cycles, "instret": instret,
            "output_validated": True, "uart_payload_ascii": payload.decode()}


def fased_stats(path: Path) -> dict[str, int]:
    rows = list(csv.DictReader(path.open()))
    if len(rows) < 2:
        raise ValueError("FASED did not provide runtime samples")
    keys = ("totalReads", "totalReadBeats", "totalWrites", "totalWriteBeats")
    values = {key: int(rows[-1][key]) for key in keys}
    if any(value <= 0 for value in values.values()):
        raise ValueError(f"DDR3 target traffic was absent: {values}")
    return values


def auto_stats(path: Path) -> tuple[dict[str, int], int | None]:
    rows = list(csv.reader(path.open()))
    if len(rows) < 8 or rows[2][0] != "label":
        raise ValueError("Unexpected AutoCounter CSV")
    labels = [label.rsplit("_atlas_", 1)[-1] for label in rows[2]]
    values = [int(value) for value in rows[-1]]
    events = {key: value for key, value in zip(labels, values)
              if key.startswith(("bin_", "roi_", "mxu", "vpu"))}
    if events.get("roi_c00_markers") != 2:
        raise ValueError("Expected exactly two compiler C00 markers")
    bins = [events[f"bin_{i}"] for i in range(8)]
    if sum(bins) != events["roi_cycles"] or bins[0] < 1:
        raise ValueError("Raw Atlas occupancy bins are inconsistent")
    first_marker_sample = None
    marker_col = labels.index("roi_c00_markers")
    for row in rows[7:]:
        if int(row[marker_col]) >= 1:
            first_marker_sample = int(row[0])
            break
    return events, first_marker_sample


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--variant", choices=("baseline", "lookahead"), required=True)
    parser.add_argument("--model-dbg1", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    tmp = args.task_root / ".tmp"
    manifest = json.loads(args.manifest.read_text())
    if manifest.get("schema") != "merlin.atlas_sparse_resident_loader.v1":
        raise ValueError("Unsupported Merlin sparse loader manifest")
    if manifest.get("full_vmem_hash_requires_cd_fill") is not True:
        raise ValueError("Expected sparse loader to disclose the full-VMEM fill difference")
    directory = args.manifest.parent
    blobs = [(manifest["program_file"], manifest["program_sha256"])]
    blobs.extend((region["file"], region["sha256"]) for region in manifest["input_regions"])
    output = manifest["expected_output_region"]
    blobs.append((output["file"], output["sha256"]))
    for name, digest in blobs:
        if sha(directory / name) != digest:
            raise ValueError(f"Merlin blob SHA-256 mismatch: {name}")

    timing = tmp / "ddr3-16g-4r-500mhz.plusargs"
    timing_sha = sha(timing)
    timing_manifest = json.loads((tmp / "ddr3-16g-4r-500mhz.json").read_text())
    if timing_manifest["plusargs_sha256"] != timing_sha:
        raise ValueError("DDR3 timing manifest mismatch")
    header = tmp / "goldengate-candidate/FireSim-generated.const.h"
    if header.read_text().count("new FASEDMemoryTimingModel(") != 1:
        raise ValueError("FASED bridge is absent or duplicated")

    evidence = {"merlin_manifest": sha(args.manifest), "fased_header": sha(header),
                "ddr3_plusargs": timing_sha}
    runs = {}
    for mode in ("candidate", "clean"):
        run = tmp / f"run-n128-{args.variant}-{mode}"
        log_path = run / "sim.log"
        log = log_path.read_text(errors="replace")
        if "+mm_useHardwareDefaultRuntimeSettings_0" not in log or "Commencing simulation." not in log:
            raise ValueError(f"FASED DDR3 did not initialize in {mode}")
        for plusarg in timing.read_text().splitlines():
            if plusarg not in log:
                raise ValueError(f"DDR3 timing plusarg missing in {mode}: {plusarg}")
        uart_path = run / "uart0.out"
        result = read_uart(uart_path, args.model_dbg1)
        stats_path = run / "memory_stats0.csv"
        result["fased"] = fased_stats(stats_path)
        result["host_exit_observed"] = (run / "sim.exit").exists()
        runs[mode] = result
        evidence[f"{mode}_log"] = sha(log_path)
        evidence[f"{mode}_uart"] = sha(uart_path)
        evidence[f"{mode}_fased"] = sha(stats_path)
    if runs["candidate"]["dbg1_cycles"] != runs["clean"]["dbg1_cycles"]:
        raise ValueError("Clean/profiled DBG1 differs")
    if runs["candidate"]["instret"] != runs["clean"]["instret"]:
        raise ValueError("Clean/profiled Atlas INSTRET differs")
    if runs["candidate"]["fased"] != runs["clean"]["fased"]:
        raise ValueError("Clean/profiled FASED transaction counts differ")
    if runs["candidate"]["dbg1_cycles"] != args.model_dbg1:
        raise ValueError("FireSim DBG1 does not match the independent model")

    auto_path = tmp / f"run-n128-{args.variant}-candidate/atlas-auto-0.csv"
    events, first_marker_sample = auto_stats(auto_path)
    evidence["autocounter"] = sha(auto_path)
    raw_bins = [events[f"bin_{i}"] for i in range(8)]
    corrected_bins = raw_bins.copy()
    corrected_bins[0] -= 1
    corrected_cycles = events["roi_cycles"] - 1
    if corrected_cycles != runs["candidate"]["dbg1_cycles"] or sum(corrected_bins) != corrected_cycles:
        raise ValueError("Corrected Atlas occupancy does not equal DBG1")
    evidence_sha = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    staging_bytes = len((directory / manifest["program_file"]).read_bytes())
    staging_bytes += sum(region["word_count"] * 4 for region in manifest["input_regions"])
    staging_bytes += output["word_count"] * 4  # output prefill before execution
    input_bytes = b"".join((directory / region["file"]).read_bytes()
                           for region in manifest["input_regions"])
    result = {
        "schema": "atlas.firesim.sparse_resident_proof.v1",
        "qualification_status": "output_and_roi_qualified",
        "workload_scope": "diagnostic",
        "configuration_id": f"ee290-pinned-firesim-metasim-{args.variant}",
        "memory_scenario": "firesim_ddr3",
        "memory_path_id": f"chiptop0_serialtl_chiptop1_axi_fased_ddr3_sg093_500mhz_{timing_sha[:12]}",
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "quantization_id": manifest["quantization_id"],
        "source_model_receipt_sha256": manifest["model_receipt_sha256"],
        "program_sha256": manifest["program_sha256"],
        "input_sha256": hashlib.sha256(input_bytes).hexdigest(),
        "input_hash_scope": "manifest input-region bytes concatenated in order; output sentinel separate",
        "output_sha256": output["sha256"],
        "output_prefill": {"byte": 0xCD, "bytes": output["word_count"] * 4,
                           "sha256": hashlib.sha256(bytes([0xCD]) * (output["word_count"] * 4)).hexdigest()},
        "output_validated": True,
        "output_validated_words": output["word_count"],
        "uart_transport": "ChipTop0 UART0 seven-bit-safe ASCII hex; pinned FireSim bridge drops byte bit 7",
        "target_cycles": corrected_cycles,
        "complete_workload_target_cycles": corrected_cycles,
        "instret": runs["candidate"]["instret"],
        "imem_bytes": manifest["program_imem_words"] * 4,
        "vmem_capacity_bytes": 1 << 20,
        "simulated_target_clock_hz": 500_000_000,
        "occupancy": {"bins": corrected_bins, "raw_bins": raw_bins,
                      "raw_roi_cycles": events["roi_cycles"],
                      "raw_c00_markers": events["roi_c00_markers"],
                      "boundary_correction": "exclude_one_idle_tail_C00_cycle_from_bin0",
                      "bin_bits": ["mxu0_compute_busy", "mxu1_compute_busy", "vpu_busy"],
                      "model_all_operation_busy_comparable": False},
        "engine_events": {key: value for key, value in events.items() if key.startswith(("mxu", "vpu"))},
        "engine_event_semantics": {
            "mxu0_data_busy": "RTL mxu0.io.dataBusy, ROI gated target cycles",
            "mxu1_data_busy": "RTL mxu1.io.dataBusy, ROI gated target cycles",
            "mxu0_cmd_issue": "RTL mxu0.io.cmd.valid cycles; accepted issue not proven",
            "mxu1_cmd_issue": "RTL mxu1.io.cmd.valid cycles; accepted issue not proven",
            "vpu_cmd_issue": "RTL vpu.io.cmd.valid cycles; accepted issue not proven",
            "model_mxu_busy": "npu_model any live op, including compute, weight push, activation push and pop; not directly comparable",
        },
        "host_staging": {"declared_mmio_write_bytes": staging_bytes,
                         "first_c00_sample_target_cycle": first_marker_sample,
                         "sample_period_target_cycles": 1000,
                         "includes_boot_and_elf_preload": True},
        "atlas_dma_bytes": 0,
        "atlas_dram_bytes": 0,
        "runs": runs,
        "ddr3_timing_sha256": timing_sha,
        "latency_histogram_available": False,
        "latency_histogram_reason": "Pinned FASED BaseParams.latencyHistograms=false",
        "memory_path_proof": {"model": "FASED_DDR3", "fased_bridge_present": True,
                              "traffic_reaches_bridge": True, "evidence_sha256": evidence_sha},
        "evidence_file_sha256": evidence,
        "model_prelaunch_full_vmem_hash_claimed": False,
        "ddr3_streamed_layer_latency_qualified": False,
        "full_smolvla_chunk_latency_qualified": False,
    }
    args.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
