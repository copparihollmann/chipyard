#!/usr/bin/env python3
"""Queue one vision q_proj variant (or the DRAM reach probe) on the DMA25 U250 image.

The queue's overlay reaches the task-local ``config_runtime.yaml`` through a
symlink, so variants must be submitted one at a time: this script refuses to
rewrite the runtime config while any Atlas queue job from this task is QUEUED
or RUNNING.
"""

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
HWDB_KEY = "atlas_ee290_u250_15mhz_dma25"
# FireSim +max-cycles is counted in a 5x slower base clock on this harness:
# max-cycles=100M timed out at 499,999,997 target cycles in jobs 4051/4067.
MAX_CYCLES = 300_000_000
AUTOCOUNTER_READ_RATE = 10_000


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def busy_atlas_jobs() -> list[str]:
    out = subprocess.run(["firesim-queue", "status"], text=True, check=True,
                         stdout=subprocess.PIPE).stdout
    return [line for line in out.splitlines()
            if "atlas-" in line and ("QUEUED" in line or "RUNNING" in line)]


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--package-manifest", type=Path, required=True)
    p.add_argument("--elf", type=Path, required=True)
    p.add_argument("--elf-receipt", type=Path, required=True)
    p.add_argument("--submit", action="store_true")
    p.add_argument("--max-cycles", type=int, default=MAX_CYCLES,
                   help="FireSim +max-cycles (32-bit; tethered image counts 5x target cycles, "
                        "EE290Sim 1x); 0 omits it")
    p.add_argument("--timeout", type=int, default=900, help="queue RUNNING-phase wall cap (s)")
    p.add_argument("--autocounter-read-rate", type=int, default=AUTOCOUNTER_READ_RATE)
    p.add_argument("--workload-suffix", default="", help="distinguishes app-whole packages")
    p.add_argument("--priority", type=int, choices=(0, 5), default=0,
                   help="queue tier; 5 (normal) avoids starvation behind steady normal-tier jobs")
    args = p.parse_args()
    elf = args.elf.resolve()
    receipt = json.loads(args.elf_receipt.read_text())
    schema = receipt.get("schema")
    probes = {"atlas.firesim.dram_reach_probe_elf.v1": "dram-reach-probe",
              "atlas.firesim.coherence_probe_elf.v1": "coherence-probe",
              "atlas.firesim.app_whole_runner_elf.v1": "app-whole",
              "atlas.firesim.k64_control_elf.v1": "k64-dram",
              "atlas.firesim.upstream_kernel_host_elf.v1": "upstream-kernels"}
    if (schema != "atlas.firesim.vision_qproj_host_elf.v1" and schema not in probes) \
            or receipt["elf_sha256"] != sha(elf):
        raise ValueError("host ELF differs from its build receipt")
    probe = schema in probes
    variant = probes[schema] if probe else receipt["variant"]
    package = json.loads(args.package_manifest.read_text())
    images = {"atlas.firesim.u250_dma25_queue_package.v1": (25, HWDB_KEY),
              "atlas.firesim.u250_ee290sim_queue_package.v1": (41, "atlas_ee290sim_u250_15mhz")}
    if package["schema"] not in images:
        raise ValueError("unknown queue package schema")
    events, hwdb_key = images[package["schema"]]
    if (package.get("hwdb_key", hwdb_key) != hwdb_key
            or package["observer_events"] != events
            or package["fpga_host_clock_hz"] != 15000000
            or package["target_clock_hz"] != 500000000
            or package["timing"]["setup_wns_ns"] < 0
            or package["timing"]["hold_whs_ns"] < 0):
        raise ValueError("DMA25 bitstream package is unqualified")
    for label, row in package["files"].items():
        if sha(Path(row["path"])) != row["sha256"]:
            raise ValueError(f"DMA25 package file changed: {label}")
    bit_tar = Path(package["files"]["bitstream_tar"]["path"])
    drv_tar = Path(package["files"]["driver_tar"]["path"])
    hwdb = Path(package["files"]["hwdb"]["path"])
    tag = "ee290sim" if hwdb_key.startswith("atlas_ee290sim") else "dma25"
    workload = (f"atlas-{variant}{args.workload_suffix}-{tag}" if probe
                else f"atlas-vision-qproj-{variant}-{tag}")
    workload_file = DEPLOY / "workloads" / f"{workload}.json"
    config_file = DEPLOY / "config_runtime.yaml"
    current = yaml.safe_load(config_file.read_text())
    if (current["target_config"]["default_hw_config"]
            not in ("atlas_ee290_u250_15mhz", HWDB_KEY, "atlas_ee290sim_u250_15mhz")
            or current["run_farm"]["recipe_arg_overrides"]["run_farm_hosts_to_use"]
            != [{"localhost": "one_fpgas_spec"}]
            or current["autocounter"]["read_rate"] not in (1000, 10_000, 100_000)
            or current["host_debug"]["zero_out_dram"] is not False):
        raise ValueError("Garden U250 runtime config changed")
    current["target_config"]["default_hw_config"] = hwdb_key
    current["autocounter"]["read_rate"] = args.autocounter_read_rate
    plusargs = [x for x in current["target_config"]["plusarg_passthrough"].split()
                if not x.startswith(("+max-cycles=", "+profile-interval="))]
    if args.max_cycles >= 1 << 32:
        raise ValueError("+max-cycles is parsed as 32-bit (job 4151 wrapped 6e9 to 1.705e9); "
                         "use 0 to omit it and rely on HTIF exit plus the queue timeout")
    if args.max_cycles:
        plusargs.append(f"+max-cycles={args.max_cycles}")
    plusargs.append("+profile-interval=10000")
    current["target_config"]["plusarg_passthrough"] = " ".join(plusargs)
    current["workload"]["workload_name"] = workload_file.name
    current["workload"]["terminate_on_completion"] = True
    summary = {"variant": variant, "workload": workload, "elf_sha256": receipt["elf_sha256"],
               "program_sha256": receipt.get("program_sha256"),
               "bit_sha256": package["files"]["bit"]["sha256"],
               "plusargs_tail": plusargs[-2:], "autocounter_read_rate": args.autocounter_read_rate}
    if not args.submit:
        print(json.dumps({"preflight": "passed", **summary}))
        return
    busy = busy_atlas_jobs()
    if busy:
        raise SystemExit("refusing to rewrite shared runtime config while Atlas jobs are pending:\n"
                         + "\n".join(busy))
    workload_file.write_text(json.dumps({
        "benchmark_name": workload, "common_bootbinary": elf.name,
        "common_rootfs": None,
        "common_simulation_outputs": ["uartlog", "AUTOCOUNTERFILE*.csv", "memory_stats*.csv"],
    }, indent=2) + "\n")
    config_file.write_text(yaml.safe_dump(current, sort_keys=False))
    cmd = [
        "firesim-queue", "runworkload-full", "--background", "--priority", str(args.priority),
        "--project", "atlas-ee290-u250", "--chipyard", str(TASK_TMP / "build-source"),
        "--workload", workload, "--bootbinary", elf.name, "--stage-from", str(elf),
        "--hw-config", hwdb_key, "--hwdb-config-artifact", str(hwdb),
        "--committed-file", str(elf), receipt["elf_sha256"],
        "--committed-file", str(bit_tar), package["files"]["bitstream_tar"]["sha256"],
        "--committed-file", str(drv_tar), package["files"]["driver_tar"]["sha256"],
        "--consumed-slot", "sim_slot_0", f"{workload}0-{elf.name}",
        "--hwdb-local-uri", "bitstream_tar", bit_tar.as_uri(), "firesim.tar.gz",
        "--hwdb-local-uri", "driver_tar", drv_tar.as_uri(), "driver-bundle.tar.gz",
        "--timeout", str(args.timeout),
    ]
    env = {k: v for k, v in os.environ.items()
           if k not in ("HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK")}
    print(json.dumps(summary))
    subprocess.run(cmd, env=env, check=True)


if __name__ == "__main__":
    main()
