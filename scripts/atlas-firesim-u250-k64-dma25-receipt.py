#!/usr/bin/env python3
"""Qualify physical U250 Atlas DMA handshake and DDR3 K64 output proof."""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import re
from pathlib import Path


HOST_SHA = "c79787334ebb925ded72ddf1217decf01b997815c105e3cfc474afb4c8725da9"
MANIFEST_SHA = "82e290c4c94f9dca8d9f5f29ec96922dee13be09eaf7763f556198992978cee7"
PROGRAM_SHA = "8c7160ab7757e2293ad200620c17484725c15a6b39a9875eddcf2d898839b999"
OUTPUT_SHA = "c0925900e4c72124ff290b6d379a6d18da3aab371de4f6b16dad3a61c2f0ca68"
# Corrected eight-bin C00 ROI histogram of the 15-event physical K64 job 4051.
K64_15EVENT_BINS = [15457, 188, 0, 0, 391, 0, 0, 0]
DMA_EVENTS = (
    "atlas_dma_a_get32", "atlas_dma_a_put32", "atlas_dma_a_bad_size",
    "atlas_dma_a_bad_align", "atlas_dma_a_other_opcode", "atlas_dma_d_access_ack_data",
    "atlas_dma_d_access_ack", "atlas_dma_d_denied", "atlas_dma_d_corrupt",
    "atlas_dma_command",
)


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dma_events(path: Path) -> dict[str, int]:
    with path.open(newline="") as stream:
        rows = csv.reader(stream)
        next(rows); next(rows)
        labels = next(rows)
        for _ in range(4):
            next(rows)
        indices = {name: next(i for i, label in enumerate(labels) if label.endswith(name))
                   for name in DMA_EVENTS}
        marker = next(i for i, label in enumerate(labels) if label.endswith("atlas_roi_c00_markers"))
        last = None
        for row in rows:
            if len(row) == len(labels):
                last = row
    if last is None or int(last[marker]) != 2:
        raise ValueError("Missing final paired C00 marker in DMA25 AutoCounter")
    events = {name: int(last[i]) for name, i in indices.items()}
    if (events["atlas_dma_a_get32"] != 192
            or events["atlas_dma_a_put32"] != 64
            or events["atlas_dma_d_access_ack_data"] != 192
            or events["atlas_dma_d_access_ack"] != 64
            or events["atlas_dma_command"] != 5
            or any(events[name] != 0 for name in (
                "atlas_dma_a_bad_size", "atlas_dma_a_bad_align",
                "atlas_dma_a_other_opcode", "atlas_dma_d_denied", "atlas_dma_d_corrupt"
            ))):
        raise ValueError("Physical Atlas DMA request/response beats or error events differ")
    return events


