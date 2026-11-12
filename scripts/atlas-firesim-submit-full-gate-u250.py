#!/usr/bin/env python3
"""Submit a pinned profiled full-gate host through Garden's U250 queue."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
from pathlib import Path

import yaml


TASK_TMP = Path("/scratch/agustin/chipyard/tasks/atlas-firesim-u250/.tmp")
QUEUE = TASK_TMP / "u250-queue"
RUNTIME = TASK_TMP / "u250-runtime"
DEPLOY = TASK_TMP / "build-source/sims/firesim/deploy"
PINNED = {
    "bitstream_tar": (QUEUE / "firesim-u250-15.tar.gz", "496b57557b0672b1f6df77c26b72899441759ee78e8090eba59b1e4e3eaae1b9"),
    "driver_tar": (QUEUE / "atlas-driver-15.tar.gz", "4f6007301a2ebe098b1ad26df0438afe84feb8b824469ac9f994184461720216"),
    "hwdb": (QUEUE / "atlas_ee290_u250_15mhz.hwdb.yaml", "57d012aa3032738f105e2f3d2d017fb01abe9c9316935d9f0ca4a98b5c8218ee"),
}
VARIANTS = {
    "prefix2": {
        "groups": 2,
        "host": "full-gate-2-host.v2.riscv",
        "host_sha": "b8d890e500068f80d518f97818b034cff81b4279d3368cb4bea7b17439dd6ac6",
        "source_sha": "90aec8edf6aded8a7de086343989f0199a8e2709c1a1824bbd42f9796da85ab4",
        "max_cycles": 40000000,
    },
    "full32": {
        "groups": 32,
        "host": "full-gate-32-host.v2.riscv",
        "host_sha": "42aa992ecd46249047de9a9aaaa220ce9b538c7098c252792828834a9507f997",
        "source_sha": "58b792bdc6e6f45f6cd4d22880836c2c81a615ef62a0798ef19bcd85d5273670",
        "max_cycles": 100000000,
    },
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("variant", choices=tuple(VARIANTS))
    parser.add_argument("--submit", action="store_true", help="perform queue submission after preflight")
    args = parser.parse_args()
    variant = VARIANTS[args.variant]
    host = RUNTIME / variant["host"]
    source = host.with_suffix(".c")
    receipt = source.with_suffix(".receipt.json")
    if sha(host) != variant["host_sha"] or sha(source) != variant["source_sha"]:
        raise ValueError("Compiled Rocket host or source changed")
    generation = json.loads(receipt.read_text())
    if (generation["source_sha256"] != variant["source_sha"]
            or generation["groups"] != variant["groups"]
            or generation["atlas_dma_bytes"] != 0):
        raise ValueError("Host source generation receipt changed")
    for key, (path, expected) in PINNED.items():
        if sha(path) != expected:
            raise ValueError(f"Pinned U250 {key} changed")
    workload = f"atlas-full-gate-{args.variant}"
    workload_file = DEPLOY / "workloads" / f"{workload}.json"
    config_file = DEPLOY / "config_runtime.yaml"
    current = yaml.safe_load(config_file.read_text())
    if (current["target_config"]["default_hw_config"] != "atlas_ee290_u250_15mhz"
            or current["run_farm"]["recipe_arg_overrides"]["run_farm_hosts_to_use"]
            != [{"localhost": "one_fpgas_spec"}]
            or current["autocounter"]["read_rate"] != 1000
            or current["host_debug"]["zero_out_dram"] is not False):
        raise ValueError("Garden queue runtime configuration changed")
    plusargs = current["target_config"]["plusarg_passthrough"].split()
    maxargs = [arg for arg in plusargs if arg.startswith("+max-cycles=")]
    if len(maxargs) != 1:
        raise ValueError("Expected exactly one FireSim target-cycle cap")
    plusargs.remove(maxargs[0])
    plusargs.append(f"+max-cycles={variant['max_cycles']}")
    current["target_config"]["plusarg_passthrough"] = " ".join(plusargs)
    current["workload"]["workload_name"] = workload_file.name
    current["workload"]["terminate_on_completion"] = True
    workload_json = {
        "benchmark_name": workload,
        "common_bootbinary": host.name,
        "common_rootfs": None,
        "common_simulation_outputs": ["uartlog", "AUTOCOUNTERFILE*.csv", "memory_stats*.csv"],
    }
    if args.submit:
        workload_file.write_text(json.dumps(workload_json, indent=2) + "\n")
        config_file.write_text(yaml.safe_dump(current, sort_keys=False))
    else:
        print(json.dumps({"preflight": "passed", "variant": args.variant, "host_sha256": sha(host),
                          "workload": workload, "max_cycles_plusarg": variant["max_cycles"]}))
        return
    cmd = [
        "firesim-queue", "runworkload-full", "--background", "--priority", "0",
        "--project", "atlas-ee290-u250", "--chipyard", str(TASK_TMP / "build-source"),
        "--workload", workload, "--bootbinary", host.name, "--stage-from", str(host),
        "--hw-config", "atlas_ee290_u250_15mhz", "--hwdb-config-artifact", str(PINNED["hwdb"][0]),
        "--committed-file", str(host), variant["host_sha"],
        "--committed-file", str(PINNED["bitstream_tar"][0]), PINNED["bitstream_tar"][1],
        "--committed-file", str(PINNED["driver_tar"][0]), PINNED["driver_tar"][1],
        "--consumed-slot", "sim_slot_0", f"{workload}0-{host.name}",
        "--hwdb-local-uri", "bitstream_tar", PINNED["bitstream_tar"][0].as_uri(), "firesim.tar.gz",
        "--hwdb-local-uri", "driver_tar", PINNED["driver_tar"][0].as_uri(), "driver-bundle.tar.gz",
        "--timeout", "900",
    ]
    env = {key: value for key, value in os.environ.items()
           if key not in ("HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK")}
    subprocess.run(cmd, env=env, check=True)


if __name__ == "__main__":
    main()
