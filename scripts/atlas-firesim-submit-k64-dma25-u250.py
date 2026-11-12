#!/usr/bin/env python3
"""Queue the unchanged compiler K64 DRAM control on a routed DMA25 U250."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path

import yaml


TASK_TMP = Path("/scratch/agustin/chipyard/tasks/atlas-firesim-u250/.tmp")
DEPLOY = TASK_TMP / "build-source/sims/firesim/deploy"
HOST = TASK_TMP / "u250-runtime/k64-dram-host.riscv"
HOST_SHA = "c79787334ebb925ded72ddf1217decf01b997815c105e3cfc474afb4c8725da9"
SOURCE = Path("/scratch/agustin/merlin/tasks/smolvla-compiler-utilization-20261111/merlin/examples/atlas/whole-model/fixtures/expert_down_k64_dram/sparse_loader.json")
SOURCE_SHA = "82e290c4c94f9dca8d9f5f29ec96922dee13be09eaf7763f556198992978cee7"
HWDB_KEY = "atlas_ee290_u250_15mhz_dma25"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--package-manifest", type=Path, required=True)
    p.add_argument("--submit", action="store_true")
    args = p.parse_args()
    if sha(HOST) != HOST_SHA or sha(SOURCE) != SOURCE_SHA:
        raise ValueError("Pinned K64 compiler source/host differs")
    package = json.loads(args.package_manifest.read_text())
    if (package["schema"] != "atlas.firesim.u250_dma25_queue_package.v1"
            or package["observer_events"] != 25
            or package["fpga_host_clock_hz"] != 15000000
            or package["target_clock_hz"] != 500000000
            or package["timing"]["setup_wns_ns"] < 0
            or package["timing"]["hold_whs_ns"] < 0):
        raise ValueError("DMA25 bitstream package is unqualified")
    for label, row in package["files"].items():
        path = Path(row["path"])
        if sha(path) != row["sha256"]:
            raise ValueError(f"DMA25 package file changed: {label}")
    bit_tar = Path(package["files"]["bitstream_tar"]["path"])
    drv_tar = Path(package["files"]["driver_tar"]["path"])
    hwdb = Path(package["files"]["hwdb"]["path"])
    workload = "atlas-k64-dram-dma25"
    workload_file = DEPLOY / "workloads" / f"{workload}.json"
    config_file = DEPLOY / "config_runtime.yaml"
    current = yaml.safe_load(config_file.read_text())
    if (current["target_config"]["default_hw_config"]
            not in ("atlas_ee290_u250_15mhz", HWDB_KEY)
            or current["run_farm"]["recipe_arg_overrides"]["run_farm_hosts_to_use"]
            != [{"localhost": "one_fpgas_spec"}]
            or current["autocounter"]["read_rate"] != 1000
            or current["host_debug"]["zero_out_dram"] is not False):
        raise ValueError("Garden U250 runtime config changed")
    current["target_config"]["default_hw_config"] = HWDB_KEY
    plusargs = current["target_config"]["plusarg_passthrough"].split()
    maxargs = [x for x in plusargs if x.startswith("+max-cycles=")]
    profileargs = [x for x in plusargs if x.startswith("+profile-interval=")]
    if len(maxargs) != 1 or len(profileargs) > 1:
        raise ValueError("Unexpected FireSim runtime cycle/profile argument")
    plusargs.remove(maxargs[0])
    for x in profileargs:
        plusargs.remove(x)
    plusargs.extend(("+max-cycles=100000000", "+profile-interval=10000"))
    current["target_config"]["plusarg_passthrough"] = " ".join(plusargs)
    current["workload"]["workload_name"] = workload_file.name
    current["workload"]["terminate_on_completion"] = True
    if not args.submit:
        print(json.dumps({"preflight": "passed", "host_sha256": HOST_SHA,
                          "bit_sha256": package["files"]["bit"]["sha256"],
                          "bit_tar_sha256": package["files"]["bitstream_tar"]["sha256"],
                          "plusargs": current["target_config"]["plusarg_passthrough"]}))
        return
    workload_file.write_text(json.dumps({
        "benchmark_name": workload, "common_bootbinary": HOST.name,
        "common_rootfs": None,
        "common_simulation_outputs": ["uartlog", "AUTOCOUNTERFILE*.csv", "memory_stats*.csv"],
    }, indent=2) + "\n")
    config_file.write_text(yaml.safe_dump(current, sort_keys=False))
    cmd = [
        "firesim-queue", "runworkload-full", "--background", "--priority", "0",
        "--project", "atlas-ee290-u250", "--chipyard", str(TASK_TMP / "build-source"),
        "--workload", workload, "--bootbinary", HOST.name, "--stage-from", str(HOST),
        "--hw-config", HWDB_KEY, "--hwdb-config-artifact", str(hwdb),
        "--committed-file", str(HOST), HOST_SHA,
        "--committed-file", str(bit_tar), package["files"]["bitstream_tar"]["sha256"],
        "--committed-file", str(drv_tar), package["files"]["driver_tar"]["sha256"],
        "--consumed-slot", "sim_slot_0", f"{workload}0-{HOST.name}",
        "--hwdb-local-uri", "bitstream_tar", bit_tar.as_uri(), "firesim.tar.gz",
        "--hwdb-local-uri", "driver_tar", drv_tar.as_uri(), "driver-bundle.tar.gz",
        "--timeout", "900",
    ]
    env = {k: v for k, v in os.environ.items() if k not in ("HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK")}
    subprocess.run(cmd, env=env, check=True)


if __name__ == "__main__":
    main()
