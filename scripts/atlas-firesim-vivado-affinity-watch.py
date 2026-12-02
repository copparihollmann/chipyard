#!/usr/bin/env python3
"""Keep isolated U250 Vivado implementation children on 12 CPUs each.

Vivado's run manager can enlarge the affinity of a spawned impl_1 process
even when its parent was started with taskset. This watcher repairs only
Vivado threads whose cwd is one of this task's three impl_1 directories.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path


CPU_SETS = {
    50: set(range(0, 12)),
    25: set(range(12, 24)),
    15: set(range(24, 32)) | set(range(48, 52)),
}


def active_jobs(root: Path) -> set[int]:
    return {mhz for mhz in CPU_SETS
            if (root / f"u250_{mhz}" / "resume.exit").read_text().strip() == "running"}


def repair(root: Path, active: set[int]) -> list[dict]:
    expected = {
        str(root / f"u250_{mhz}" / "build/vivado_proj/firesim.runs/impl_1"): mhz
        for mhz in active
    }
    events = []
    for process in Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if (process / "comm").read_text().strip() != "vivado":
                continue
            mhz = expected.get(os.readlink(process / "cwd"))
            if mhz is None:
                continue
            changed = []
            for thread in (process / "task").iterdir():
                tid = int(thread.name)
                before = os.sched_getaffinity(tid)
                if before != CPU_SETS[mhz]:
                    os.sched_setaffinity(tid, CPU_SETS[mhz])
                    changed.append({"tid": tid, "before": sorted(before)})
            if changed:
                events.append({"timestamp": time.time(), "mhz": mhz,
                               "pid": int(process.name), "changed_threads": changed,
                               "after": sorted(CPU_SETS[mhz])})
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
    return events


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-root", required=True, type=Path)
    parser.add_argument("--interval-seconds", type=float, default=10.0)
    parser.add_argument("--timeout-seconds", type=float, default=43200.0)
    args = parser.parse_args()
    root = args.task_root.resolve()
    if root.name != "atlas-firesim-u250" or root.parent.name != "tasks":
        raise ValueError("Expected the isolated as3 Atlas FireSim task root")
    if not 1 <= args.interval_seconds <= 60 or args.timeout_seconds <= 0:
        raise ValueError("Invalid watcher interval or timeout")
    started = time.monotonic()
    while time.monotonic() - started < args.timeout_seconds:
        active = active_jobs(root)
        if not active:
            print(json.dumps({"status": "all_jobs_finished", "timestamp": time.time()}), flush=True)
            return
        for event in repair(root, active):
            print(json.dumps(event, sort_keys=True), flush=True)
        time.sleep(args.interval_seconds)
    raise TimeoutError("Vivado affinity watch timed out while jobs were active")


if __name__ == "__main__":
    main()