def fased(path: Path) -> dict[str, int]:
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        rows = [row for row in reader if row.get("totalReads")]
    if not rows:
        raise ValueError("Physical FASED DDR3 transaction samples absent")
    last = rows[-1]
    values = {name: int(last[name]) for name in
              ("totalReads", "totalReadBeats", "totalWrites", "totalWriteBeats")}
    if min(values.values()) <= 0:
        raise ValueError("Physical FASED DDR3 read/write counts are not positive")
    return values


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--queue-job-id", type=int, required=True)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--host-elf", type=Path, required=True)
    p.add_argument("--bitstream", type=Path, required=True)
    p.add_argument("--bitstream-sha256", required=True)
    p.add_argument("--source-manifest", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--image", choices=("dma25", "ee290sim"), default="dma25",
                   help="ee290sim: direct AXI4 path; DBG1/bins are measured, not compared with "
                        "tethered job 4051, and the run bank must cover the ROI counts")
    args = p.parse_args()
    if (sha(args.host_elf) != HOST_SHA or sha(args.source_manifest) != MANIFEST_SHA
            or len(args.bitstream_sha256) != 64
            or sha(args.bitstream) != args.bitstream_sha256):
        raise ValueError("K64 host/source or DMA25 bitstream hash differs")
    source = json.loads(args.source_manifest.read_text())
    if (source["program"]["sha256"] != PROGRAM_SHA
            or source["expected_output"]["sha256"] != OUTPUT_SHA):
        raise ValueError("K64 compiler/oracle source manifest differs")
    log = (args.capture / "uartlog").read_text(errors="replace").replace("\r", "")
    matches = re.findall(r"(?m)^K([0-9a-f]{8})([0-9a-f]{8})$", log)
    if len(matches) != 1 or "\nF\n" in log:
        raise ValueError("Validated physical K64 output record missing or failure present")
    dbg1, instret = (int(value, 16) for value in matches[0])
    if instret != 105 or (args.image == "dma25" and dbg1 != 16036):
        raise ValueError("physical K64 DBG1/C01 differs from the reference")

    module_path = Path(__file__).with_name("atlas-firesim-u250-k64-receipt.py")
    spec = importlib.util.spec_from_file_location("k64_receipt", module_path)
    if spec is None or spec.loader is None:
        raise ValueError("K64 occupancy parser unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    occupancy = module.counters(args.capture / "AUTOCOUNTERFILE0.csv", dbg1)
    if args.image == "dma25" and occupancy["bins"] != K64_15EVENT_BINS:
        raise ValueError("25-event corrected C00 bins differ from 15-event job 4051")
    events = dma_events(args.capture / "AUTOCOUNTERFILE0.csv")
    memory = fased(args.capture / "memory_stats0.csv")
    run_bank = None
    if args.image == "ee290sim":
        with (args.capture / "AUTOCOUNTERFILE0.csv").open(newline="") as stream:
            rows = csv.reader(stream)
            next(rows); next(rows)
            labels = next(rows)
            for _ in range(4):
                next(rows)
            last = [r for r in rows if len(r) == len(labels)][-1]
        run_bank = {l.split("atlasTile_core_")[-1]: int(v) for l, v in zip(labels, last)
                    if "atlas_run_" in l or "atlas_all_dma_" in l}
        if (run_bank["atlas_all_dma_get32"] < events["atlas_dma_a_get32"]
                or run_bank["atlas_all_dma_put32"] < events["atlas_dma_a_put32"]
                or run_bank["atlas_all_dma_errors"] != 0
                or run_bank["atlas_run_cycles"] < dbg1 or run_bank["atlas_run_starts"] < 1):
            raise ValueError(f"run bank does not cover the ROI: {run_bank}")
    receipt = {
        "schema": "atlas.firesim.u250_k64_dma25_ddr3_physical.v1",
        "backend": "firesim_u250_physical",
        "configuration_id": ("ee290sim-direct-axi4-u250-15mhz-41event-k64-dram" if args.image == "ee290sim"
                             else "ee290-pinned-u250-15mhz-25event-k64-dram"),
        "backend_label": "firesim_ee290sim_direct_axi4" if args.image == "ee290sim" else "firesim_tethered_dma25_legacy",
        "run_bank": run_bank,
        "queue_job_id": args.queue_job_id,
        "workload_scope": "diagnostic",
        "stage_id": "expert.0.mlp.down_k64_dram_older_quantization",
        "window_id": "atlas.dbg1_c00_delta32.v1",
        "source_manifest_sha256": MANIFEST_SHA,
        "program_sha256": PROGRAM_SHA,
        "host_elf_sha256": HOST_SHA,
        "bitstream_sha256": args.bitstream_sha256,
        "output_sha256": OUTPUT_SHA,
        "output_hash_scope": "Rocket host compared all 512 DRAM output and 1536 input words",
        "output_validated": True,
        "target_cycles": dbg1, "instret": instret,
        "target_clock_hz": 500000000, "fpga_host_clock_hz": 15000000,
        "occupancy": occupancy,
        "boundary_correction": "one measured second-C00 idle-tail cycle removed from raw bin0",
        "parity_with_15event_job_4051": ({"dbg1": 16036, "instret": 105,
                                          "corrected_bins": K64_15EVENT_BINS}
                                         if args.image == "dma25" else None),
        "tethered_reference_dbg1": 16036,
        "atlas_dma_roi_events": events,
        "atlas_dma_beat_bytes": 32,
        "compiled_dma_load_bytes": 6144,
        "compiled_dma_store_bytes": 2048,
        "observed_dma_load_request_bytes": 32 * events["atlas_dma_a_get32"],
        "observed_dma_store_request_bytes": 32 * events["atlas_dma_a_put32"],
        "fased_whole_host_transactions": memory,
        "fased_transaction_scope": "whole Rocket host+Atlas execution; not exact DBG1 ROI",
        "simulator_clean_exit": ('COMMAND_EXIT_CODE="0"' in log and "*** FAILED ***" not in log),
        "evidence_sha256": {path.name: sha(path) for path in args.capture.iterdir() if path.is_file()},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"receipt": str(args.out), "target_cycles": dbg1,
                      "dma_get32": events["atlas_dma_a_get32"],
                      "dma_put32": events["atlas_dma_a_put32"],
                      "fased": memory}))


if __name__ == "__main__":
    main()
