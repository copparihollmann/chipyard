#!/usr/bin/env python3
"""Qualify one physical U250 DMA25 full-size vision q_proj capture.

Gates: the host validated every output word, every DRAM input word and the
status word after the warm window (UART ``V`` record, no ``F`` record); the
paired C00 ROI histogram equals DBG1 after the one-cycle idle-tail correction;
every Atlas A request beat got its matching D response with zero error events.
Utilization follows MEASUREMENT_CONTRACT.md: useful MXU1 MACs are the
source-valid MACs of the packet, divided by 1024 products/cycle per unit.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import re
from pathlib import Path


DMA_EVENTS = (
    "atlas_dma_a_get32", "atlas_dma_a_put32", "atlas_dma_a_bad_size",
    "atlas_dma_a_bad_align", "atlas_dma_a_other_opcode", "atlas_dma_d_access_ack_data",
    "atlas_dma_d_access_ack", "atlas_dma_d_denied", "atlas_dma_d_corrupt",
    "atlas_dma_command",
)
ERROR_EVENTS = ("atlas_dma_a_bad_size", "atlas_dma_a_bad_align", "atlas_dma_a_other_opcode",
                "atlas_dma_d_denied", "atlas_dma_d_corrupt")
BOUNDARY = "inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram"
TARGET_HZ = 500_000_000
MXU_PRODUCTS_PER_CYCLE = 1024


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def last_row(path: Path) -> dict[str, int]:
    with path.open(newline="") as stream:
        rows = csv.reader(stream)
        next(rows); next(rows)
        labels = next(rows)
        for _ in range(4):
            next(rows)
        last = None
        for row in rows:
            if len(row) == len(labels):
                last = row
    if last is None:
        raise ValueError("AutoCounter has no complete sample")
    out = {}
    for name in DMA_EVENTS + ("atlas_roi_c00_markers",):
        index = next(i for i, label in enumerate(labels) if label.endswith(name))
        out[name] = int(last[index])
    return out


def fased(path: Path) -> dict[str, int]:
    with path.open(newline="") as stream:
        rows = [row for row in csv.DictReader(stream) if row.get("totalReads")]
    if not rows:
        raise ValueError("Physical FASED DDR3 samples absent")
    values = {name: int(rows[-1][name]) for name in
              ("totalReads", "totalReadBeats", "totalWrites", "totalWriteBeats",
               "rrespError", "brespError")}
    if min(values["totalReads"], values["totalWrites"]) <= 0 or values["rrespError"] \
            or values["brespError"]:
        raise ValueError("FASED DDR3 counts not positive or response errors present")
    values["samples"] = len(rows)
    return values


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--queue-job-id", type=int, required=True)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--packet-manifest", type=Path, required=True)
    p.add_argument("--host-elf", type=Path, required=True)
    p.add_argument("--host-elf-receipt", type=Path, required=True)
    p.add_argument("--host-source-receipt", type=Path, required=True)
    p.add_argument("--package-manifest", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()

    packet = json.loads(args.packet_manifest.read_text())
    elf_receipt = json.loads(args.host_elf_receipt.read_text())
    src_receipt = json.loads(args.host_source_receipt.read_text())
    package = json.loads(args.package_manifest.read_text())
    variant_name = elf_receipt["variant"]
    variant = packet["variants"][variant_name]
    if (sha(args.host_elf) != elf_receipt["elf_sha256"]
            or elf_receipt["packet_sha256"] != sha(args.packet_manifest)
            or elf_receipt["host_source_receipt_sha256"] != sha(args.host_source_receipt)
            or src_receipt["program_sha256"] != variant["program_sha256"]
            or src_receipt["system_window_boundary"] != BOUNDARY):
        raise ValueError("host ELF, packet, or source receipt chain differs")
    bit = package["files"]["bit"]
    ee290sim = package["schema"] == "atlas.firesim.u250_ee290sim_queue_package.v1"
    if sha(Path(bit["path"])) != bit["sha256"] or package["observer_events"] != (41 if ee290sim else 25):
        raise ValueError("DMA25 bitstream differs from package")
    queue = json.loads((args.capture / "queue-job.json").read_text())
    pinned = {path: digest for path, digest in queue["committed_inputs"]["files"]}
    if (queue["job_id"] != args.queue_job_id
            or pinned.get(str(args.host_elf.resolve())) != elf_receipt["elf_sha256"]
            or package["files"]["bitstream_tar"]["sha256"] not in pinned.values()):
        raise ValueError("queue job did not pin this ELF and DMA25 bitstream")

    log = (args.capture / "uartlog").read_text(errors="replace").replace("\r", "")
    fails = re.findall(r"(?m)^F([0-9a-f]{8})([0-9a-f]{8})$", log)
    records = re.findall(r"(?m)^V([0-9a-f]{16})([0-9a-f]{16})([0-9a-f]{8})([0-9a-f]{8})$", log)
    if fails or len(records) != 1:
        raise ValueError(f"validated vision record missing or failure present: {fails}")
    start, end, dbg1, instret = (int(x, 16) for x in records[0])
    if end <= start or dbg1 <= 0:
        raise ValueError("non-positive warm window or DBG1")

    module_path = Path(__file__).with_name("atlas-firesim-u250-k64-receipt.py")
    spec = importlib.util.spec_from_file_location("k64_receipt", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    occupancy = module.counters(args.capture / "AUTOCOUNTERFILE0.csv", dbg1)
    events = last_row(args.capture / "AUTOCOUNTERFILE0.csv")
    if events.pop("atlas_roi_c00_markers") != 2:
        raise ValueError("final AutoCounter sample lacks paired C00 markers")
    if (events["atlas_dma_a_get32"] != events["atlas_dma_d_access_ack_data"]
            or events["atlas_dma_a_put32"] != events["atlas_dma_d_access_ack"]
            or any(events[name] for name in ERROR_EVENTS)
            or events["atlas_dma_a_get32"] <= 0 or events["atlas_dma_a_put32"] <= 0):
        raise ValueError(f"Atlas DMA A/D handshake mismatch or error events: {events}")
    memory = fased(args.capture / "memory_stats0.csv")
    run_bank = None
    if ee290sim:
        with (args.capture / "AUTOCOUNTERFILE0.csv").open(newline="") as stream:
            rows = csv.reader(stream)
            next(rows); next(rows)
            labels = next(rows)
            for _ in range(4):
                next(rows)
            last = [r for r in rows if len(r) == len(labels)][-1]
        run_bank = {l.split("core_")[-1]: int(v) for l, v in zip(labels, last)
                    if "atlas_run_" in l or "atlas_all_dma_" in l}

    probe = packet.get("schema") == "atlas.dma_concurrency_probe.v1"
    if probe:
        # generated_dma already includes the status-page store.
        gd = variant["generated_dma"]
        dma = {"transfer_commands": gd["commands"] - 1, "transfer_bytes": gd["bytes"]}
        compiled_load, compiled_store, status_page = 2048 * gd["load_2k"], 2048 * (gd["store_2k"] - 1), 2048
    else:
        dma = variant["generated_atlas_dma"]
        compiled_load = (1024 * (dma["activation_1k_loads"] + dma["weight_1k_loads"])
                         + 2048 * dma["exponent_2k_loads"])
        compiled_store = 2048 * dma["output_2k_stores"]
        # generated_atlas_dma counts payload transfers only; the program also
        # stores one status page [status_word, dram_address_bounds_exclusive[1]).
        status_page = packet["dram_address_bounds_exclusive"][1] - packet["status_word"]["address"]
    observed_load = 32 * events["atlas_dma_a_get32"]
    observed_store = 32 * events["atlas_dma_a_put32"]
    macs = packet.get("source_valid_macs") or 0
    window = end - start
    model_cycles = (variant["model_two_seed"][0]["cycles"] if probe else
                    next(iter(variant["model_two_seed_receipts"].values()))["cycles"])
    uart_sha = sha(args.capture / "uartlog")
    receipt = {
        "schema": "atlas.firesim.u250_vision_qproj_dma25_physical.v1",
        "backend": "firesim",
        "platform": "physical U250 FireSim, Garden slot0 BDF 42:00.0, FASED DDR3 FR-FCFS 16GB quad-rank",
        "backend_label": "firesim_ee290sim_direct_axi4" if ee290sim else "firesim_tethered_dma25_legacy",
        "configuration_id": ("ee290sim-direct-axi4-u250-15mhz-41event" if ee290sim
                             else "ee290-pinned-u250-15mhz-25event-dma-observer"),
        "run_bank": run_bank,
        "queue_job_id": args.queue_job_id,
        "workload_scope": "single_linear_kernel",
        "site": packet.get("site", packet.get("purpose")),
        "shape_mnk": packet.get("shape_mnk"),
        "variant": variant_name,
        "packet_manifest_sha256": sha(args.packet_manifest),
        "program_sha256": variant["program_sha256"],
        "host_elf_sha256": elf_receipt["elf_sha256"],
        "bitstream_sha256": bit["sha256"],
        "output_sha256": packet["expected_output"]["sha256"],
        "output_validated": True,
        "output_hash_scope": "host compared all 393,216 DRAM output words, all 4 DRAM input windows and the status word after the warm window",
        "simulated_target_clock_hz": TARGET_HZ,
        "fpga_host_clock_hz": 15_000_000,
        "target_cycles": dbg1,
        "instret": instret,
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "occupancy": occupancy,
        "boundary_correction": "one measured second-C00 idle-tail cycle removed from raw bin0",
        "atlas_dma_roi_events": events,
        "atlas_dma_beat_bytes": 32,
        "compiled_dma": {"load_bytes": compiled_load, "store_bytes": compiled_store,
                         "commands": dma["transfer_commands"], "transfer_bytes": dma["transfer_bytes"]},
        "observed_dma_request_bytes": {"load": observed_load, "store": observed_store},
        "status_page_store_bytes": status_page,
        "observed_dma_bytes_match_compiled": (observed_load == compiled_load
                                               and observed_store == compiled_store + status_page),
        "observed_dma_commands_match_compiled": events["atlas_dma_command"] == dma["transfer_commands"] + 1,
        "dma_match_basis": "loads == compiled loads; stores == compiled output stores + one status-page store; commands == compiled + 1",
        "fased_whole_host_transactions": memory,
        "fased_transaction_scope": "whole simulation incl. FESVR ELF load, host IMEM load and validation; not ROI-exact",
        "memory_path_proof": {"model": "FASED_DDR3", "fased_bridge_present": True,
                              "traffic_reaches_bridge": True,
                              "evidence_sha256": sha(args.capture / "memory_stats0.csv")},
        "system_window": {
            "boundary": BOUNDARY,
            "start_cycle": start, "end_cycle": end,
            "session_id": f"garden-u250-queue{args.queue_job_id}",
            "clock_id": "chiptop0_host_core_mcycle",
            "clock_hz": TARGET_HZ, "atlas_clock_hz": TARGET_HZ,
            "clock_basis": "simulated_target",
            "includes_required_transfers": True,
            "includes_required_host_execution": True,
            "includes_validation": False,
            "inference_qualified": True,
            "evidence_sha256": uart_sha,
            "coverage": "per-invocation IMEM program load, host dispatch, all Atlas DMA/compute, completion poll; FESVR PT_LOAD of inputs/weights is one-time setup before start",
        },
        "measured": {
            "kernel_roi_cycles": dbg1,
            "warm_system_window_cycles": window,
            "host_overhead_cycles": window - dbg1,
            "kernel_roi_seconds": dbg1 / TARGET_HZ,
            "warm_system_window_seconds": window / TARGET_HZ,
            "source_valid_macs": macs,
            "useful_mxu1_mac_utilization_kernel_roi": macs / (MXU_PRODUCTS_PER_CYCLE * dbg1),
            "useful_mxu1_mac_utilization_warm_window": macs / (MXU_PRODUCTS_PER_CYCLE * window),
            "useful_dual_mxu_mac_utilization_kernel_roi": macs / (2 * MXU_PRODUCTS_PER_CYCLE * dbg1),
            "useful_dual_mxu_mac_utilization_warm_window": macs / (2 * MXU_PRODUCTS_PER_CYCLE * window),
            "rtl_mxu1_compute_busy_fraction_roi": occupancy["mxu1_compute_busy_cycles"] / dbg1,
            "observed_dma_bytes_per_roi_cycle": (observed_load + observed_store) / dbg1,
            "observed_dma_bytes_per_window_cycle": (observed_load + observed_store) / window,
            "npu_model_cycles": model_cycles,
            "physical_over_model_cycles": dbg1 / model_cycles,
        },
        "simulator_clean_exit": 'COMMAND_EXIT_CODE="0"' in log and "*** FAILED ***" not in log,
        "simulator_exit_detail": "known post-UART HTIF exit timeout; validation completed before it",
        "evidence_sha256": {path.name: sha(path) for path in sorted(args.capture.iterdir())
                            if path.is_file() and path.name != "receipt.json"},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"receipt": str(args.out), "variant": variant_name, **receipt["measured"],
                      "dma": events, "dma_match": receipt["observed_dma_bytes_match_compiled"],
                      "cmd_match": receipt["observed_dma_commands_match_compiled"]}))


if __name__ == "__main__":
    main()
