#!/usr/bin/env python3
"""Validate a staged U250 bitstream against Vivado DRC, timing, and source."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


PART = "xcu250-figd2104-2L-e"
HEADER_SHA = "9224ed63f2a7ccb587c47f58dab46deeae1959cc7debaaf4e9f3c2b585ac690d"
DRIVER_SHA = "c9769d71d10ac5c465e36b5bdd60ff7c2d49772dac159a7522e969a52aaae5a3"
DDR3_SHA = "6b8b98ee152a5e5c325a3bddc73a5ba06e484ca4ab7201442ca0f4f6164bc431"
SOURCE_SV_SHA = "5d4645bacd5fd31360fd4c9c4292cbd7eaa3e9c7a5e90fbeab5056d175b671e4"


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def timing(path: Path) -> dict:
    report = path.read_text(errors="replace")
    if "All user specified timing constraints are met." not in report:
        raise ValueError("Vivado did not declare routed timing met")
    rows = [line.split() for line in report.splitlines()
            if re.match(r"^\s*-?\d+\.\d+\s+-?\d+\.\d+\s+\d+\s+\d+\s+-?\d+\.\d+", line)]
    if not rows:
        raise ValueError("No routed WNS/TNS/WHS/THS row")
    values = rows[0]
    result = {"wns": float(values[0]), "tns": float(values[1]),
              "whs": float(values[4]), "ths": float(values[5])}
    if result["wns"] < 0 or result["tns"] < 0 or result["whs"] < 0 or result["ths"] < 0:
        raise ValueError(f"Routed timing did not close: {result}")
    return result


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--mhz", type=int, choices=(15, 25, 50), required=True)
    p.add_argument("--bitstream", type=Path, required=True)
    p.add_argument("--bitgen-log", type=Path, required=True)
    p.add_argument("--timing-report", type=Path, required=True)
    p.add_argument("--source-manifest", type=Path, required=True)
    p.add_argument("--clock-xci", type=Path, required=True)
    p.add_argument("--as3-source", required=True)
    p.add_argument("--full-build-exit", default="pending")
    p.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    source_lines = args.source_manifest.read_text().splitlines()
    if (f"target_host_mhz={args.mhz}" not in source_lines
            or f"source_sv_sha256={SOURCE_SV_SHA}" not in source_lines):
        raise ValueError("Source SV or requested host clock changed")
    clock_xci = args.clock_xci.read_text()
    if not re.search(r'"CLKOUT1_REQUESTED_OUT_FREQ":\s*\[\s*\{\s*"value":\s*"'
                     + str(args.mhz) + r'"', clock_xci):
        raise ValueError("Generated clock IP does not use requested host MHz")
    log = args.bitgen_log.read_text(errors="replace")
    if ("Bitgen Completed Successfully." not in log
            or "write_bitstream completed successfully" not in log
            or any(line.startswith("ERROR:") for line in log.splitlines())):
        raise ValueError("Vivado bitgen did not complete cleanly")
    drc = re.findall(r"DRC finished with (\d+) Errors, (\d+) Warnings", log)
    if not drc or int(drc[-1][0]) != 0:
        raise ValueError("Vivado bitstream DRC has errors or was not run")
    data = args.bitstream.read_bytes()
    if len(data) < 50_000_000 or PART.encode() not in data[:8192]:
        raise ValueError("U250 bitstream part/size mismatch")
    receipt = {
        "schema": "atlas.firesim.u250_bitstream_receipt.v1",
        "configuration_id": f"ee290-pinned-u250-{args.mhz}mhz-15event-profiled",
        "artifact_kind": "physical_u250_fpga_bitstream",
        "hardware_run_status": "not_programmed",
        "target_part": PART, "vivado_version": "2023.1",
        "fpga_host_clock_target_mhz": args.mhz,
        "simulated_target_clock_hz": 500_000_000,
        "bitstream_file": args.bitstream.name,
        "bitstream_bytes": len(data),
        "bitstream_sha256": hashlib.sha256(data).hexdigest(),
        "as3_bitstream_source": args.as3_source,
        "drc": {"errors": int(drc[-1][0]), "warnings": int(drc[-1][1])},
        "post_route_timing_ns": timing(args.timing_report),
        "bitgen_completed": True,
        "full_build_exit_at_receipt": args.full_build_exit,
        "files_sha256": {path.name: file_sha(path) for path in
                         (args.bitgen_log, args.timing_report, args.source_manifest,
                          args.clock_xci)},
        "goldengate_header_sha256": HEADER_SHA,
        "source_sv_sha256": SOURCE_SV_SHA,
        "driver_sha256": DRIVER_SHA,
        "ddr3_timing_sha256": DDR3_SHA,
        "memory_path_id": "chiptop0_serialtl_chiptop1_axi_fased_ddr3_sg093_500mhz_6b8b98ee152a",
        "counter_events": 15,
        "atlas_rtl_unchanged": True,
        "measured_u250_performance": None,
    }
    args.output.write_text(json.dumps(receipt, indent=2) + "\n")


if __name__ == "__main__":
    main()
