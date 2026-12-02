#!/usr/bin/env python3
"""Adapt a qualified sparse FireSim proof to the shared diagnostic receipt.

Atlas work in this resident kernel has no direct DRAM or DMA traffic inside
the DBG1 window. Host DDR3 staging and FASED traffic remain separate evidence.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--proof", required=True, type=Path)
    parser.add_argument("--sparse-manifest", required=True, type=Path)
    parser.add_argument("--workload", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    proof = json.loads(args.proof.read_text())
    manifest = json.loads(args.sparse_manifest.read_text())
    workload = json.loads(args.workload.read_text())
    if (proof.get("schema") != "atlas.firesim.sparse_resident_proof.v1"
            or proof.get("qualification_status") != "output_and_roi_qualified"
            or proof.get("output_validated") is not True):
        raise ValueError("FireSim sparse proof is unqualified")
    if (workload.get("workload_scope") != "diagnostic"
            or workload.get("source_paper_ready") is not False
            or workload.get("source_input_kind") != "synthetic_random"
            or workload.get("source_contract_sha256") != "1ce9c8c732c3d48ec27dd5a362461cf4fe8695c71e9ff08d43585f57668cf33b"
            or workload.get("model_revision") != "lerobot/smolvla_base@c83c3163b8ca9b7e67c509fffd9121e66cb96205"):
        raise ValueError("Only the pinned synthetic diagnostic workload is supported")
    if workload.get("stages") != [{"id": "expert.0.mlp.gate_n128_quantized_chain",
                                    "invocations": 1, "phases": ["gate_n128"]}]:
        raise ValueError("Unexpected diagnostic stage manifest")
    if (proof["quantization_id"] != manifest["quantization_id"]
            or proof["quantization_id"] != workload["quantization_id"]
            or proof["program_sha256"] != manifest["program_sha256"]
            or proof["output_sha256"] != manifest["expected_output_region"]["sha256"]):
        raise ValueError("Sparse proof and pinned source do not match")
    if proof["source_model_receipt_sha256"] != manifest["model_receipt_sha256"]:
        raise ValueError("Model receipt hash mismatch")
    if proof["output_validated_words"] != manifest["expected_output_region"]["word_count"]:
        raise ValueError("Not every declared output word was checked")
    if proof["memory_scenario"] != "firesim_ddr3" or proof["window_id"] != "atlas.dbg1_c00_delta32.v1":
        raise ValueError("FireSim DDR3/DBG1 window was not qualified")
    if proof["atlas_dma_bytes"] != 0 or proof["atlas_dram_bytes"] != 0:
        raise ValueError("Sparse resident kernel performed direct Atlas DRAM/DMA")
    if proof["occupancy"]["model_all_operation_busy_comparable"] is not False:
        raise ValueError("MXU computeBusy semantics were not disclosed")
    if proof["imem_bytes"] != manifest["program_imem_words"] * 4 or proof["imem_bytes"] > 1 << 16:
        raise ValueError("Atlas IMEM admission failed")
    high_water = max(
        [region["vmem_byte_address"] + region["word_count"] * 4 for region in manifest["input_regions"]]
        + [manifest["expected_output_region"]["vmem_byte_address"]
           + manifest["expected_output_region"]["word_count"] * 4]
    )
    if high_water > 1 << 20:
        raise ValueError("Atlas VMEM admission failed")
    activation = sum(r["word_count"] * 4 for r in manifest["input_regions"] if r["purpose"] == "activation")
    weights = sum(r["word_count"] * 4 for r in manifest["input_regions"] if r["purpose"] == "weight")
    unclassified = sum(r["word_count"] * 4 for r in manifest["input_regions"]
                       if r["purpose"] not in ("activation", "weight"))
    expected_staging = proof["imem_bytes"] + activation + weights + unclassified
    expected_staging += manifest["expected_output_region"]["word_count"] * 4
    if proof["host_staging"]["declared_mmio_write_bytes"] != expected_staging:
        raise ValueError("Host staging byte accounting changed")
    def transfer(count: int) -> dict[str, int | float]:
        return {"bytes": count, "seconds": 0.0}
    receipt = {
        "schema": "atlas.smolvla.measurement.v1",
        "model_revision": workload["model_revision"],
        "quantization_id": workload["quantization_id"],
        "workload_scope": "diagnostic",
        "stage_id": "expert.0.mlp.gate_n128_quantized_chain", "invocation": 0,
        "phase_id": "gate_n128",
        "backend": "firesim",
        "memory_scenario": proof["memory_scenario"],
        "configuration_id": proof["configuration_id"],
        "memory_path_id": proof["memory_path_id"],
        "window_id": proof["window_id"],
        "program_sha256": proof["program_sha256"],
        "input_sha256": proof["input_sha256"],
        "input_hash_scope": proof["input_hash_scope"],
        "output_sha256": proof["output_sha256"],
        "output_prefill": proof["output_prefill"],
        "output_validated": True,
        "target_cycles": proof["target_cycles"],
        "instret": proof["instret"],
        "vmem_high_water_bytes": high_water,
        "imem_bytes": proof["imem_bytes"],
        "dram_bytes": 0, "dma_bytes": 0,
        "dram_dma_bytes_scope": "Atlas kernel direct traffic in DBG1 ROI",
        "occupancy": {"bins": proof["occupancy"]["bins"],
                      "bin_bits": proof["occupancy"]["bin_bits"],
                      "model_all_operation_busy_comparable": False},
        "transfers": {
            "initial_state": transfer(manifest["expected_output_region"]["word_count"] * 4),
            "activation_in": transfer(activation),
            "weights_in": transfer(weights),
            "imem_in": transfer(proof["imem_bytes"]),
            "unclassified_input": transfer(unclassified),
        },
        "transfer_timing_qualified": False,
        "host_staging": proof["host_staging"],
        "fased_transactions": {mode: proof["runs"][mode]["fased"] for mode in ("clean", "candidate")},
        "memory_path_proof": proof["memory_path_proof"],
        "simulated_target_clock_hz": proof["simulated_target_clock_hz"],
        "fpga_host_clock_hz": None,
        "ddr3_timing_sha256": proof["ddr3_timing_sha256"],
        "source_proof_sha256": sha(args.proof),
        "source_sparse_manifest_sha256": sha(args.sparse_manifest),
        "source_workload_sha256": sha(args.workload),
        "latency_histogram_available": False,
        "full_smolvla_chunk_latency_qualified": False,
    }
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    main()
