#!/usr/bin/env python3
"""Package the FireSimEE290SimConfig U250 bitstream for Garden's guarded queue.

Primary measurement image: upstream EE290SimConfig (direct AXI4 memory port ->
FASED DDR3 FRFCFS16GBQuadRank), passive 41-event observer (25 C00-ROI events
plus the launch-accumulating run bank). Rejects missing build.exit=0,
negative setup/hold, incomplete DRC/bitgen/MCS, changed generated SV or a
driver that differs from the Golden Gate build.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tarfile
from pathlib import Path

import yaml


SV_SHA = "caedc6d578414279f81a6cef6a734b34138e2e845acdc22bfd31996262cbf3ba"
DRIVER_BINARY_SHA = "6bbc4edf6551ab8c16abb29a9e2d3a9bac8ce5b4eeb6d672ce470c76a7abcbc1"
HEADER_SHA = "1b4440863db9827e3ed53e6d8bc661ee0f8f5270ab8a975cdbc39d02bb8a3fc6"
QUINTUPLET = ("xilinx_alveo_u250-firechip-FireSim-FireSimEE290SimConfig-"
              "FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config")
TRIPLET = "FireSim-FireSimEE290SimConfig-FRFCFS16GBQuadRank_WithAutoCounter_BaseXilinxAlveoU250Config"
HWDB_KEY = "atlas_ee290sim_u250_15mhz"


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as s:
        for chunk in iter(lambda: s.read(1 << 24), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("bit", "mcs", "build-exit", "timing-receipt", "driver-tar", "driver-binary",
                 "const-header", "overlay-manifest", "out-dir"):
        p.add_argument(f"--{name}", type=Path, required=True)
    args = p.parse_args()
    for name in vars(args):
        setattr(args, name, getattr(args, name).resolve())
    if args.out_dir.exists():
        p.error("queue package output must be a fresh directory")
    if args.build_exit.read_text().strip() != "0":
        raise ValueError("Vivado worker did not finish successfully")
    timing = json.loads(args.timing_receipt.read_text())
    if (timing["source_generated_sv_sha256"] != SV_SHA or timing["setup_wns_ns"] < 0
            or timing["hold_whs_ns"] < 0 or timing.get("setup_tns_ns", 0) < 0
            or timing.get("hold_ths_ns", 0) < 0 or not timing["drc_complete"]
            or timing["bitstream_drc"]["errors"] != 0 or not timing["bitgen_complete"]
            or not timing["mcs_write_cfgmem_complete"] or timing["target_config"] != "FireSimEE290SimConfig"):
        raise ValueError("Routed timing/DRC/bitgen/MCS gate failed")
    if sha(args.bit) != timing["bit_sha256"] or sha(args.mcs) != timing["mcs_sha256"]:
        raise ValueError("bit/MCS differ from the timing receipt")
    if sha(args.driver_binary) != DRIVER_BINARY_SHA or sha(args.const_header) != HEADER_SHA:
        raise ValueError("driver/header differ from the Golden Gate build")
    with tarfile.open(args.driver_tar) as t:
        member = t.extractfile("FireSim-xilinx_alveo_u250")
        if hashlib.sha256(member.read()).hexdigest() != DRIVER_BINARY_SHA:
            raise ValueError("driver tar holds a different driver binary")
    overlay = json.loads(args.overlay_manifest.read_text())
    if len(overlay["event_labels"]) != 41 or overlay["topology"] != "direct" or not overlay.get("run_bank"):
        raise ValueError("observer is not the 41-event direct-topology run-bank variant")
    args.out_dir.mkdir(parents=True)
    metadata = args.out_dir / "metadata"
    metadata.write_text(",".join((
        f"firesim-buildquintuplet:{QUINTUPLET}", f"firesim-deployquintuplet:{QUINTUPLET}",
        f"firesim-buildtriplet:{TRIPLET}", f"firesim-deploytriplet:{TRIPLET}",
        "firesim-commit:245f2a9d203be685176cc01e26e28029c5593202",
        "firesim-buildmakefrag:None", "firesim-deploymakefrag:None")) + "\n")
    tar_path = args.out_dir / "firesim-u250-15-ee290sim.tar.gz"
    with tarfile.open(tar_path, "w:gz") as archive:
        for source, name in ((args.bit, "xilinx_alveo_u250/firesim.bit"),
                             (args.mcs, "xilinx_alveo_u250/firesim.mcs"),
                             (metadata, "xilinx_alveo_u250/metadata")):
            archive.add(source, arcname=name, recursive=False)
    hwdb_path = args.out_dir / f"{HWDB_KEY}.hwdb.yaml"
    hwdb_path.write_text(yaml.safe_dump({HWDB_KEY: {
        "bitstream_tar": tar_path.as_uri(), "driver_tar": args.driver_tar.as_uri(),
        "deploy_quintuplet_override": QUINTUPLET, "custom_runtime_config": None}}, sort_keys=False))
    manifest = {
        "schema": "atlas.firesim.u250_ee290sim_queue_package.v1",
        "backend": "firesim_ee290sim_direct_axi4",
        "hwdb_key": HWDB_KEY,
        "hardware": "garden U250 Xilinx/21320733400TA BDF 42:00.0",
        "target_config": "FireSimEE290SimConfig",
        "memory_path": "Atlas/Shuttle -> SBUS (256-bit, TLBroadcast) -> MBUS -> AXI4 mem port -> FASED DDR3",
        "source_generated_sv_sha256": SV_SHA,
        "observer_events": 41,
        "fpga_host_clock_hz": 15_000_000, "target_clock_hz": 500_000_000,
        "timing": timing,
        "files": {label: {"path": str(path), "sha256": sha(path)} for label, path in (
            ("bit", args.bit), ("mcs", args.mcs), ("bitstream_tar", tar_path),
            ("driver_tar", args.driver_tar), ("driver_binary", args.driver_binary),
            ("const_header", args.const_header), ("hwdb", hwdb_path), ("metadata", metadata),
            ("timing_receipt", args.timing_receipt), ("overlay_manifest", args.overlay_manifest))},
    }
    path = args.out_dir / "package-manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(json.dumps({"package_manifest": str(path), "sha256": sha(path), "bit_sha256": sha(args.bit),
                      "bit_tar_sha256": sha(tar_path), "hwdb_sha256": sha(hwdb_path)}))


if __name__ == "__main__":
    main()
