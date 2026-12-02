#!/usr/bin/env python3
"""Export a pinned, exact-state Rocket host packet for the connected MLP tile.

Atlas instructions come exclusively from the compiler manifest. This script
reuses independently checked source operands and obtains every expected
intermediate from the pinned two-seed model's exported VMEM states.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from pathlib import Path


VMEM_BYTES = 1 << 20
IMEM_BYTES = 1 << 16
SOURCE_PACKET_SHA = ""  # Supplied by --source-manifest and recorded in the output.


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def checked_blob(root: Path, row: dict) -> bytes:
    relative = Path(row["file"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"Unsafe source packet path: {relative}")
    raw = (root / relative).read_bytes()
    if len(raw) != row["bytes"] or sha(raw) != row["sha256"]:
        raise ValueError(f"Source packet blob changed: {relative}")
    return raw


def put(root: Path, relative: str, raw: bytes) -> dict:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return {"file": relative, "bytes": len(raw), "sha256": sha(raw)}


def output_regions(index: int) -> list[tuple[str, int, int]]:
    if index == 0:
        return [("activation_fp8_cache", 0xC0800, 23 * 1024)]
    if index == 65:
        return [("down_output", 0xC0000, 2048)]
    stage = index - 1
    return [
        ("gate_output", 0x9BC00, 2048),
        ("up_output", 0x9C400, 2048),
        ("product_output", 0x9CC00 + 2048 * stage, 2048),
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-manifest", required=True, type=Path)
    parser.add_argument("--compiled-dir", required=True, type=Path)
    parser.add_argument("--model-receipt", required=True, type=Path)
    parser.add_argument("--export-receipt", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args()
    if args.out_dir.exists():
        parser.error("packet output directory must be fresh")

    source = json.loads(args.source_manifest.read_text())
    compiled_path = args.compiled_dir / "manifest.json"
    compiled = json.loads(compiled_path.read_text())
    model = json.loads(args.model_receipt.read_text())
    exported = json.loads(args.export_receipt.read_text())
    states = json.loads((args.state_dir / "manifest.json").read_text())
    if exported != model:
        raise ValueError("Fresh two-seed state export differs from pinned model receipt")
    if (len(source["phases"]) != 66 or len(model["runs"]) != 2
            or model["runs"][0] != model["runs"][1]
            or len(model["runs"][0]) != 66
            or len(states["phase_states"]) != 66
            or model["initial_vmem_fill_byte"] != 0xCD
            or model["requires_dram"] or model["dma_instruction_count"]
            or model["target_cycles_sum_excluding_uploads"] != 206572
            or model["source_useful_mac_count"] != 96468992
            or model["compiled_manifest_sha256"] != sha(compiled_path.read_bytes())
            or source["source_fixture_sha256"] != model["source_fixture_sha256"]
            or source["source_abi_sha256"] != model["source_abi_sha256"]
            or states["compiled_manifest_sha256"] != model["compiled_manifest_sha256"]
            or states["seed"] != 317
            or states["vmem_bytes_per_image"] != VMEM_BYTES):
        raise ValueError("Connected MLP source, compilation, or model contract changed")

    args.out_dir.mkdir(parents=True)
    expected = bytearray(b"\xCD" * VMEM_BYTES)
    rows = []
    for index, (old, proof, state) in enumerate(zip(
        source["phases"], model["runs"][0], states["phase_states"], strict=True
    )):
        phase = proof["phase"]
        if old["phase"] != phase or state["phase"] != phase:
            raise ValueError(f"Phase order mismatch at {index}")
        program = (args.compiled_dir / phase / "program.bin").read_bytes()
        if (sha(program) != proof["program_sha256"]
                or sha(program) != compiled["images"][phase]["program_sha256"]
                or len(program) % 4 or len(program) > IMEM_BYTES):
            raise ValueError(f"Compiler binary mismatch: {phase}")
        c00_reads = sum(
            (word & 0x7F) == 0x73 and (word >> 20) == 0xC00 and ((word >> 12) & 7) == 2
            for (word,) in struct.iter_unpack("<I", program)
        )
        if c00_reads != 2:
            raise ValueError(f"Missing exact profiled C00 markers: {phase}")
        prefix = f"{index:03d}_{phase}"
        program_row = put(args.out_dir, f"programs/{prefix}.bin", program)
        writes = []
        for write in old["writes"]:
            raw = checked_blob(args.source_manifest.parent, write)
            address = write["physical_address"]
            if address % 4 or len(raw) % 4 or address < 0 or address + len(raw) > VMEM_BYTES:
                raise ValueError(f"Unaligned/out-of-range VMEM upload: {phase}")
            expected[address:address + len(raw)] = raw
            item = put(args.out_dir, f"writes/{prefix}_{write['label']}.bin", raw)
            writes.append({"label": write["label"], "vmem_byte": address, **item})

        pre = (args.state_dir / state["prelaunch_path"]).read_bytes()
        if (len(pre) != VMEM_BYTES or pre != expected
                or sha(pre) != state["prelaunch_sha256"]
                or sha(pre) != proof["prelaunch_full_vmem_sha256"]):
            raise ValueError(f"Prelaunch exact 1 MiB state differs: {phase}")
        post = (args.state_dir / state["postlaunch_path"]).read_bytes()
        if (len(post) != VMEM_BYTES or sha(post) != state["postlaunch_sha256"]
                or sha(post) != proof["full_vmem_sha256"]):
            raise ValueError(f"Postlaunch model state differs: {phase}")
        outputs = []
        for label, address, count in output_regions(index):
            raw = post[address:address + count]
            expected[address:address + count] = raw
            item = put(args.out_dir, f"expected/{prefix}_{label}.bin", raw)
            outputs.append({"label": label, "vmem_byte": address, **item})
        old_output = old["expected_output"]
        raw = checked_blob(args.source_manifest.parent, old_output)
        if (raw != post[old_output["physical_address"]:
                         old_output["physical_address"] + len(raw)]
                or sha(raw) != proof["output_sha256"]):
            raise ValueError(f"Independent source output oracle differs: {phase}")
        if expected != post:
            first = next(i for i, (a, b) in enumerate(zip(expected, post, strict=True)) if a != b)
            raise ValueError(f"Undeclared VMEM mutation at {first:#x}: {phase}")
        rows.append({
            "phase": phase, "program": program_row,
            "writes": writes, "expected_outputs": outputs,
            "prelaunch_full_vmem_sha256": proof["prelaunch_full_vmem_sha256"],
            "postlaunch_full_vmem_sha256": proof["full_vmem_sha256"],
            "target_cycles_dbg1_model": proof["target_cycles_dbg1"],
            "instret_model": proof["instret"],
        })

    packet = {
        "schema": "atlas.firesim.connected_mlp_compiler_prefetch_host_packet.v1",
        "source_packet_sha256": sha(args.source_manifest.read_bytes()),
        "compiler_manifest_sha256": sha(compiled_path.read_bytes()),
        "model_receipt_sha256": sha(args.model_receipt.read_bytes()),
        "fresh_export_receipt_sha256": sha(args.export_receipt.read_bytes()),
        "state_manifest_sha256": sha((args.state_dir / "manifest.json").read_bytes()),
        "source_fixture_sha256": model["source_fixture_sha256"],
        "quantization_id": model["quantization_id"],
        "initial_vmem_fill_byte": 0xCD,
        "vmem_bytes": VMEM_BYTES,
        "imem_limit_bytes": IMEM_BYTES,
        "target_cycles_dbg1_model_sum": 206572,
        "source_useful_mac_count": 96468992,
        "nominal_mxu0_mac_per_cycle": 1024,
        "requires_dram": False,
        "atlas_dma_bytes": 0,
        "phases": rows,
    }
    manifest = args.out_dir / "manifest.json"
    manifest.write_text(json.dumps(packet, indent=2) + "\n")
    print(json.dumps({"packet": str(manifest), "sha256": sha(manifest.read_bytes()),
                      "phases": len(rows), "blob_bytes": sum(p.stat().st_size for p in args.out_dir.rglob("*.bin")),
                      "target_cycles_dbg1_model_sum": 206572}))


if __name__ == "__main__":
    main()
