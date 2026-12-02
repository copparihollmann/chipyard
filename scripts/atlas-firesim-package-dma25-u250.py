#!/usr/bin/env python3
"""Package a routed 25-event U250 bitstream for Garden's guarded queue."""

from __future__ import annotations

import argparse
import hashlib
import json
import tarfile
from pathlib import Path

import yaml


TASK_TMP = Path("/scratch/agustin/chipyard/tasks/atlas-firesim-u250/.tmp")
DRIVER = TASK_TMP / "u250-queue/atlas-driver-dma25.tar.gz"
DRIVER_SHA = "df9492181e4683b24f673551f559bec0e8e6d61f8a4891837a85445518355173"
DRIVER_BINARY = TASK_TMP / "u250-runtime/FireSim-xilinx_alveo_u250.dma25"
DRIVER_BINARY_SHA = "e20284691f5e4d9270e0f8474f8e1c8bd2a627f0e42a4dc285b2990071593280"
QUINTUPLET = "xilinx_alveo_u250-firechip-FireSim-FireSimEE290TetheredConfig-FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config"
BUILD_TRIPLET = "FireSim-FireSimEE290TetheredConfig-FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bit", type=Path, required=True)
    p.add_argument("--mcs", type=Path, required=True)
    p.add_argument("--build-exit", type=Path, required=True)
    p.add_argument("--timing-receipt", type=Path, required=True,
                   help="JSON with numeric setup_wns_ns and hold_whs_ns")
    p.add_argument("--out-dir", type=Path, required=True)
    args = p.parse_args()
    for name in ("bit", "mcs", "build_exit", "timing_receipt", "out_dir"):
        setattr(args, name, getattr(args, name).resolve())
    if args.out_dir.exists():
        p.error("queue package output must be a fresh directory")
    if args.build_exit.read_text().strip() != "0":
        raise ValueError("25-event Vivado worker did not finish successfully")
    timing = json.loads(args.timing_receipt.read_text())
    if (timing["source_generated_sv_sha256"]
            != "11abaa2e0a983033ac0e5179519bfc7f35f9a3e7182b731adfdc7fb91efbf2e3"
            or timing["setup_wns_ns"] < 0 or timing["hold_whs_ns"] < 0
            or not timing["drc_complete"] or not timing["bitgen_complete"]):
        raise ValueError("Routed 25-event timing/DRC/bitgen gate failed")
    if (not args.bit.is_file() or args.bit.stat().st_size < 1000000
            or not args.mcs.is_file() or args.mcs.stat().st_size < 1000000):
        raise ValueError("25-event U250 bit/MCS output is missing or too small")
    if sha(DRIVER) != DRIVER_SHA or sha(DRIVER_BINARY) != DRIVER_BINARY_SHA:
        raise ValueError("Matched 25-event FireSim host driver differs")
    args.out_dir.mkdir(parents=True)
    metadata = args.out_dir / "metadata"
    metadata.write_text(",".join((
        f"firesim-buildquintuplet:{QUINTUPLET}",
        f"firesim-deployquintuplet:{QUINTUPLET}",
        f"firesim-buildtriplet:{BUILD_TRIPLET}",
        f"firesim-deploytriplet:{BUILD_TRIPLET}",
        "firesim-commit:245f2a9d203be685176cc01e26e28029c5593202",
        "firesim-buildmakefrag:None", "firesim-deploymakefrag:None",
    )) + "\n")
    tar_path = args.out_dir / "firesim-u250-15-dma25.tar.gz"
    with tarfile.open(tar_path, "w:gz") as archive:
        for source, name in ((args.bit, "xilinx_alveo_u250/firesim.bit"),
                             (args.mcs, "xilinx_alveo_u250/firesim.mcs"),
                             (metadata, "xilinx_alveo_u250/metadata")):
            archive.add(source, arcname=name, recursive=False)
    hwdb_path = args.out_dir / "atlas_ee290_u250_15mhz_dma25.hwdb.yaml"
    hwdb_key = "atlas_ee290_u250_15mhz_dma25"
    hwdb_path.write_text(yaml.safe_dump({hwdb_key: {
        "bitstream_tar": tar_path.as_uri(),
        "driver_tar": DRIVER.as_uri(),
        "deploy_quintuplet_override": QUINTUPLET,
        "custom_runtime_config": None,
    }}, sort_keys=False))
    manifest = {
        "schema": "atlas.firesim.u250_dma25_queue_package.v1",
        "hardware": "garden U250 Xilinx/21320733400TA BDF 42:00.0",
        "source_generated_sv_sha256": "11abaa2e0a983033ac0e5179519bfc7f35f9a3e7182b731adfdc7fb91efbf2e3",
        "observer_events": 25,
        "fpga_host_clock_hz": 15000000,
        "target_clock_hz": 500000000,
        "timing": timing,
        "files": {label: {"path": str(path), "sha256": sha(path)} for label, path in (
            ("bit", args.bit), ("mcs", args.mcs), ("bitstream_tar", tar_path),
            ("driver_tar", DRIVER), ("driver_binary", DRIVER_BINARY),
            ("hwdb", hwdb_path), ("metadata", metadata),
            ("timing_receipt", args.timing_receipt),
        )},
    }
    path = args.out_dir / "package-manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"package_manifest": str(path), "sha256": sha(path),
                      "bit_sha256": sha(args.bit), "bit_tar_sha256": sha(tar_path),
                      "hwdb_sha256": sha(hwdb_path)}))


if __name__ == "__main__":
    main()
