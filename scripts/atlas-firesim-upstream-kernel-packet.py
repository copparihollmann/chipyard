#!/usr/bin/env python3
"""Export upstream atlas-npu npu_model kernels as a FireSim calibration packet.

Run from the npu_model root (ASM_FOLDER is cwd-relative) with the model venv:

    cd /scratch/agustin/merlin/tasks/atlas-smolvla-ablations/.tmp/npu-model
    .../model-venv/bin/python <this> --out-dir <task .tmp>/upstream-kernel-packet \
        --programs ParameterizedMatmulProgram,SmolVLAMatmulKChainProgram,...

For each Program: assemble() machine words (unchanged) plus one terminating
ECALL (the npu_model ends when pc runs off the program; the RTL needs ECALL to
halt and report status 5), its memory_regions preloaded at
Program.dram_base + offset (dma.base 1 -> 0x1_0000_0000 + offset), the
npu_model (DefaultHardwareConfig, RTL numerics) cycle count, and the exact
bytes npu_model leaves at the golden_result window. The FireSim gate is
bit-equality with those npu_model bytes, not with the torch golden.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import importlib
import inspect
import json
import pkgutil
from pathlib import Path

import torch

from npu_model.configs.hardware.default import DefaultHardwareConfig
from npu_model.logging import LoggerConfig
from npu_model.simulation import Simulation
from npu_model.software.program import Program, InstantiableProgram
import npu_model.configs.programs as programs_pkg

ECALL = 0x00000073


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def find(names: set[str]) -> dict[str, type]:
    found = {}
    for info in pkgutil.iter_modules(programs_pkg.__path__):
        mod = importlib.import_module(f"npu_model.configs.programs.{info.name}")
        for cls_name, cls in inspect.getmembers(mod, inspect.isclass):
            if cls_name in names and issubclass(cls, Program) and cls.__module__ == mod.__name__ \
                    and cls not in (Program, InstantiableProgram):
                found[cls_name] = cls
    missing = names - set(found)
    if missing:
        raise SystemExit(f"programs not found: {sorted(missing)}")
    return found


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--programs", required=True)
    p.add_argument("--max-cycles", type=int, default=5_000_000)
    args = p.parse_args()
    out = args.out_dir.resolve()
    if out.exists():
        p.error("output directory must be fresh")
    out.mkdir(parents=True)
    names = args.programs.split(",")
    classes = find(set(names))
    rows = []
    for name in names:
        program = classes[name]()
        words = [w & 0xFFFFFFFF for w in program.assemble()]
        if ECALL in words:
            raise SystemExit(f"{name}: unexpected ECALL inside program")
        image = b"".join(w.to_bytes(4, "little") for w in words + [ECALL])
        if len(image) > 65536:
            raise SystemExit(f"{name}: program exceeds 64 KiB IMEM")
        regions = []
        for i, (offset, tensor) in enumerate(program.memory_regions):
            raw = tensor.contiguous().view(torch.uint8).flatten().numpy().tobytes()
            f = out / f"{name}.region{i}.bin"
            f.write_bytes(raw)
            regions.append({"offset": int(offset), "bytes": len(raw), "file": f.name, "sha256": sha(raw)})
        g_off, g_tensor = program.golden_result
        g_bytes = g_tensor.contiguous().view(torch.uint8).numel()
        config = DefaultHardwareConfig()
        config.arch_state_config = dataclasses.replace(config.arch_state_config, numerics="rtl")
        sim = Simulation(config, LoggerConfig(filename="/dev/null"), program, verbose=False)
        state = sim.core.arch_state
        try:
            sim.run(max_cycles=args.max_cycles)
            stats = sim.get_stats()
            got = state.read_dram(program.dram_base + g_off, g_bytes).cpu().numpy().tobytes()
        finally:
            state.close()
        torch_golden = g_tensor.contiguous().view(torch.uint8).flatten().numpy().tobytes()
        (out / f"{name}.program.bin").write_bytes(image)
        (out / f"{name}.npu_model_output.bin").write_bytes(got)
        rows.append({
            "program": name, "module": classes[name].__module__,
            "program_file": f"{name}.program.bin", "program_bytes": len(image),
            "program_sha256": sha(image), "assembled_words": len(words),
            "terminator": "appended ECALL 0x00000073 (host instrumentation; npu_model ends at pc>=len)",
            "dram_base": int(program.dram_base), "regions": regions,
            "output": {"offset": int(g_off), "bytes": g_bytes,
                       "file": f"{name}.npu_model_output.bin", "sha256": sha(got),
                       "equals_torch_golden": got == torch_golden},
            "npu_model": {"cycles": int(stats.cycles), "instructions": int(stats.total_instructions),
                          "runtime_errors": int(stats.runtime_errors),
                          "dma_busy": int(stats.exu_stats["DMA0"].busy_cycles),
                          "matrix0_busy": int(stats.exu_stats["Matrix0"].busy_cycles),
                          "matrix1_busy": int(stats.exu_stats["Matrix1"].busy_cycles),
                          "vector_busy": int(stats.exu_stats["Vector0"].busy_cycles)},
        })
        print(json.dumps({k: rows[-1][k] for k in ("program", "program_bytes", "npu_model")}), flush=True)
    manifest = {"schema": "atlas.firesim.upstream_kernel_packet.v1",
                "npu_model_root": str(Path.cwd()), "hardware_config": "DefaultHardwareConfig numerics=rtl",
                "kernels": rows}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


if __name__ == "__main__":
    main()
