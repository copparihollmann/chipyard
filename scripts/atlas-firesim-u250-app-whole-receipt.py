#!/usr/bin/env python3
"""Receipt and warm-window decomposition for a whole-application FireSim run.

Parses the UART records of ``atlas-firesim-app-whole-runner.py``, the DMA25
AutoCounter (C00 marker-bracketed ROI: cycles, 8 occupancy bins, Atlas DMA
A/D events) and FASED memory stats. Gate: every output word equals the
npu_model functional ``actual.npz`` (``O`` records), no failed call, both
marker launches succeeded, and Atlas DMA A/D handshakes match with zero
error events.
"""

from __future__ import annotations

import argparse
import collections
import csv
import hashlib
import json
import re
from pathlib import Path


TARGET_HZ = 500_000_000
BOUNDARY = "inputs_and_weights_ready_in_dram_to_outputs_ready_in_dram"
EVENTS = ("atlas_roi_cycles", "atlas_roi_c00_markers", *(f"atlas_bin_{i}" for i in range(8)),
          "atlas_mxu0_data_busy", "atlas_mxu1_data_busy", "atlas_mxu0_cmd_issue",
          "atlas_mxu1_cmd_issue", "atlas_vpu_cmd_issue", "atlas_dma_a_get32", "atlas_dma_a_put32",
          "atlas_dma_a_bad_size", "atlas_dma_a_bad_align", "atlas_dma_a_other_opcode",
          "atlas_dma_d_access_ack_data", "atlas_dma_d_access_ack", "atlas_dma_d_denied",
          "atlas_dma_d_corrupt", "atlas_dma_command")


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as s:
        for chunk in iter(lambda: s.read(1 << 24), b""):
            h.update(chunk)
    return h.hexdigest()


def autocounter(path: Path) -> dict[str, int]:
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
    idx = {e: next(i for i, l in enumerate(labels) if l.endswith(e)) for e in EVENTS}
    return {e: int(last[i]) for e, i in idx.items()} | {"last_sample_cycle": int(last[1])}


