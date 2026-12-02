#!/usr/bin/env python3
"""Qualify physical U250 MXU1 and VPU isolated compiler programs."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
from pathlib import Path


PACKET_SHA = "9c6daab0da99309e2e0428f8682e1ee41d70355a8f3a003804f13ddf150c3bd6"
HOST_SOURCE_SHA = "449cc11eafd9f79311c3deb346584ee867aeddda396d6827985c9d2b3a6ac9a3"
HOST_ELF_SHA = "a046219f962c12426ebc52f779c30034a85eb8e136414debfcde6fdba8247928"
BIT_SHA = "b200bf8a572b4ee97376d5645cf86190ac8382d054f2eca74acfb39ef3dc3174"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--queue-job-id", type=int, required=True)
    p.add_argument("--packet", type=Path, required=True)
    p.add_argument("--generation-receipt", type=Path, required=True)
    p.add_argument("--host-source", type=Path, required=True)
    p.add_argument("--host-elf", type=Path, required=True)
    p.add_argument("--bitstream", type=Path, required=True)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    if (sha(args.packet) != PACKET_SHA or sha(args.host_source) != HOST_SOURCE_SHA
            or sha(args.host_elf) != HOST_ELF_SHA or sha(args.bitstream) != BIT_SHA):
        raise ValueError("Pinned packet/host/bitstream changed")
    packet = json.loads(args.packet.read_text())
    gen = json.loads(args.generation_receipt.read_text())
    if (packet["schema"] != "atlas.firesim.u250_compiler_unit_isolates_packet.v1"
            or [x["mode"] for x in packet["cases"]] != ["mxu1", "vpu_silu"]
            or packet["atlas_dma_bytes"] != 0
            or gen["packet_sha256"] != PACKET_SHA
            or gen["source_sha256"] != HOST_SOURCE_SHA
            or gen["expected_dbg1_sum"] != 32551
            or gen["expected_instret_sum"] != 2368):
        raise ValueError("Unit-isolate packet/generation contract changed")
    uart = args.capture / "uartlog"
    log = uart.read_text(errors="replace").replace("\r", "")
    if re.search(r"(?m)^F[0-9a-f]{24}$", log):
        raise ValueError("Rocket host reported an isolated-unit failure")
    rows = re.findall(r"(?m)^U([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)
    stages = re.findall(r"(?m)^S([0-9a-f]{16})([0-9a-f]{8})$", log)
    finals = re.findall(r"(?m)^Z([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)
    if len(rows) != 2 or len(stages) != 1 or len(finals) != 1:
        raise ValueError("Missing/duplicated isolate, stage, or final UART record")
    for i, (row, case) in enumerate(zip(rows, packet["cases"], strict=True)):
        got_index, dbg1, instret = (int(x, 16) for x in row)
        if (got_index != i or dbg1 != case["model_dbg1_cycles"]
                or instret != case["model_instret"]):
            raise ValueError(f"Physical {case['mode']} DBG1/C01 differs from model")
    staged_ticks = int(stages[0][0], 16)
    staged_bytes = int(stages[0][1], 16)
    finished, total_dbg1, total_instret = (int(x, 16) for x in finals[0])
    if (staged_bytes != gen["host_staging_bytes_declared"] or finished != 2
            or total_dbg1 != gen["expected_dbg1_sum"]
            or total_instret != gen["expected_instret_sum"]):
        raise ValueError("Host staging/final UART totals differ")

    module_path = Path(__file__).with_name("atlas-firesim-u250-connected-mlp-receipt.py")
    spec = importlib.util.spec_from_file_location("connected_mlp_receipt", module_path)
    if spec is None or spec.loader is None:
        raise ValueError("Connected MLP counter parser unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    adapted = [{"phase": case["mode"], "program": case["program"],
                "target_cycles_dbg1_model": case["model_dbg1_cycles"],
                "instret_model": case["model_instret"]} for case in packet["cases"]]
    auto = module.parse_auto(args.capture / "AUTOCOUNTERFILE0.csv", adapted)
    if auto["target_cycles"] != total_dbg1 or auto["c00_markers"] != 4:
        raise ValueError("AutoCounter/DBG1 parity failed")
    cases = []
    for row, source in zip(auto["phases"], packet["cases"], strict=True):
        cases.append({
            **row, "mode": source["mode"],
            "input_sha256": source["prelaunch_full_vmem_sha256"],
            "output_sha256": source["postlaunch_full_vmem_sha256"],
            "source_valid_macs": source["source_valid_macs"],
            "issued_macs": source["issued_macs"],
            "source_valid_vpu_lane_ops": source["source_valid_vpu_lane_ops"],
            "issued_vpu_lane_ops": source["issued_vpu_lane_ops"],
            "mxu0_compute_busy_fraction": row["mxu0_compute_busy_cycles"] / row["target_cycles"],
            "mxu1_compute_busy_fraction": row["mxu1_compute_busy_cycles"] / row["target_cycles"],
            "vpu_busy_fraction": row["vpu_busy_cycles"] / row["target_cycles"],
        })
    result = {
        "schema": "atlas.firesim.u250_compiler_unit_isolates_physical.v1",
        "backend": "firesim_u250_physical",
        "configuration_id": "ee290-pinned-u250-15mhz-15event-mxu1-vpu-isolates",
        "queue_job_id": args.queue_job_id,
        "workload_scope": "diagnostic",
        "stage_id": "expert.0.unit_isolates",
        "window_id": "sum_of_2_atlas.dbg1_c00_delta32.v1_intervals",
        "packet_sha256": PACKET_SHA,
        "host_source_sha256": HOST_SOURCE_SHA,
        "host_elf_sha256": HOST_ELF_SHA,
        "bitstream_sha256": BIT_SHA,
        "target_clock_hz": 500000000,
        "fpga_host_clock_hz": 15000000,
        "target_cycles": total_dbg1, "instret": total_instret,
        "occupancy": auto, "cases": cases,
        "boundary_correction": "one observed second-C00 idle-tail cycle removed from bin0 per case; raw retained",
        "output_validated": True,
        "full_vmem_validated_each_case": True,
        "input_hash_scope": "full 1MiB 0x5A fill plus staged source window; window read back",
        "output_hash_scope": "full 1MiB model-expected VMEM, every word physically read back after each case",
        "atlas_dma_bytes": 0, "atlas_dram_bytes": 0,
        "host_mmio_staging_bytes": staged_bytes,
        "host_staging_write_mcycle": staged_ticks,
        "host_staging_cycle_scope": "Rocket mcycle around VMEM/IMEM writes; excludes readbacks and queue setup",
        "simulator_clean_exit": ('COMMAND_EXIT_CODE="0"' in log and "*** FAILED ***" not in log),
        "evidence_sha256": {path.name: sha(path) for path in args.capture.iterdir() if path.is_file()},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps({"receipt": str(args.out), "queue_job_id": args.queue_job_id,
                      "target_cycles": total_dbg1, "bins": auto["bins"],
                      "cases": [{"mode": x["mode"], "mxu1_compute_busy_fraction": x["mxu1_compute_busy_fraction"],
                                 "vpu_busy_fraction": x["vpu_busy_fraction"]} for x in cases]}))


if __name__ == "__main__":
    main()
