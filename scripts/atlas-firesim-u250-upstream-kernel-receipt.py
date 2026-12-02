#!/usr/bin/env python3
"""Receipt for the upstream atlas-npu kernel calibration run (EE290Sim image).

Gate: every kernel's output window equals the npu_model bytes (U record
mismatch 0) on both iterations. Reports per kernel: host mcycle from start
write to ECALL completion, the Atlas CSR cycle counter, retired
instructions, and the run-bank Atlas run cycles / busy bins / DMA beats
attributed to each launch (AutoCounter samples between that launch and the
next), against npu_model cycles.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path


RUN = ("atlas_run_cycles", "atlas_run_starts", *(f"atlas_run_bin_{i}" for i in range(8)),
       "atlas_all_dma_get32", "atlas_all_dma_put32", "atlas_all_dma_errors", "atlas_all_dma_command")


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--queue-job-id", type=int, required=True)
    p.add_argument("--capture", type=Path, required=True)
    p.add_argument("--packet", type=Path, required=True)
    p.add_argument("--host-elf-receipt", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    args = p.parse_args()
    packet = json.loads((args.packet / "manifest.json").read_text())
    elf = json.loads(args.host_elf_receipt.read_text())
    if elf["packet_manifest_sha256"] != sha(args.packet / "manifest.json"):
        raise ValueError("host ELF built from a different packet")
    log = (args.capture / "uartlog").read_text(errors="replace").replace("\r", "")
    recs = [tuple(int(x, 16) for x in m) for m in re.findall(
        r"(?m)^U([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{16})([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{8})([0-9a-f]{16})$", log)]
    if not recs or re.search(r"(?m)^F[0-9a-f]{8}", log):
        raise ValueError("kernel records missing or host failure")
    # Run-bank series.
    with (args.capture / "AUTOCOUNTERFILE0.csv").open(newline="") as s:
        rows = csv.reader(s)
        next(rows); next(rows)
        labels = next(rows)
        for _ in range(4):
            next(rows)
        idx = {e: next(i for i, l in enumerate(labels) if l.endswith(e)) for e in RUN}
        series = [(int(r[1]), {e: int(r[i]) for e, i in idx.items()}) for r in rows if len(r) == len(labels)]
    # Launch k's activity = run-bank growth between successive run_starts increments.
    starts_at = [i for i in range(1, len(series))
                 if series[i][1]["atlas_run_starts"] > series[i - 1][1]["atlas_run_starts"]]
    bounds = starts_at + [len(series) - 1]
    per_launch = []
    for a, b in zip(bounds, bounds[1:]):
        lo, hi = series[a - 1][1], series[b - 1][1] if b != bounds[-1] else series[b][1]
        d = {e: hi[e] - lo[e] for e in RUN}
        per_launch.append(d)
    kernels = packet["kernels"]
    out_rows = []
    for n, (k, it, host_cyc, c0, c1, instret, bad, t0) in enumerate(recs):
        kk = kernels[k]
        rb = per_launch[n] if n < len(per_launch) else None
        row = {"kernel": kk["program"], "iteration": it, "output_mismatch_words": bad,
               "host_launch_to_done_cycles": host_cyc, "atlas_csr_cycles_before": c0,
               "atlas_csr_cycles_after": c1, "retired_instructions": instret,
               "npu_model_cycles": kk["npu_model"]["cycles"],
               "npu_model_instructions": kk["npu_model"]["instructions"]}
        if rb:
            bins = [rb[f"atlas_run_bin_{i}"] for i in range(8)]
            run = rb["atlas_run_cycles"]
            row["run_bank"] = {"atlas_run_cycles": run, "launches": rb["atlas_run_starts"],
                               "mxu0_busy": sum(b for i, b in enumerate(bins) if i & 1),
                               "mxu1_busy": sum(b for i, b in enumerate(bins) if i & 2),
                               "vpu_busy": sum(b for i, b in enumerate(bins) if i & 4),
                               "dma_load_bytes": 32 * rb["atlas_all_dma_get32"],
                               "dma_store_bytes": 32 * rb["atlas_all_dma_put32"],
                               "dma_errors": rb["atlas_all_dma_errors"], "dma_commands": rb["atlas_all_dma_command"]}
            row["firesim_over_npu_model_run_cycles"] = run / kk["npu_model"]["cycles"]
        out_rows.append(row)
    exact = all(r["output_mismatch_words"] == 0 for r in out_rows) and re.search(r"(?m)^D$", log) is not None
    receipt = {"schema": "atlas.firesim.u250_upstream_kernel_calibration.v1",
               "backend_label": "firesim_ee290sim_direct_axi4", "queue_job_id": args.queue_job_id,
               "packet_manifest_sha256": sha(args.packet / "manifest.json"), "host_elf_sha256": elf["elf_sha256"],
               "gate": "output window bytes equal npu_model (DefaultHardwareConfig, numerics=rtl)",
               "outputs_exact_vs_npu_model": exact, "launches_seen_by_run_bank": len(starts_at),
               "kernels": out_rows,
               "evidence_sha256": {f.name: sha(f) for f in sorted(args.capture.iterdir()) if f.is_file()}}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(receipt, indent=2) + "\n")
    for r in out_rows:
        rb = r.get("run_bank", {})
        print(f"{r['kernel']:44s} it{r['iteration']} bad={r['output_mismatch_words']} run={rb.get('atlas_run_cycles')} "
              f"host={r['host_launch_to_done_cycles']} model={r['npu_model_cycles']} "
              f"ratio={r.get('firesim_over_npu_model_run_cycles', 0):.3f} dma={rb.get('dma_load_bytes')}/{rb.get('dma_store_bytes')}")
    print("exact", exact)


if __name__ == "__main__":
    main()