def fased(path: Path) -> dict[str, int]:
    with path.open(newline="") as stream:
        rows = [r for r in csv.DictReader(stream) if r.get("totalReads")]
    keys = ("totalReads", "totalReadBeats", "totalWrites", "totalWriteBeats", "rrespError", "brespError")
    return {k: int(rows[-1][k]) for k in keys} | {"samples": len(rows)}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--queue-job-id", type=int, required=True)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--runner-receipt", type=Path, required=True)
    p.add_argument("--package-manifest", type=Path, required=True, help="DMA25 queue package")
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    runner = json.loads(args.runner_receipt.read_text())
    pkg = Path(runner["package"])
    manifest = json.loads((pkg / "manifest.json").read_text())
    dispatch = json.loads((pkg / "dispatch-c.json").read_text())
    package = json.loads(args.package_manifest.read_text())
    queue = json.loads((args.capture / "queue-job.json").read_text())
    pinned = dict(queue["committed_inputs"]["files"])
    if (sha(Path(runner["elf"])) != runner["elf_sha256"]
            or pinned.get(runner["elf"]) != runner["elf_sha256"]
            or package["files"]["bitstream_tar"]["sha256"] not in pinned.values()
            or sha(pkg / "manifest.json") != runner["manifest_sha256"]):
        raise ValueError("ELF / package / bitstream pin chain differs")
    log = (args.capture / "uartlog").read_text(errors="replace").replace("\r", "")
    one = lambda tag, n: [int(x, 16) for x in re.findall(rf"(?m)^{tag}" + "([0-9a-f]{16})" * n + "$", log)[-1]] \
        if n and re.search(rf"(?m)^{tag}" + "[0-9a-f]{16}" * n + "$", log) else None
    # Progress dots precede the W record on the same UART line.
    w = re.search(r"(?m)^\.*W([0-9a-f]{16})([0-9a-f]{16})([0-9a-f]{8})([0-9a-f]{8})$", log)
    if not w:
        raise ValueError("warm-window record missing (run did not complete)")
    start, end = int(w[1], 16), int(w[2], 16)
    m0, m1 = int(w[3], 16), int(w[4], 16)
    fail = re.search(r"(?m)^F([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)
    atlas_total, host_total, gap_print = one("A", 3)
    load, start_t, wait, launches, image_loads, reuses, imem_words = one("H", 7)
    w_cyc, r_cyc, w_bytes, r_bytes, w_calls, r_calls = one("Q", 6)
    outs = [dict(zip(("output", "mismatch_words", "first_mismatch_word"), (int(a, 16), int(b, 16), int(c, 16))))
            for a, b, c in re.findall(r"(?m)^O([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log)]
    rows = re.findall(r"(?m)^([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})$", log[log.index("\nP\n"):]) if "\nP\n" in log else []
    calls = dispatch["calls"]
    per_call = [{"total": int(a, 16), "wait": int(b, 16), "io": int(c, 16)} for a, b, c in rows]
    exact = (not fail and len(outs) == len(runner["expected_output_sha256"])
             and all(o["mismatch_words"] == 0 for o in outs) and not m0 and not m1
             and re.search(r"(?m)^D$", log) is not None)
    ac = autocounter(args.capture / "AUTOCOUNTERFILE0.csv")
    fs = fased(args.capture / "memory_stats0.csv")
    kinds: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for i, rec in enumerate(per_call):
        d = manifest["regions"][i]["description"]
        kind = d.get("kind") if calls[i]["placement"] == "accelerator" else "host:" + str(d.get("arithmetic"))
        k = kinds[f"{calls[i]['placement']}/{kind}"]
        k["calls"] += 1
        for f in ("total", "wait", "io"):
            k[f] += rec[f]
    window = end - start
    atlas_other = atlas_total - (w_cyc + r_cyc) - load - start_t - wait
    dma_ok = (ac["atlas_dma_a_get32"] == ac["atlas_dma_d_access_ack_data"]
              and ac["atlas_dma_a_put32"] == ac["atlas_dma_d_access_ack"]
              and not any(ac[k] for k in ("atlas_dma_a_bad_size", "atlas_dma_a_bad_align",
                                          "atlas_dma_a_other_opcode", "atlas_dma_d_denied",
                                          "atlas_dma_d_corrupt")))
    receipt = {
        "schema": "atlas.firesim.u250_app_whole_dma25_physical.v1",
        "queue_job_id": args.queue_job_id, "package": str(pkg),
        "manifest_sha256": runner["manifest_sha256"], "elf_sha256": runner["elf_sha256"],
        "bitstream_sha256": package["files"]["bit"]["sha256"],
        "expected_npz_sha256": runner["expected_npz_sha256"],
        "outputs_bit_exact_vs_npu_model_functional": exact,
        "output_checks": outs,
        "failed_call": None if not fail else {"call": int(fail[2], 16), "status": int(fail[3], 16)},
        "calls_recorded": len(per_call),
        "system_window": {"boundary": BOUNDARY, "start_cycle": start, "end_cycle": end,
                          "session_id": f"garden-u250-queue{args.queue_job_id}",
                          "clock_id": "chiptop0_host_core_mcycle", "clock_hz": TARGET_HZ,
                          "atlas_clock_hz": TARGET_HZ, "clock_basis": "simulated_target",
                          "includes_required_transfers": True, "includes_required_host_execution": True,
                          "includes_validation": False, "inference_qualified": exact,
                          "evidence_sha256": sha(args.capture / "uartlog")},
        "decomposition_cycles": {
            "warm_window": window,
            "atlas_region_calls": atlas_total,
            "  atlas_wait_for_completion (runtime wait_ticks)": wait,
            "  program_load_to_imem (runtime load_ticks)": load,
            "  launch_start (runtime start_ticks)": start_t,
            "  host_io_copy_to_device (io.write)": w_cyc,
            "  host_io_copy_from_device (io.read)": r_cyc,
            "  other_host_work_in_atlas_calls (conversion/packing/dispatch)": atlas_other,
            "host_region_calls": host_total,
            "between_calls_and_output_copies": window - atlas_total - host_total,
            "  of_which_progress_uart": gap_print,
        },
        "host_io": {"write_bytes": w_bytes, "read_bytes": r_bytes, "write_calls": w_calls,
                    "read_calls": r_calls},
        "atlas_runtime": {"launches": launches, "image_loads": image_loads, "image_reuses": reuses,
                          "imem_words_written": imem_words},
        "dma25_roi": {"scope": "two C00 marker launches bracketing the warm window", **ac,
                      "atlas_dma_load_request_bytes": 32 * ac["atlas_dma_a_get32"],
                      "atlas_dma_store_request_bytes": 32 * ac["atlas_dma_a_put32"],
                      "handshakes_match_no_errors": dma_ok},
        "fased_whole_simulation": fs,
        "by_region_kind": {k: dict(v) for k, v in sorted(kinds.items(), key=lambda kv: -kv[1]["total"])},
        "occupancy_per_kernel": "pending profiled package (C00 per-kernel markers)",
        "evidence_sha256": {f.name: sha(f) for f in sorted(args.capture.iterdir()) if f.is_file()},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"exact": exact, "window": window, **{k.strip(): v for k, v in receipt["decomposition_cycles"].items()},
                      "io": receipt["host_io"], "dma_ok": dma_ok,
                      "dma_get32": ac["atlas_dma_a_get32"], "dma_put32": ac["atlas_dma_a_put32"],
                      "roi": ac["atlas_roi_cycles"], "markers": ac["atlas_roi_c00_markers"], "fased": fs}, indent=1))


if __name__ == "__main__":
    main()
