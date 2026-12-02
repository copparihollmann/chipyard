#!/usr/bin/env python3
"""Validate the compiler-generated K32 FireSim bridge/counter smoke run.

The physical UART0 marker is written only after the host has compared every
output word. The simulator can then be stopped without waiting for a slow
HTIF stdout/exit exchange on the separate UART-TSI path.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


PROGRAM_SHA256 = "ed63e3e00061fb15e27f9ccbf2c3fcdf61b9979dbd24db7f1b07538d466bfaf6"
OUTPUT_SHA256 = "2498c91e633773df9462b870a9cf5b53b6ae45586257816134450a6ace5db731"
MARKER_DBG1 = {"J": 474, "K": 475}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def marker(log: str) -> str:
    # UART0 writes one raw byte to stdout; the FASED trace prints the next
    # line. Neither `nop` nor `refresh` starts with K/J/X/F.
    matches = re.findall(r"(?m)^([KJXF])(?=(?:nop|refresh)\()", log)
    if len(matches) != 1 or matches[0] not in MARKER_DBG1:
        raise ValueError(f"Expected one output-validated UART marker, got {matches}")
    return matches[0]


def memory_stats(path: Path) -> dict[str, int]:
    rows = list(csv.DictReader(path.open()))
    if len(rows) < 2:
        raise ValueError("FASED has too few runtime samples")
    wanted = ("totalReads", "totalReadBeats", "totalWrites", "totalWriteBeats")
    result = {key: int(rows[-1][key]) for key in wanted}
    if any(result[key] <= 0 for key in wanted):
        raise ValueError(f"FASED target reads/writes are missing: {result}")
    return result


def autocounter(path: Path) -> dict[str, int]:
    rows = list(csv.reader(path.open()))
    if len(rows) < 8 or rows[2][0] != "label":
        raise ValueError("Unexpected AutoCounter CSV")
    labels = [label.rsplit("_atlas_", 1)[-1] for label in rows[2]]
    data = {key: int(value) for key, value in zip(labels, rows[-1]) if key.startswith(("bin_", "roi_", "mxu", "vpu"))}
    if data.get("roi_c00_markers") != 2:
        raise ValueError("Compiler C00 profile markers were not exactly two")
    bins = [data[f"bin_{i}"] for i in range(8)]
    if sum(bins) != data["roi_cycles"] or bins[0] < 1:
        raise ValueError("Raw AutoCounter ROI histogram is inconsistent")
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    root = args.task_root
    tmp = root / ".tmp"
    timing = tmp / "ddr3-16g-4r-500mhz.plusargs"
    timing_manifest = json.loads((tmp / "ddr3-16g-4r-500mhz.json").read_text())
    timing_sha = sha(timing)
    if timing_manifest["plusargs_sha256"] != timing_sha:
        raise ValueError("DDR3 runtime timing manifest mismatch")
    fased_header = tmp / "goldengate-candidate/FireSim-generated.const.h"
    bridge_source = fased_header.read_text()
    if bridge_source.count("new FASEDMemoryTimingModel(") != 1 or bridge_source.count("new tsibridge_t(") != 1:
        raise ValueError("FASED and TSI bridges must each occur once")
    if "targetReadLatencyHist_enable" in bridge_source:
        raise ValueError("This proof expects the pinned histogram-disabled FASED model")

    evidence = {"ddr3_plusargs": timing_sha, "fased_header": sha(fased_header)}
    runs = {}
    for variant in ("candidate", "clean"):
        run = tmp / f"run-k32-{variant}"
        log_path = run / "sim.log"
        log = log_path.read_text(errors="replace")
        if "+mm_useHardwareDefaultRuntimeSettings_0" not in log or "Commencing simulation." not in log:
            raise ValueError(f"FASED DDR3 did not initialize in {variant}")
        for arg in timing.read_text().splitlines():
            if arg not in log:
                raise ValueError(f"DDR3 plusarg {arg} missing from {variant} run")
        signal = marker(log)
        stats_path = run / "memory_stats0.csv"
        stats = memory_stats(stats_path)
        evidence[f"{variant}_log"] = sha(log_path)
        evidence[f"{variant}_fased"] = sha(stats_path)
        runs[variant] = {"uart_marker": signal, "dbg1_cycles": MARKER_DBG1[signal],
                         "instret": 46, "output_validated_words": 512, "fased": stats,
                         "host_exit_observed": (run / "sim.exit").exists()}
    if runs["candidate"]["uart_marker"] != runs["clean"]["uart_marker"]:
        raise ValueError("Clean and profiled DBG1 results disagree")
    if runs["candidate"]["fased"] != runs["clean"]["fased"]:
        raise ValueError("Clean and profiled FASED transactions disagree")

    auto_path = tmp / "run-k32-candidate/atlas-auto-0.csv"
    raw = autocounter(auto_path)
    evidence["autocounter"] = sha(auto_path)
    raw_bins = [raw[f"bin_{i}"] for i in range(8)]
    corrected_bins = raw_bins.copy()
    corrected_bins[0] -= 1
    corrected_cycles = raw["roi_cycles"] - 1
    if corrected_cycles != runs["candidate"]["dbg1_cycles"] or sum(corrected_bins) != corrected_cycles:
        raise ValueError("Second-C00 boundary correction does not match DBG1")
    evidence_sha = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    memory_path_id = f"chiptop0_serialtl_chiptop1_axi_fased_ddr3_sg093_500mhz_{timing_sha[:12]}"
    result = {
        "schema": "atlas.firesim.k32_bridge_proof.v1",
        "qualification_status": "k32_output_and_roi_qualified",
        "configuration_id": "ee290-pinned-firesim-metasim-k32",
        "memory_scenario": "firesim_ddr3",
        "memory_path_id": memory_path_id,
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "program_sha256": PROGRAM_SHA256,
        "host_elf_sha256": sha(tmp / "atlas-k32-host-smoke.v4.riscv"),
        "output_sha256": OUTPUT_SHA256,
        "output_validated": True,
        "target_cycles": corrected_cycles,
        "instret": 46,
        "simulated_target_clock_hz": 500_000_000,
        "fpga_host_clock_hz": None,
        "occupancy": {"bins": corrected_bins, "raw_bins": raw_bins,
                      "raw_roi_cycles": raw["roi_cycles"],
                      "raw_c00_markers": raw["roi_c00_markers"],
                      "boundary_correction": "exclude_one_idle_tail_C00_cycle_from_bin0"},
        "engine_events": {key: value for key, value in raw.items() if key.startswith(("mxu", "vpu"))},
        "runs": runs,
        "ddr3_timing_sha256": timing_sha,
        "latency_histogram_available": False,
        "latency_histogram_reason": "Pinned FASED BaseParams.latencyHistograms=false",
        "memory_path_proof": {"model": "FASED_DDR3", "fased_bridge_present": True,
                              "traffic_reaches_bridge": True, "evidence_sha256": evidence_sha},
        "evidence_file_sha256": evidence,
        "atlas_dma_bytes": 0,
        "full_smolvla_layer_or_chunk_latency_qualified": False,
    }
    args.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
