#!/usr/bin/env python3
"""Qualify two compiler MLP phases and isolate each FireSim Atlas ROI."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_uart(path: Path, phases: list[dict], host_stage_counter: bool) -> dict:
    length = 50 if host_stage_counter else 34
    payload = path.read_bytes()[:length]
    if (len(payload) != length or payload[:1] != b"K" or payload[-1:] != b"\n"
            or any(byte not in b"0123456789abcdef" for byte in payload[1:-1])):
        raise ValueError(f"MLP host output/counter gate failed: {payload!r}")
    numbers = [int(payload[1 + 8 * i : 9 + 8 * i], 16) for i in range(4)]
    for i, phase in enumerate(phases):
        if numbers[2 * i] != phase["target_cycles_dbg1_model"]:
            raise ValueError(f"Phase{i} DBG1 differs from model")
        if numbers[2 * i + 1] != phase["instret_model"]:
            raise ValueError(f"Phase{i} INSTRET differs from model")
    result = {"uart_payload_ascii": payload.decode(), "output_validated": True,
              "phase0_dbg1": numbers[0], "phase0_instret": numbers[1],
              "phase1_dbg1": numbers[2], "phase1_instret": numbers[3]}
    if host_stage_counter:
        result["host_staging_rocket_mcycle"] = ((int(payload[33:41], 16) << 32)
                                                 | int(payload[41:49], 16))
    return result


def fased_stats(path: Path) -> dict[str, int]:
    rows = list(csv.DictReader(path.open()))
    if len(rows) < 2:
        raise ValueError("FASED DDR3 runtime samples absent")
    keys = ("totalReads", "totalReadBeats", "totalWrites", "totalWriteBeats")
    values = {key: int(rows[-1][key]) for key in keys}
    if (values["totalReads"] <= 0 or values["totalReadBeats"] <= 0
            or values["totalWrites"] < 0 or values["totalWriteBeats"] < 0
            or (values["totalWrites"] == 0) != (values["totalWriteBeats"] == 0)):
        raise ValueError(f"FASED DDR3 runtime traffic inconsistent: {values}")
    return values


def auto_phases(path: Path, phases: list[dict]) -> tuple[list[dict], dict]:
    rows = list(csv.reader(path.open()))
    if len(rows) < 8 or rows[2][0] != "label":
        raise ValueError("Unexpected AutoCounter CSV")
    labels = [label.rsplit("_atlas_", 1)[-1] for label in rows[2]]
    names = ["roi_cycles", "roi_c00_markers"] + [f"bin_{i}" for i in range(8)]
    names += ["mxu0_data_busy", "mxu1_data_busy", "mxu0_cmd_issue", "mxu1_cmd_issue", "vpu_cmd_issue"]
    indices = {name: labels.index(name) for name in names}
    samples = []
    for row in rows[7:]:
        if len(row) == len(labels):
            samples.append({"target_cycle_sample": int(row[0]),
                            **{name: int(row[col]) for name, col in indices.items()}})
    if not samples or samples[-1]["roi_c00_markers"] != 4:
        raise ValueError("Expected four compiler C00 reads across two phases")
    marker_samples = [next((sample["target_cycle_sample"] for sample in samples
                            if sample["roi_c00_markers"] >= marker), None)
                      for marker in range(1, 5)]
    if any(value is None for value in marker_samples):
        raise ValueError("Missing sampled C00 marker transition")
    plateau = [sample for sample in samples if sample["roi_c00_markers"] == 2]
    if not plateau or not any(sample["roi_c00_markers"] == 3 for sample in samples):
        raise ValueError("No sampled host gap separating the two Atlas ROIs")
    first, final = plateau[-1], samples[-1]
    if (first["roi_c00_markers"], final["roi_c00_markers"]) != (2, 4):
        raise ValueError("C00 marker snapshots are inconsistent")
    counters = [first, {key: final[key] - first[key] for key in indices}]
    result = []
    for i, (phase, event) in enumerate(zip(phases, counters)):
        raw_bins = [event[f"bin_{bin_id}"] for bin_id in range(8)]
        raw_cycles = event["roi_cycles"]
        if any(value < 0 for value in event.values()) or sum(raw_bins) != raw_cycles or raw_bins[0] < 1:
            raise ValueError(f"Phase{i} raw bins are inconsistent")
        corrected = raw_bins.copy()
        corrected[0] -= 1
        if raw_cycles - 1 != phase["target_cycles_dbg1_model"] or sum(corrected) != raw_cycles - 1:
            raise ValueError(f"Phase{i} corrected bins do not match DBG1")
        result.append({"phase": phase["phase"], "raw_roi_cycles": raw_cycles,
                       "raw_bins": raw_bins, "target_cycles": raw_cycles - 1,
                       "occupancy_bins": corrected,
                       "engine_events": {key: event[key] for key in names if key.startswith(("mxu", "vpu"))}})
    return result, {"first_plateau_target_cycle_sample": first["target_cycle_sample"],
                    "final_target_cycle_sample": final["target_cycle_sample"],
                    "marker_transition_target_cycle_samples": marker_samples,
                    "host_preface_to_phase0_start_cycles_sampled": marker_samples[0],
                    "interphase_gap_cycles_sampled": marker_samples[2] - marker_samples[1],
                    "host_time_precision_target_cycles": 1000,
                    "first_cumulative_marker_count": 2,
                    "final_cumulative_marker_count": 4,
                    "first_cumulative_raw_roi_cycles": first["roi_cycles"],
                    "final_cumulative_raw_roi_cycles": final["roi_cycles"],
                    "sample_period_target_cycles": 1000}


def validate_package(manifest_path: Path) -> tuple[dict, list[dict], int]:
    root = manifest_path.parent
    manifest = json.loads(manifest_path.read_text())
    if (manifest.get("schema") != "merlin.smolvla_quantized_chain_mlp_sparse_loader.v1"
            or manifest.get("initial_vmem_fill_byte") != 0
            or manifest.get("vmem_capacity_bytes") != 1 << 20
            or manifest.get("imem_capacity_bytes") != 1 << 16
            or manifest.get("requires_dram") is not False
            or manifest.get("dma_instruction_count") != 0):
        raise ValueError("Unsupported compiler sparse MLP contract")
    model_receipt = root / "sparse_zero_model_receipt.json"
    if sha(model_receipt) != manifest["model_receipt_sha256"]:
        raise ValueError("Independent sparse-zero model receipt hash changed")
    phases = manifest["phases"][:2]
    if [p["phase"] for p in phases] != ["prepack_m0_activation", "producer_m0_k00"]:
        raise ValueError("Expected first two connected MLP phases")
    if phases[1]["writes"]:
        raise ValueError("Producer0 must consume prepack output without intervening writes")
    state = bytearray(1 << 20)
    staged_bytes = 1 << 20
    for region in phases[0]["writes"]:
        data = (root / region["file"]).read_bytes()
        if len(data) != region["bytes"] or hashlib.sha256(data).hexdigest() != region["sha256"]:
            raise ValueError(f"Write blob mismatch: {region['file']}")
        addr = region["physical_address"]
        if addr % 4 or len(data) % 4 or addr < 0 or addr + len(data) > 1 << 20:
            raise ValueError("VMEM sparse write out of bounds")
        state[addr : addr + len(data)] = data
        staged_bytes += len(data)
    if hashlib.sha256(state).hexdigest() != phases[0]["prelaunch_full_vmem_sha256"]:
        raise ValueError("Phase0 prelaunch sparse-state reconstruction mismatch")
    for i, phase in enumerate(phases):
        program = (root / phase["program"]).read_bytes()
        if (len(program) != phase["program_bytes"] or len(program) > 1 << 16
                or hashlib.sha256(program).hexdigest() != phase["program_sha256"]):
            raise ValueError(f"Phase{i} compiler program mismatch")
        staged_bytes += len(program)
        output = phase["expected_output"]
        data = (root / output["file"]).read_bytes()
        if len(data) != output["bytes"] or hashlib.sha256(data).hexdigest() != output["sha256"]:
            raise ValueError(f"Phase{i} output oracle mismatch")
        if i == 0:
            addr = output["physical_address"]
            state[addr : addr + len(data)] = data
            if (hashlib.sha256(state).hexdigest() != phase["postlaunch_full_vmem_sha256"]
                    or phase["postlaunch_full_vmem_sha256"] != phases[1]["prelaunch_full_vmem_sha256"]):
                raise ValueError("Phase0 output does not reconstruct phase1 source state")
    return manifest, phases, staged_bytes


def validate_background_receipt(path: Path, manifest_path: Path, phases: list[dict]) -> dict:
    receipt = json.loads(path.read_text())
    if (receipt.get("schema") != "merlin.smolvla_quantized_chain_mlp_sparse_background_invariance.v1"
            or receipt.get("manifest_sha256") != sha(manifest_path)
            or receipt.get("scope") != "two_phase_sparse_upload_only"
            or set(receipt.get("background_patterns", [])) != {"0x5a", "prng_812"}):
        raise ValueError("Sparse-background proof does not bind the compiler manifest")
    seen = set()
    for run in receipt.get("runs", []):
        pair = (run.get("pattern"), run.get("model_init_seed"))
        if pair in seen or len(run.get("phases", [])) != len(phases):
            raise ValueError("Sparse-background model run duplicated or incomplete")
        seen.add(pair)
        for actual, expected in zip(run["phases"], phases):
            if (actual.get("phase") != expected["phase"]
                    or actual.get("program_sha256") != expected["program_sha256"]
                    or actual.get("output_sha256") != expected["expected_output"]["sha256"]
                    or actual.get("target_cycles_dbg1_model") != expected["target_cycles_dbg1_model"]
                    or actual.get("instret_model") != expected["instret_model"]):
                raise ValueError("Sparse-background model outputs or counters changed")
    if seen != {(pattern, seed) for pattern in ("0x5a", "prng_812") for seed in (317, 719)}:
        raise ValueError("Sparse-background model proof lacks two patterns and two seeds")
    return {"patterns": receipt["background_patterns"], "model_seeds": [317, 719],
            "scope": receipt["scope"],
            "limitation": "Empirical invariance only; no dynamic VMEM read trace or arbitrary-background proof"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", required=True, type=Path)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--run-name", default="run-mlp-two-phase")
    parser.add_argument("--variant", default="interleaved", choices=("interleaved", "prefetch"))
    parser.add_argument("--initial-state-mode", default="full-zero", choices=("full-zero", "sparse-only"))
    parser.add_argument("--background-invariance-receipt", type=Path)
    parser.add_argument("--host-elf", type=Path)
    parser.add_argument("--host-source", type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-z0-9-]+", args.run_name):
        raise ValueError("Unsafe metasim run name")
    manifest, phases, staged_bytes = validate_package(args.manifest)
    tmp = args.task_root / ".tmp"
    timing_path = tmp / "ddr3-16g-4r-500mhz.plusargs"
    timing_sha = sha(timing_path)
    timing_manifest = json.loads((tmp / "ddr3-16g-4r-500mhz.json").read_text())
    if timing_manifest["plusargs_sha256"] != timing_sha:
        raise ValueError("DDR3 timing parameters changed")
    header = tmp / "goldengate-candidate/FireSim-generated.const.h"
    if header.read_text().count("new FASEDMemoryTimingModel(") != 1:
        raise ValueError("Expected one FASED DDR3 bridge")
    evidence = {"compiler_manifest": sha(args.manifest),
                "model_receipt": manifest["model_receipt_sha256"],
                "fased_header": sha(header), "ddr3_plusargs": timing_sha}
    k32_path = tmp / "k32-qualified-proof.json"
    k32 = json.loads(k32_path.read_text())
    if (k32.get("qualification_status") != "k32_output_and_roi_qualified"
            or k32.get("ddr3_timing_sha256") != timing_sha
            or k32.get("memory_path_proof", {}).get("traffic_reaches_bridge") is not True
            or any(k32["runs"][mode]["fased"]["totalWrites"] <= 0
                   for mode in ("candidate", "clean"))):
        raise ValueError("K32 DDR3 read/write path proof is missing")
    evidence["k32_ddr3_read_write_proof"] = sha(k32_path)
    host_elf = args.host_elf or tmp / "mlp-two-phase-host.riscv"
    host_source = args.host_source or tmp / "mlp-two-phase-host.c"
    source_text = host_source.read_text()
    zero_fill_loop = "for (unsigned i = 0; i < (1u << 18); ++i) wr(VMEM_BASE + 4*i, 0);"
    source_is_full_zero = zero_fill_loop in source_text and "ATLAS_INIT_SPARSE_ONLY" not in source_text
    source_is_sparse_only = "ATLAS_INIT_SPARSE_ONLY" in source_text and zero_fill_loop not in source_text
    if not (source_is_full_zero if args.initial_state_mode == "full-zero" else source_is_sparse_only):
        raise ValueError("Host VMEM initialization mode mismatch")
    if args.initial_state_mode == "sparse-only":
        if args.background_invariance_receipt is None:
            raise ValueError("Sparse-only run requires arbitrary-background model proof")
        background_qualification = validate_background_receipt(
            args.background_invariance_receipt, args.manifest, phases)
        evidence["background_invariance_receipt"] = sha(args.background_invariance_receipt)
        staged_bytes -= 1 << 20
    elif args.background_invariance_receipt is not None:
        raise ValueError("Background invariance receipt belongs only to sparse-only mode")
    else:
        background_qualification = None
    evidence["host_elf"] = sha(host_elf)
    evidence["host_source"] = sha(host_source)
    runs = {}
    for mode in ("candidate", "clean"):
        run = tmp / f"{args.run_name}-{mode}"
        command_path = run / "command.txt"
        if str(host_elf) not in command_path.read_text():
            raise ValueError(f"Unexpected host ELF in {mode} simulator command")
        log_path = run / "sim.log"
        log = log_path.read_text(errors="replace")
        if "+mm_useHardwareDefaultRuntimeSettings_0" not in log or "Commencing simulation." not in log:
            raise ValueError(f"FASED DDR3 did not initialize in {mode}")
        for plusarg in timing_path.read_text().splitlines():
            if plusarg not in log:
                raise ValueError(f"DDR3 plusarg missing in {mode}: {plusarg}")
        uart_path, fased_path = run / "uart0.out", run / "memory_stats0.csv"
        item = read_uart(uart_path, phases, "HOST_STAGE_CYCLE_V1" in source_text)
        item["fased"] = fased_stats(fased_path)
        item["host_exit_observed"] = (run / "sim.exit").exists()
        runs[mode] = item
        evidence[f"{mode}_log"] = sha(log_path)
        evidence[f"{mode}_command"] = sha(command_path)
        evidence[f"{mode}_uart"] = sha(uart_path)
        evidence[f"{mode}_fased"] = sha(fased_path)
    comparable_runs = [{key: value for key, value in runs[mode].items()
                        if key not in ("host_exit_observed", "host_staging_rocket_mcycle",
                                       "uart_payload_ascii", "fased")}
                       for mode in ("candidate", "clean")]
    if comparable_runs[0] != comparable_runs[1]:
        raise ValueError("Clean/profiled output or Atlas counters differ")
    auto_path = tmp / f"{args.run_name}-candidate/atlas-auto-0.csv"
    measured_phases, roi_sampling = auto_phases(auto_path, phases)
    evidence["autocounter"] = sha(auto_path)
    for i, phase in enumerate(phases):
        measured_phases[i].update({
            "program_sha256": phase["program_sha256"],
            "output_sha256": phase["expected_output"]["sha256"],
            "output_validated_words": phase["expected_output"]["bytes"] // 4,
            "instret": runs["candidate"][f"phase{i}_instret"],
        })
    evidence_sha = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    result = {
        "schema": "atlas.firesim.mlp_two_phase_proof.v1",
        "qualification_status": "output_and_roi_qualified",
        "workload_scope": "diagnostic",
        "configuration_id": f"ee290-pinned-firesim-metasim-mlp-prefix2-{args.variant}-{args.initial_state_mode}",
        "memory_scenario": "firesim_ddr3",
        "memory_path_id": f"chiptop0_serialtl_chiptop1_axi_fased_ddr3_sg093_500mhz_{timing_sha[:12]}",
        "window_id": "atlas.dbg1_c00_delta32.v1_per_phase",
        "quantization_id": manifest["quantization_id"],
        "source_abi_sha256": manifest["source_abi_sha256"],
        "source_model_receipt_sha256": manifest["model_receipt_sha256"],
        "host_elf_sha256": evidence["host_elf"],
        "input_hash_scope": ("zero-filled 1MiB VMEM plus phase0 sparse writes; modeled state only, no on-target full-memory readback"
                             if args.initial_state_mode == "full-zero" else
                             "declared phase0 sparse writes only; omitted VMEM bytes unclaimed and checked for model output invariance"),
        "initial_state_mode": args.initial_state_mode,
        "model_prelaunch_full_vmem_sha256": (phases[0]["prelaunch_full_vmem_sha256"]
                                             if args.initial_state_mode == "full-zero" else None),
        "background_invariance_receipt_sha256": evidence.get("background_invariance_receipt"),
        "background_qualification": background_qualification,
        "full_prelaunch_vmem_hash_verified_on_host": False,
        "phases": measured_phases,
        "roi_sampling": roi_sampling,
        "runs": runs,
        "host_staging_declared_mmio_write_bytes": staged_bytes,
        "host_staging_rocket_mcycle": runs["candidate"].get("host_staging_rocket_mcycle"),
        "clean_profiled_host_staging_mcycle_equal": (runs["candidate"].get("host_staging_rocket_mcycle")
                                                     == runs["clean"].get("host_staging_rocket_mcycle")),
        "clean_profiled_whole_host_fased_counts_equal": runs["candidate"]["fased"] == runs["clean"]["fased"],
        "host_staging_cycle_scope": ("Rocket mcycle from after initial Atlas status check to completion of VMEM staging; excludes Atlas kernel windows"
                                     if "HOST_STAGE_CYCLE_V1" in source_text else None),
        "atlas_dram_bytes": 0, "atlas_dma_bytes": 0,
        "host_staging_latency_qualified": False,
        "mlp_runtime_fased_traffic": {
            "target_reads_observed": runs["candidate"]["fased"]["totalReads"] > 0,
            "target_writes_observed": runs["candidate"]["fased"]["totalWrites"] > 0,
            "target_read_beats": runs["candidate"]["fased"]["totalReadBeats"],
            "target_write_beats": runs["candidate"]["fased"]["totalWriteBeats"],
            "scope": "whole host program, including ELF fetch and sparse Atlas staging; no per-operation attribution",
        },
        "simulated_target_clock_hz": 500_000_000,
        "ddr3_timing_sha256": timing_sha,
        "latency_histogram_available": False,
        "latency_histogram_reason": "Pinned FASED BaseParams.latencyHistograms=false",
        "memory_path_proof": {"model": "FASED_DDR3", "fased_bridge_present": True,
                              "traffic_reaches_bridge": True, "evidence_sha256": evidence_sha,
                              "read_write_topology_reference": "qualified K32 proof; distinct workload",
                              "mlp_host_runtime_reads": True,
                              "mlp_host_runtime_writes": runs["candidate"]["fased"]["totalWrites"] > 0},
        "evidence_file_sha256": evidence,
        "engine_event_semantics": {
            "occupancy_bin_bits": ["mxu0_compute_busy", "mxu1_compute_busy", "vpu_busy"],
            "mxu_data_busy": "RTL pushBusy || popBusy, distinct from computeBusy",
            "cmd_issue_raw_name": "RTL io.cmd.valid cycles; accepted issue not proven",
            "model_mxu_busy": "any live model op, not directly comparable to RTL computeBusy",
        },
        "ddr3_streamed_layer_latency_qualified": False,
        "full_smolvla_chunk_latency_qualified": False,
    }
    args.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
