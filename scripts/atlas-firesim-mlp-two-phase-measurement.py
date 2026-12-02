#!/usr/bin/env python3
"""Adapt qualified connected-MLP FireSim phases to the shared diagnostic schema."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


MODEL_REVISION = "lerobot/smolvla_base@c83c3163b8ca9b7e67c509fffd9121e66cb96205"
STAGE_ID = "expert.0.mlp.connected_prefix2"


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def output(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--proof", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args()
    manifest, proof = json.loads(args.manifest.read_text()), json.loads(args.proof.read_text())
    if (manifest.get("schema") != "merlin.smolvla_quantized_chain_mlp_sparse_loader.v1"
            or proof.get("schema") != "atlas.firesim.mlp_two_phase_proof.v1"
            or proof.get("qualification_status") != "output_and_roi_qualified"
            or proof.get("initial_state_mode") != "sparse-only"
            or proof.get("background_qualification") is None
            or proof.get("evidence_file_sha256", {}).get("compiler_manifest") != file_sha(args.manifest)
            or proof.get("quantization_id") != manifest.get("quantization_id")
            or len(proof.get("phases", [])) != 2):
        raise ValueError("Unqualified sparse connected-MLP FireSim proof")
    source_phases = manifest["phases"][:2]
    if [phase["phase"] for phase in source_phases] != ["prepack_m0_activation", "producer_m0_k00"]:
        raise ValueError("Unexpected connected-MLP phases")
    if source_phases[1]["writes"]:
        raise ValueError("Producer phase has undeclared new input writes")
    writes = [{"label": item["label"], "physical_address": item["physical_address"],
               "bytes": item["bytes"], "sha256": item["sha256"]}
              for item in source_phases[0]["writes"]]
    if not writes or sum(item["bytes"] for item in writes) != 254_976:
        raise ValueError("Source sparse write set changed")
    out_dir = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    workload = {
        "schema": "atlas.smolvla.workload.v1", "model_revision": MODEL_REVISION,
        "quantization_id": manifest["quantization_id"], "workload_scope": "diagnostic",
        "source_abi_sha256": manifest["source_abi_sha256"],
        "source_fixture_sha256": manifest["source_fixture_sha256"],
        "diagnostic_kind": "connected_source_prefix; two of the complete MLP's phases",
        "stages": [{"id": STAGE_ID, "invocations": 1,
                    "phases": [phase["phase"] for phase in source_phases]}],
    }
    output(out_dir / "workload.json", workload)
    preface = {"schema": "atlas.sparse_phase_input.v1", "source_abi_sha256": manifest["source_abi_sha256"],
               "initial_state_mode": "sparse-only", "writes": writes}
    for index, (source, measured) in enumerate(zip(source_phases, proof["phases"])):
        if (measured["phase"] != source["phase"]
                or measured["program_sha256"] != source["program_sha256"]
                or measured["output_sha256"] != source["expected_output"]["sha256"]
                or measured["target_cycles"] != source["target_cycles_dbg1_model"]
                or measured["instret"] != source["instret_model"]
                or measured["output_validated_words"] != source["expected_output"]["bytes"] // 4
                or sum(measured["occupancy_bins"]) != measured["target_cycles"]):
            raise ValueError(f"Phase{index} program/output/counter/bin mismatch")
        phase_input = dict(preface)
        if index == 1:
            phase_input["validated_prior_cache_output"] = {
                "physical_address": source_phases[0]["expected_output"]["physical_address"],
                "bytes": source_phases[0]["expected_output"]["bytes"],
                "sha256": source_phases[0]["expected_output"]["sha256"],
            }
        high_water = max([item["physical_address"] + item["bytes"] for item in writes]
                         + [phase["expected_output"]["physical_address"] + phase["expected_output"]["bytes"]
                            for phase in source_phases[:index + 1]])
        if high_water > 1 << 20 or source["program_bytes"] > 1 << 16:
            raise ValueError("Diagnostic exceeds bringup memory limits")
        transfers = {name: {"bytes": 0, "seconds": 0.0}
                     for name in ("initial_state", "activation_in", "weights_in", "imem_in", "unclassified_input")}
        if index == 0:
            for item in writes:
                category = ("activation_in" if item["label"] == "activation_bf16" else
                            "weights_in" if item["label"].endswith("weights_fp8") else "initial_state")
                transfers[category]["bytes"] += item["bytes"]
        transfers["imem_in"]["bytes"] = source["program_bytes"]
        receipt = {
            "schema": "atlas.smolvla.measurement.v1", "model_revision": MODEL_REVISION,
            "quantization_id": manifest["quantization_id"], "workload_scope": "diagnostic",
            "stage_id": STAGE_ID, "invocation": 0, "phase_id": source["phase"],
            "backend": "firesim", "memory_scenario": "firesim_ddr3",
            "configuration_id": proof["configuration_id"],
            "memory_path_id": proof["memory_path_id"],
            "window_id": "atlas.dbg1_c00_delta32.v1",
            "program_sha256": source["program_sha256"],
            "input_sha256": digest(phase_input),
            "input_hash_scope": ("canonical declared sparse write addresses/bytes/SHA256"
                                 + (" plus validated phase0 cache output" if index == 1 else "")
                                 + "; omitted VMEM bytes unclaimed"),
            "output_sha256": source["expected_output"]["sha256"],
            "output_validated": True,
            "target_cycles": measured["target_cycles"], "instret": measured["instret"],
            "vmem_high_water_bytes": high_water, "imem_bytes": source["program_bytes"],
            "dram_bytes": 0, "dma_bytes": 0,
            "dram_dma_bytes_scope": "Atlas kernel direct traffic in DBG1 ROI",
            "occupancy": {"bins": measured["occupancy_bins"],
                          "bin_bits": proof["engine_event_semantics"]["occupancy_bin_bits"],
                          "model_all_operation_busy_comparable": False},
            "raw_autocounter": {"roi_cycles": measured["raw_roi_cycles"],
                                "bins": measured["raw_bins"],
                                "idle_tail_bin0_correction": 1},
            "engine_events": measured["engine_events"],
            "transfers": transfers, "transfer_timing_qualified": False,
            "host_staging": {
                "phase_declared_mmio_write_bytes": sum(item["bytes"] for item in writes) + source["program_bytes"]
                if index == 0 else source["program_bytes"],
                "two_phase_declared_mmio_write_bytes": proof["host_staging_declared_mmio_write_bytes"],
                "initial_vmem_staging_rocket_mcycle_candidate": proof["runs"]["candidate"].get("host_staging_rocket_mcycle")
                if index == 0 else None,
                "initial_vmem_staging_rocket_mcycle_clean": proof["runs"]["clean"].get("host_staging_rocket_mcycle")
                if index == 0 else None,
                "interphase_gap_cycles_sampled": proof["roi_sampling"]["interphase_gap_cycles_sampled"]
                if index == 1 else None,
                "sample_precision_target_cycles": proof["roi_sampling"]["host_time_precision_target_cycles"],
                "initial_vmem_staging_excludes_imem_upload": True,
                "interphase_gap_includes_output_readback": True if index == 1 else None,
                "not_board_transfer_or_inference_time": True,
            },
            "fased_transactions": {mode: proof["runs"][mode]["fased"]
                                   for mode in ("candidate", "clean")},
            "memory_path_proof": proof["memory_path_proof"],
            "simulated_target_clock_hz": proof["simulated_target_clock_hz"],
            "fpga_host_clock_hz": None,
            "ddr3_timing_sha256": proof["ddr3_timing_sha256"],
            "background_invariance_receipt_sha256": proof["background_invariance_receipt_sha256"],
            "background_invariance_scope": proof["background_qualification"]["limitation"],
            "source_abi_sha256": manifest["source_abi_sha256"],
            "source_fixture_sha256": manifest["source_fixture_sha256"],
            "source_proof_sha256": file_sha(args.proof),
            "ddr3_streamed_layer_latency_qualified": False,
            "full_smolvla_chunk_latency_qualified": False,
        }
        output(out_dir / f"{source['phase']}.json", receipt)


if __name__ == "__main__":
    main()
