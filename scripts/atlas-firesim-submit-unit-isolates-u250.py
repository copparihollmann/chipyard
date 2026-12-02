#!/usr/bin/env python3
"""Submit SHA-pinned compiler MXU1/VPU isolates through Garden U250 queue."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path

import yaml


TMP = Path("/scratch/agustin/chipyard/tasks/atlas-firesim-u250/.tmp")
DEPLOY = TMP / "build-source/sims/firesim/deploy"
QUEUE = TMP / "u250-queue"
HOST = TMP / "u250-runtime/unit-isolates-mxu1-vpu-host.riscv"
SOURCE = TMP / "u250-runtime/unit-isolates-mxu1-vpu-host.c"
PACKET = TMP / "unit-isolates-packet/manifest.json"
PIN = {
    PACKET: "9c6daab0da99309e2e0428f8682e1ee41d70355a8f3a003804f13ddf150c3bd6",
    SOURCE: "449cc11eafd9f79311c3deb346584ee867aeddda396d6827985c9d2b3a6ac9a3",
    HOST: "a046219f962c12426ebc52f779c30034a85eb8e136414debfcde6fdba8247928",
    QUEUE / "firesim-u250-15.tar.gz": "496b57557b0672b1f6df77c26b72899441759ee78e8090eba59b1e4e3eaae1b9",
    QUEUE / "atlas-driver-15.tar.gz": "4f6007301a2ebe098b1ad26df0438afe84feb8b824469ac9f994184461720216",
    QUEUE / "atlas_ee290_u250_15mhz.hwdb.yaml": "57d012aa3032738f105e2f3d2d017fb01abe9c9316935d9f0ca4a98b5c8218ee",
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--submit", action="store_true")
    args = p.parse_args()
    for path, expected in PIN.items():
        if sha(path) != expected:
            raise ValueError(f"Pinned U250 artifact differs: {path}")
    receipt = json.loads(SOURCE.with_suffix(".receipt.json").read_text())
    if (receipt["packet_sha256"] != PIN[PACKET]
            or receipt["source_sha256"] != PIN[SOURCE]
            or receipt["cases"] != ["mxu1", "vpu_silu"]
            or receipt["expected_dbg1_sum"] != 32551
            or receipt["expected_instret_sum"] != 2368
            or receipt["atlas_dma_bytes"] != 0):
        raise ValueError("Unit host generation receipt differs")
    workload = "atlas-unit-isolates-mxu1-vpu"
    workload_file = DEPLOY / "workloads" / f"{workload}.json"
    config_file = DEPLOY / "config_runtime.yaml"
    current = yaml.safe_load(config_file.read_text())
    if (current["target_config"]["default_hw_config"] != "atlas_ee290_u250_15mhz"
            or current["run_farm"]["recipe_arg_overrides"]["run_farm_hosts_to_use"]
            != [{"localhost": "one_fpgas_spec"}]
            or current["autocounter"]["read_rate"] != 1000
            or current["host_debug"]["zero_out_dram"] is not False):
        raise ValueError("Garden runtime queue configuration changed")
    plusargs = current["target_config"]["plusarg_passthrough"].split()
    caps = [x for x in plusargs if x.startswith("+max-cycles=")]
    if len(caps) != 1:
        raise ValueError("Expected exactly one target-cycle cap")
    plusargs.remove(caps[0]); plusargs.append("+max-cycles=60000000")
    current["target_config"]["plusarg_passthrough"] = " ".join(plusargs)
    current["workload"]["workload_name"] = workload_file.name
    current["workload"]["terminate_on_completion"] = True
    if not args.submit:
        print(json.dumps({"preflight": "passed", "host_sha256": PIN[HOST],
                          "packet_sha256": PIN[PACKET], "workload": workload}))
        return
    workload_file.write_text(json.dumps({
        "benchmark_name": workload, "common_bootbinary": HOST.name,
        "common_rootfs": None,
        "common_simulation_outputs": ["uartlog", "AUTOCOUNTERFILE*.csv", "memory_stats*.csv"],
    }, indent=2) + "\n")
    config_file.write_text(yaml.safe_dump(current, sort_keys=False))
    bit_tar = QUEUE / "firesim-u250-15.tar.gz"
    drv_tar = QUEUE / "atlas-driver-15.tar.gz"
    hwdb = QUEUE / "atlas_ee290_u250_15mhz.hwdb.yaml"
    cmd = [
        "firesim-queue", "runworkload-full", "--background", "--priority", "0",
        "--project", "atlas-ee290-u250", "--chipyard", str(TMP / "build-source"),
        "--workload", workload, "--bootbinary", HOST.name, "--stage-from", str(HOST),
        "--hw-config", "atlas_ee290_u250_15mhz", "--hwdb-config-artifact", str(hwdb),
        "--committed-file", str(HOST), PIN[HOST],
        "--committed-file", str(bit_tar), PIN[bit_tar],
        "--committed-file", str(drv_tar), PIN[drv_tar],
        "--consumed-slot", "sim_slot_0", f"{workload}0-{HOST.name}",
        "--hwdb-local-uri", "bitstream_tar", bit_tar.as_uri(), "firesim.tar.gz",
        "--hwdb-local-uri", "driver_tar", drv_tar.as_uri(), "driver-bundle.tar.gz",
        "--timeout", "900",
    ]
    env = {k: v for k, v in os.environ.items() if k not in ("HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK")}
    subprocess.run(cmd, env=env, check=True)


if __name__ == "__main__":
    main()
