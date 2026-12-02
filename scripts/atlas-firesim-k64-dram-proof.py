#!/usr/bin/env python3
"""Qualify the source-derived K64 Atlas DMA diagnostic on pinned FireSim DDR3."""

from __future__ import annotations

import argparse
import hashlib
import json
import runpy
from pathlib import Path


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def uart(path: Path) -> dict:
    payload = path.read_bytes()
    if (len(payload) != 18 or payload[:1] != b"K" or payload[-1:] != b"\n"
            or any(c not in b"0123456789abcdef" for c in payload[1:17])):
        raise ValueError(f"K64 host did not validate exact output and inputs: {payload!r}")
    dbg1, instret = int(payload[1:9], 16), int(payload[9:17], 16)
    if dbg1 <= 0 or instret != 105:
        raise ValueError("K64 DBG1/C01 invalid")
    return {"uart_ascii": payload.decode(), "target_cycles_dbg1": dbg1,
            "instret": instret, "output_validated_words": 512,
            "input_validated_words": 1536}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--task-root", type=Path, required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--host-elf", type=Path, required=True)
    p.add_argument("--host-source", type=Path, required=True)
    p.add_argument("--elf-sections-dir", type=Path, required=True)
    p.add_argument("--elf-layout", type=Path, required=True)
    p.add_argument("--run-name", default="run-k64-dram-v1")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    manifest = json.loads(args.manifest.read_text())
    package = args.manifest.parent
    model_path = package / manifest["model_receipt_path"]
    model = json.loads(model_path.read_text())
    if (manifest.get("schema") != "merlin.atlas_sparse_dram_loader.v1"
            or manifest["diagnostic_kind"] != "pretrained_down_only_k64_older_quantization"
            or sha(model_path) != manifest["model_receipt_sha256"]
            or sha(package / manifest["program"]["path"]) != manifest["program"]["sha256"]
            or model["program_sha256"] != manifest["program"]["sha256"]
            or model["expected_dram_output_sha256"] != manifest["expected_output"]["sha256"]
            or model["dma_bytes"] != {"load": 6144, "store": 2048, "total": 8192}
            or model["operation_counts"]["atlas.dma"] != 5):
        raise ValueError("K64 compiler/model source contract changed")
    for region in manifest["dram_write_regions"]:
        if sha(package / region["path"]) != region["sha256"]:
            raise ValueError(f"Source region changed: {region['name']}")
    if sha(package / manifest["expected_output"]["path"]) != manifest["expected_output"]["sha256"]:
        raise ValueError("Independent K64 output changed")
    samples = model["samples"]
    if (len(samples) != 4
            or {(s["background"], s["seed"]) for s in samples}
            != {("0x5a", 317), ("0x5a", 719), ("prng812", 317), ("prng812", 719)}
            or any(s["target_cycles_dbg1"] != 6280 or s["c01_delta"] != 105
                   or s["dram_output_sha256"] != manifest["expected_output"]["sha256"]
                   for s in samples)):
        raise ValueError("Four model background/seed references changed")
    source = args.host_source.read_text()
    if ("output_prefill[i] != expected_output[i]" not in source
            or any(f"{name}[i] != expected_{name}[i]" not in source
                   for name in ("activation_panel_0", "weight_panel_0",
                                "activation_panel_1", "weight_panel_1"))):
        raise ValueError("Host omitted independent output/input checks")
    layout = args.elf_layout.read_text()
    if ("Entry point 0x80000000" not in layout
            or any(f"0x00000000{region['physical_address']:08x}" not in layout
                   for region in manifest["dram_write_regions"] if region["name"]
                   in ("activation_panel_0", "output_prefill"))):
        raise ValueError("ELF PT_LOAD DDR3 layout is not established")
    evidence = {"manifest": sha(args.manifest), "model": sha(model_path),
                "host_elf": sha(args.host_elf), "host_source": sha(args.host_source),
                "elf_layout": sha(args.elf_layout)}
    for region in manifest["dram_write_regions"]:
        section = args.elf_sections_dir / f"k64-{region['name']}.bin"
        if sha(section) != region["sha256"]:
            raise ValueError(f"ELF DDR3 section mismatch: {region['name']}")
        evidence[f"elf_{region['name']}"] = sha(section)
    tmp = args.task_root / ".tmp"
    timing = tmp / "ddr3-16g-4r-500mhz.plusargs"
    overlay = tmp / "atlas-profile-dma-overlay.json"
    overlay_info = json.loads(overlay.read_text())
    header = tmp / "goldengate-dma/FireSim-generated.const.h"
    if (len(overlay_info["event_labels"]) != 25
            or header.read_text().count("new FASEDMemoryTimingModel(") != 1):
        raise ValueError("Pinned FASED/Atlas DMA observer absent")
    evidence.update(ddr3_timing=sha(timing), dma_observer=sha(overlay),
                    fased_header=sha(header))
    helper = runpy.run_path(str(Path(__file__).with_name("atlas-firesim-dma-probe-proof.py")))
    runs = {}
    for mode in ("candidate", "clean"):
        run = tmp / f"{args.run_name}-{mode}"
        command = (run / "command.txt").read_text()
        log = (run / "sim.log").read_text(errors="replace")
        if (args.host_elf.name not in command or "Commencing simulation." not in log
                or any(arg not in log for arg in timing.read_text().splitlines())):
            raise ValueError(f"{mode} wrong ELF or FASED timing")
        result = uart(run / "uart0.out")
        result["fased_whole_host"], _ = helper["fased"](run / "memory_stats0.csv")
        result["sim_exit"] = ((run / "sim.exit").read_text().strip()
                              if (run / "sim.exit").exists() else None)
        runs[mode] = result
        for label, path in (("command", run / "command.txt"), ("log", run / "sim.log"),
                            ("uart", run / "uart0.out"), ("fased", run / "memory_stats0.csv")):
            evidence[f"{mode}_{label}"] = sha(path)
    if any(runs["candidate"][key] != runs["clean"][key]
           for key in ("target_cycles_dbg1", "instret", "output_validated_words",
                       "input_validated_words")):
        raise ValueError("Clean/profiled K64 target or output mismatch")
    flat = {"dma_load_bytes": 6144, "dma_store_bytes": 2048, "dma_instruction_count": 5}
    auto = tmp / f"{args.run_name}-candidate/atlas-auto-0.csv"
    occupancy = helper["autocounter"](auto, runs["candidate"]["target_cycles_dbg1"], flat)
    evidence["autocounter"] = sha(auto)
    timing_sha = sha(timing)
    evidence_sha = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    proof = {
        "schema": "atlas.firesim.k64_dram_proof.v1",
        "qualification_status": "source_derived_atlas_dma_to_fased_qualified",
        "workload_scope": "diagnostic", "source_model_revision": model["checkpoint"],
        "source_module": model["source_module"],
        "quantization_codes": model["quantization_codes"],
        "source_fixture_sha256": model["fixture_sha256"],
        "program_sha256": manifest["program"]["sha256"],
        "input_sha256": hashlib.sha256(json.dumps(manifest["dram_write_regions"], sort_keys=True).encode()).hexdigest(),
        "output_sha256": manifest["expected_output"]["sha256"],
        "output_validated": True,
        "memory_scenario": "firesim_ddr3",
        "memory_path_id": f"chiptop0_serialtl_chiptop1_axi_fased_ddr3_sg093_500mhz_{timing_sha[:12]}",
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "target_cycles": runs["candidate"]["target_cycles_dbg1"],
        "instret": runs["candidate"]["instret"],
        "atlas_dma_load_request_bytes": 6144,
        "atlas_dma_store_request_bytes": 2048,
        "atlas_dma_total_request_bytes": 8192,
        "occupancy": occupancy,
        "source_useful_macs": model["source_useful_macs"],
        "mxu0_structural_peak_macs_per_cycle": model["mxu0_peak_macs_per_cycle"],
        "peak_basis": "structural_nominal",
        "runs": runs,
        "memory_path_proof": {"model": "FASED_DDR3", "fased_bridge_present": True,
                              "traffic_reaches_bridge": True,
                              "evidence_sha256": evidence_sha,
                              "attribution": "ROI-gated Atlas DMA A/D beats; unique pinned SerialTL-to-FASED route; whole-host FASED read/write traffic and exact output",
                              "fased_transactions_exactly_co_gated_to_roi": False},
        "model_direct_axi_dbg1_cycles": 6280,
        "model_direct_axi_cycles_comparable": False,
        "simulated_target_clock_hz": 500_000_000,
        "ddr3_timing_sha256": timing_sha,
        "source_compiler_revision": model["atlas_compiler_revision"],
        "evidence_file_sha256": evidence,
        "full_layer_latency_qualified": False,
        "full_smolvla_chunk_latency_qualified": False,
    }
    args.out.write_text(json.dumps(proof, indent=2) + "\n")


if __name__ == "__main__":
    main()
