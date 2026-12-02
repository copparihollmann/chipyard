#!/usr/bin/env python3
"""Package exact compiler-generated MXU1 and VPU source-value isolates."""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path


UNIT_SHA = "2d21df8754ed986ca21ae25fd59c4e6880302fa71129c5d3afce7b959d0970c8"
VPU_SHA = "fc27b0ad2210d5d79845dd6453fe3cfe794b0b045ae75d679810179e770af978"
VMEM_BYTES = 1 << 20


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def blob(out: Path, name: str, raw: bytes) -> dict:
    path = out / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return {"file": name, "bytes": len(raw), "sha256": sha(raw)}


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--unit-manifest", type=Path, required=True)
    p.add_argument("--vpu-manifest", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    args = p.parse_args()
    if args.out_dir.exists():
        p.error("packet output must be fresh")
    if sha(args.unit_manifest.read_bytes()) != UNIT_SHA or sha(args.vpu_manifest.read_bytes()) != VPU_SHA:
        raise ValueError("Audited source manifest changed")
    unit = json.loads(args.unit_manifest.read_text())
    vpu = json.loads(args.vpu_manifest.read_text())
    source = next(row for row in unit["cases"] if row["mode"] == "mxu1")
    cases = [source, vpu]
    if (unit["schema"] != "merlin.atlas_unit_sparse_firesim_handoff.v2"
            or vpu["schema"] != "merlin.smolvla_vpu_silu_sparse_firesim_handoff.v2"
            or unit["selected_rtl_revision"] != "0079c0541111197741a231c002e3843fa6f545b2"
            or vpu["quantization_id"] != "d7d39a3e531496b9fcc3c94bf52dad952854ec839e6a152756e1e2335b597ce6"):
        raise ValueError("Source/RTL/quantization provenance differs")
    args.out_dir.mkdir(parents=True)
    rows = []
    for index, case in enumerate(cases):
        mode = "mxu1" if index == 0 else "vpu_silu"
        model_path = Path(case["sparse_model_receipt"])
        if sha(model_path.read_bytes()) != case["sparse_model_receipt_sha256"]:
            raise ValueError(f"Model proof changed: {mode}")
        model = json.loads(model_path.read_text())
        program = Path(case["program"]).read_bytes()
        input_bytes = Path(case["vmem_input_window"]).read_bytes()
        expected_bytes = Path(case["vmem_expected_window"]).read_bytes()
        count = case["vmem_window_bytes"]
        address = int(case["vmem_window_cpu_address"], 16) - 0x20000000
        if (sha(program) != case["program_sha256"] or len(program) != case["program_bytes"]
                or len(program) > 65536 or len(program) % 4
                or sha(input_bytes) != case["vmem_input_window_sha256"]
                or sha(expected_bytes) != case["vmem_expected_window_sha256"]
                or len(input_bytes) != count or len(expected_bytes) != count
                or address % 4 or count % 4 or address < 0 or address + count > VMEM_BYTES
                or model["program_sha256"] != case["program_sha256"]
                or model["requires_dram"] or model["dma_bytes"]
                or model["checked_full_vmem_bytes"] != VMEM_BYTES
                or model["omitted_vmem_backgrounds"] != [90, 167]
                or len(model["samples"]) != 2):
            raise ValueError(f"Program/input/output/model mismatch: {mode}")
        c00 = sum((word & 0x7F) == 0x73 and (word >> 20) == 0xC00 and ((word >> 12) & 7) == 2
                  for (word,) in struct.iter_unpack("<I", program))
        if c00 != 2:
            raise ValueError(f"Missing two profiled C00 reads: {mode}")
        state = bytearray(b"\x5A" * VMEM_BYTES)
        state[address:address + count] = input_bytes
        prehash = sha(state)
        state[address:address + count] = expected_bytes
        posthash = sha(state)
        for sample in model["samples"]:
            if (sample["kernel_cycle_delta32_dbg1"] != case["model_dbg1_cycles"]
                    or sample["instruction_csr"] != case["model_instret"]
                    or sample["checked_window_sha256"] != case["vmem_expected_window_sha256"]):
                raise ValueError(f"Two-seed model counters/output differ: {mode}")
            if sample["omitted_vmem_fill_byte"] == 90 and (
                sample["prelaunch_full_vmem_sha256"] != prehash
                or sample["checked_full_vmem_sha256"] != posthash
            ):
                raise ValueError(f"Exact 0x5A full-VMEM proof differs: {mode}")
        rows.append({
            "mode": mode, "program": blob(args.out_dir, f"{mode}/program.bin", program),
            "input_window": blob(args.out_dir, f"{mode}/input-window.bin", input_bytes),
            "expected_window": blob(args.out_dir, f"{mode}/expected-window.bin", expected_bytes),
            "vmem_byte": address, "vmem_window_bytes": count,
            "prelaunch_full_vmem_sha256": prehash,
            "postlaunch_full_vmem_sha256": posthash,
            "model_receipt_sha256": sha(model_path.read_bytes()),
            "model_dbg1_cycles": case["model_dbg1_cycles"],
            "model_instret": case["model_instret"],
            "source_valid_macs": case.get("source_valid_mac_count", 0),
            "issued_macs": case.get("issued_mac_count", 0),
            "source_valid_vpu_lane_ops": case.get("valid_vpu_lane_ops", 0),
            "issued_vpu_lane_ops": case.get("issued_vpu_lane_ops", 0),
        })
    manifest = {
        "schema": "atlas.firesim.u250_compiler_unit_isolates_packet.v1",
        "unit_source_manifest_sha256": UNIT_SHA,
        "vpu_source_manifest_sha256": VPU_SHA,
        "selected_rtl_revision": unit["selected_rtl_revision"],
        "compiler_pass": unit["compiler_pass"],
        "vmem_fill_byte_each_case": 90,
        "vmem_bytes": VMEM_BYTES,
        "imem_limit_bytes": 65536,
        "atlas_dma_bytes": 0,
        "cases": rows,
    }
    path = args.out_dir / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"packet": str(path), "sha256": sha(path.read_bytes()),
                      "cases": [x["mode"] for x in rows]}))


if __name__ == "__main__":
    main()
