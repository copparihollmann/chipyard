#!/usr/bin/env python3
"""Write FASED DDR3 overrides for the pinned 16 GiB, 4-rank host at 500 MHz.

The vintage FireSim runtime-config generator fails while constructing the
platform shim. This reproduces its DramCommon.setDependentRegisters mapping
from the bundled Micron JSON and emits explicit driver plusargs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--micron-json", type=Path, required=True)
    parser.add_argument("--plusargs-out", type=Path, required=True)
    parser.add_argument("--manifest-out", type=Path, required=True)
    args = parser.parse_args()
    raw = args.micron_json.read_bytes()
    device = json.loads(raw)["sg093"]["x8"]
    period_ps = 2000  # 500 MHz ChipTop1 uniform bus frequency.

    def tck(name: str) -> int:
        field = device[name]
        if field["units"] == "tCK":
            return field["value"]
        if field["units"] == "ps":
            return (field["value"] + period_ps - 1) // period_ps
        raise ValueError(f"Unexpected {name} unit: {field['units']}")

    cas = tck("CL_TIME")
    if cas <= 4:
        raise ValueError("CAS latency outside pinned FireSim mapping")
    cwd = cas - (4 if cas > 12 else 3 if cas > 9 else 2 if cas > 7 else 1 if cas > 5 else 0)
    timings = {
        "tAL": 0,
        "tCAS": cas,
        "tCMD": 1,
        "tCWD": cwd,
        "tCCD": tck("TCCD"),
        "tFAW": tck("TFAW"),
        "tRAS": tck("TRAS_MIN"),
        "tREFI": tck("TRFC_MAX") // 9,
        "tRC": tck("TRC"),
        "tRCD": tck("TRCD"),
        "tRFC": tck("TRFC_MIN"),
        "tRRD": tck("TRRD"),
        "tRP": tck("TRP"),
        "tRTP": max(tck("TRTP"), tck("TRTP_TCK")),
        "tRTRS": 2,
        "tWR": tck("TWR"),
        "tWTR": tck("TWTR"),
    }
    # The bridge treats any explicit register override as a complete runtime
    # configuration unless this nullary plusarg permits the elaborated
    # non-timing defaults (address mapping, queues, backend latency) to stand.
    plusargs = "+mm_useHardwareDefaultRuntimeSettings_0\n"
    plusargs += "".join(f"+mm_dramTimings_{name}_0={value}\n" for name, value in timings.items())
    args.plusargs_out.write_text(plusargs)
    manifest = {
        "model": "FASED_DDR3_FRFCFS",
        "memory_size_gib": 16,
        "ranks": 4,
        "banks_per_rank": 8,
        "dram_device_density_mib": 4096,
        "dram_device_dq_width": 8,
        "bus_width_bits": 64,
        "speed_grade": "sg093",
        "memory_clock_mhz": 500,
        "scheduler_window": 8,
        "transaction_queue_depth": 8,
        "max_outstanding_reads": 32,
        "max_outstanding_writes": 32,
        "timings_target_cycles": timings,
        "non_timing_registers": "elaborated_hardware_defaults",
        "micron_json_sha256": hashlib.sha256(raw).hexdigest(),
        "plusargs_sha256": hashlib.sha256(plusargs.encode()).hexdigest(),
    }
    args.manifest_out.write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
