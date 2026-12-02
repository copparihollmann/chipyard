#!/usr/bin/env python3
"""Qualify a compiler Atlas DMA load/store through the pinned FireSim DDR3 path."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def uart(path: Path) -> dict:
    payload = path.read_bytes()
    if (len(payload) != 18 or payload[:1] != b"K" or payload[-1:] != b"\n"
            or any(byte not in b"0123456789abcdef" for byte in payload[1:17])):
        raise ValueError(f"Atlas DMA host did not validate output/C01: {payload!r}")
    dbg1, instret = int(payload[1:9], 16), int(payload[9:17], 16)
    if dbg1 <= 0 or instret != 43:
        raise ValueError("Atlas DMA DBG1 or C01 is invalid")
    return {"payload_ascii": payload.decode(), "output_validated_words": 512,
            "target_cycles_dbg1": dbg1, "instret": instret}


def fased(path: Path) -> tuple[dict[str, int], list[dict[str, int]]]:
    rows = list(csv.DictReader(path.open()))
    if len(rows) < 2:
        raise ValueError("FASED DDR3 runtime samples absent")
    keys = ("totalReads", "totalReadBeats", "totalWrites", "totalWriteBeats")
    series = [{key: int(row[key]) for key in keys} for row in rows]
    if (series[-1]["totalReads"] <= 0 or series[-1]["totalReadBeats"] <= 0
            or series[-1]["totalWrites"] <= 0 or series[-1]["totalWriteBeats"] <= 0
            or any(any(b[key] < a[key] for key in keys) for a, b in zip(series, series[1:]))):
        raise ValueError("FASED DDR3 read/write counters absent or nonmonotonic")
    return series[-1], series


def autocounter(path: Path, dbg1: int, manifest: dict) -> dict:
    rows = list(csv.reader(path.open()))
    if len(rows) < 8 or rows[2][0] != "label":
        raise ValueError("Unexpected Atlas AutoCounter CSV")
    labels = [label.rsplit("_atlas_", 1)[-1] for label in rows[2]]
    names = (["roi_cycles", "roi_c00_markers"] + [f"bin_{i}" for i in range(8)]
             + ["dma_a_get32", "dma_a_put32", "dma_a_bad_size", "dma_a_bad_align",
                "dma_a_other_opcode", "dma_d_access_ack_data", "dma_d_access_ack",
                "dma_d_denied", "dma_d_corrupt", "dma_command"])
    indices = {name: labels.index(name) for name in names}
    samples = [(int(row[0]), {name: int(row[col]) for name, col in indices.items()})
               for row in rows[7:] if len(row) == len(labels)]
    if not samples or samples[-1][1]["roi_c00_markers"] != 2:
        raise ValueError("Expected exactly two compiler C00 reads")
    marker_samples = [next((cycle for cycle, values in samples
                            if values["roi_c00_markers"] >= marker), None)
                      for marker in (1, 2)]
    if any(value is None for value in marker_samples):
        raise ValueError("C00 marker transitions were not sampled")
    events = samples[-1][1]
    bins = [events[f"bin_{i}"] for i in range(8)]
    if (sum(bins) != events["roi_cycles"] or bins[0] < 1
            or events["roi_cycles"] - 1 != dbg1):
        raise ValueError("DMA probe raw ROI/bin correction differs from DBG1")
    corrected = bins.copy()
    corrected[0] -= 1
    expected_reads = manifest["dma_load_bytes"] // 32
    expected_writes = manifest["dma_store_bytes"] // 32
    if (events["dma_a_get32"] != expected_reads
            or events["dma_a_put32"] != expected_writes
            or events["dma_d_access_ack_data"] != expected_reads
            or events["dma_d_access_ack"] != expected_writes
            or events["dma_command"] != manifest["dma_instruction_count"]
            or any(events[key] for key in ("dma_a_bad_size", "dma_a_bad_align",
                                                "dma_a_other_opcode", "dma_d_denied", "dma_d_corrupt"))):
        raise ValueError("Atlas DMA A/D opcode, size, alignment, or response accounting failed")
    return {"raw_roi_cycles": events["roi_cycles"], "raw_bins": bins,
            "target_cycles_dbg1": dbg1, "occupancy_bins": corrected,
            "c00_markers": 2, "marker_target_cycle_samples": marker_samples,
            "sample_precision_target_cycles": 1000,
            "dma_event_counts": {key: events[key] for key in names if key.startswith("dma_")},
            "atlas_dma_load_request_bytes": 32 * events["dma_a_get32"],
            "atlas_dma_store_request_bytes": 32 * events["dma_a_put32"],
            "request_byte_semantics": "32-byte TileLink A beats, equal to this probe's 2KiB load/store payloads"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--host-elf", required=True, type=Path)
    parser.add_argument("--host-source", required=True, type=Path)
    parser.add_argument("--elf-input-section", required=True, type=Path)
    parser.add_argument("--elf-output-section", required=True, type=Path)
    parser.add_argument("--run-name", default="run-dma-probe-v2")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    if (manifest.get("schema") != "atlas.dma_fased_topology_probe.v1"
            or manifest.get("dram_input_cpu_address") != "0x81000800"
            or manifest.get("dram_output_cpu_address") != "0x81001000"
            or manifest.get("program_bytes") != 176
            or manifest.get("execution_status") != "two_seed_npu_model_exact"
            or manifest.get("host_elf_overlap") is not False):
        raise ValueError("DMA probe source/DRAM address contract changed")
    for field, path_field in (("program_sha256", "program"),
                              ("dram_input_sha256", "dram_input"),
                              ("dram_expected_sha256", "dram_expected"),
                              ("model_receipt_sha256", "model_receipt")):
        if sha(Path(manifest[path_field])) != manifest[field]:
            raise ValueError(f"Compiler DMA probe {field} mismatch")
    model = json.loads(Path(manifest["model_receipt"]).read_text())
    if (model.get("schema") != "atlas.dma_fased_topology_probe_model.v1"
            or model.get("program_sha256") != manifest["program_sha256"]
            or model.get("input_sha256") != manifest["dram_input_sha256"]
            or model.get("expected_sha256") != manifest["dram_expected_sha256"]
            or len(model.get("samples", [])) != 2
            or {sample.get("init_seed") for sample in model.get("samples", [])} != {317, 719}
            or any(sample.get("dbg1_cycles") != 3190 or sample.get("instret") != 43
                   or sample.get("output_sha256") != manifest["dram_expected_sha256"]
                   for sample in model["samples"])):
        raise ValueError("Independent two-seed model source/output oracle changed")
    if (sha(args.elf_input_section) != manifest["dram_input_sha256"]
            or args.elf_output_section.read_bytes() != bytes([0xA5]) * 2048):
        raise ValueError("ELF PT_LOAD input/sentinel section mismatch")
    source = args.host_source.read_text()
    if ("0x81000800u" not in source or "0x81001000u" not in source
            or "dma_output[i] != expected_output[i]" not in source):
        raise ValueError("Host source does not check the high-address DMA output")
    tmp = args.task_root / ".tmp"
    timing = tmp / "ddr3-16g-4r-500mhz.plusargs"
    timing_sha = sha(timing)
    overlay = tmp / "atlas-profile-dma-overlay.json"
    overlay_data = json.loads(overlay.read_text())
    if (len(overlay_data["event_labels"]) != 25
            or overlay_data["dma_event_semantics"]["a_beat_bytes"] != 32
            or overlay_data["firrtl_input_sha256"] != "01a11e449385d5be1f6bbf5a7e529fc085d11775d66c3c82a9d06b74ca4767a2"):
        raise ValueError("Pinned passive DMA observer is not qualified")
    header = tmp / "goldengate-dma/FireSim-generated.const.h"
    if header.read_text().count("new FASEDMemoryTimingModel(") != 1:
        raise ValueError("Exactly one FASED DDR3 bridge is required")
    run_data = {}
    evidence = {"compiler_manifest": sha(args.manifest), "host_elf": sha(args.host_elf),
                "host_source": sha(args.host_source), "elf_input_section": sha(args.elf_input_section),
                "elf_output_section": sha(args.elf_output_section),
                "dma_overlay": sha(overlay), "fased_header": sha(header),
                "ddr3_plusargs": timing_sha}
    for mode in ("candidate", "clean"):
        run = tmp / f"{args.run_name}-{mode}"
        command = (run / "command.txt").read_text()
        if str(args.host_elf) not in command and args.host_elf.name not in command:
            raise ValueError(f"{mode} simulator used the wrong host ELF")
        log = (run / "sim.log").read_text(errors="replace")
        if "Commencing simulation." not in log or "+mm_useHardwareDefaultRuntimeSettings_0" not in log:
            raise ValueError(f"{mode} FASED DDR3 did not initialize")
        for plusarg in timing.read_text().splitlines():
            if plusarg not in log:
                raise ValueError(f"{mode} missing DDR3 timing plusarg {plusarg}")
        result = uart(run / "uart0.out")
        result["fased_total"], result["fased_sample_series"] = fased(run / "memory_stats0.csv")
        result["sim_exit"] = (run / "sim.exit").read_text().strip() if (run / "sim.exit").exists() else None
        run_data[mode] = result
        for label, path in (("log", run / "sim.log"), ("command", run / "command.txt"),
                            ("uart", run / "uart0.out"), ("fased", run / "memory_stats0.csv")):
            evidence[f"{mode}_{label}"] = sha(path)
    if (run_data["candidate"]["target_cycles_dbg1"] != run_data["clean"]["target_cycles_dbg1"]
            or run_data["candidate"]["instret"] != run_data["clean"]["instret"]
            or run_data["candidate"]["output_validated_words"] != run_data["clean"]["output_validated_words"]):
        raise ValueError("Clean/profiled Atlas output or target counters differ")
    candidate_run = tmp / f"{args.run_name}-candidate"
    auto_path = candidate_run / "atlas-auto-0.csv"
    occupancy = autocounter(auto_path, run_data["candidate"]["target_cycles_dbg1"], manifest)
    evidence["autocounter"] = sha(auto_path)
    evidence_sha = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    result = {
        "schema": "atlas.firesim.dma_probe_proof.v1",
        "qualification_status": "atlas_dma_to_fased_topology_qualified",
        "workload_scope": "synthetic_topology_probe",
        "memory_scenario": "firesim_ddr3",
        "memory_path_id": f"chiptop0_serialtl_chiptop1_axi_fased_ddr3_sg093_500mhz_{timing_sha[:12]}",
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "program_sha256": manifest["program_sha256"],
        "input_sha256": manifest["dram_input_sha256"],
        "output_sha256": manifest["dram_expected_sha256"],
        "output_validated": True,
        "target_cycles": run_data["candidate"]["target_cycles_dbg1"],
        "instret": run_data["candidate"]["instret"],
        "atlas_dma_load_request_bytes": occupancy["atlas_dma_load_request_bytes"],
        "atlas_dma_store_request_bytes": occupancy["atlas_dma_store_request_bytes"],
        "atlas_dma_total_request_bytes": (occupancy["atlas_dma_load_request_bytes"]
                                          + occupancy["atlas_dma_store_request_bytes"]),
        "atlas_dma_beat_bytes": 32,
        "occupancy": occupancy,
        "runs": run_data,
        "memory_path_proof": {
            "model": "FASED_DDR3", "fased_bridge_present": True,
            "traffic_reaches_bridge": True, "evidence_sha256": evidence_sha,
            "attribution": "accepted Atlas DMA A/D in C00 ROI; unique pinned SerialTL-to-FASED path; FASED whole-run reads/writes and exact DDR3 output",
            "fased_transactions_exactly_co_gated_to_roi": False,
        },
        "ddr3_timing_sha256": timing_sha,
        "simulated_target_clock_hz": 500_000_000,
        "model_direct_axi_dbg1_cycles": model["samples"][0]["dbg1_cycles"],
        "model_direct_axi_cycles_comparable": False,
        "source_compiler_pass": manifest["compiler_pass"],
        "source_virtual_sha256": manifest["source_virtual_sha256"],
        "evidence_file_sha256": evidence,
    }
    args.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
