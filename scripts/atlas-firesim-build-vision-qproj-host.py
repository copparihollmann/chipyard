#!/usr/bin/env python3
"""Link a qualified full-size vision Rocket host with pinned Baremetal-IDE.

The checked ELF uses the same pinned Glossy startup, HTIF, and 0x80000000
entry contract as the already proved K64 U250 host. Every declared DDR3
window must be covered by file-backed PT_LOAD bytes before the ELF can run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path


IDE_REVISION = "6e01715bea3e4a4015138e9583e40caa08205408"
TOOLCHAIN = Path("/scratch2/agustin/chipyard/.conda-env/riscv-tools/bin")


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(argv: list[str], env: dict[str, str] | None = None) -> str:
    result = subprocess.run(argv, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, check=True, env=env)
    return result.stdout


def program_headers(elf: Path) -> list[tuple[int, int, int]]:
    out = run(["readelf", "-Wl", str(elf)])
    rows = []
    for line in out.splitlines():
        fields = line.split()
        if fields and fields[0] == "LOAD":
            # Type, Offset, VirtAddr, PhysAddr, FileSiz, MemSiz, Flags, Align.
            if len(fields) < 7:
                raise ValueError("malformed ELF PT_LOAD header")
            addr, size, memsize = (int(fields[j], 16) for j in (3, 4, 5))
            rows.append((addr, addr + size, addr + memsize))
    if not rows:
        raise ValueError("ELF has no PT_LOAD segments")
    return rows


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--host-source", type=Path, required=True)
    p.add_argument("--host-assembly", type=Path, required=True)
    p.add_argument("--host-source-receipt", type=Path, required=True)
    p.add_argument("--ide-source", type=Path, required=True)
    p.add_argument("--build-dir", type=Path, required=True)
    p.add_argument("--out-elf", type=Path, required=True)
    p.add_argument("--out-receipt", type=Path, required=True)
    args = p.parse_args()
    for path in (args.out_elf, args.out_receipt):
        if path.exists():
            p.error(f"output already exists: {path}")
    packet = json.loads(args.manifest.read_text())
    source_receipt = json.loads(args.host_source_receipt.read_text())
    status = packet.get("qualification_status", "")
    if (not status.startswith(("QUALIFIED", "TWO_SEED_EXACT_NPU_MODEL")) or "PENDING" in status
            or packet.get("model_proof_scope", "").startswith("unprofiled")):
        raise ValueError("profiled vision packet lacks two-seed model qualification")
    variant = packet["variants"][source_receipt["variant"]]
    if (source_receipt["packet_sha256"] != sha(args.manifest)
            or source_receipt["source_sha256"] != sha(args.host_source)
            or source_receipt["assembly_sha256"] != sha(args.host_assembly)
            or source_receipt["program_sha256"] != variant["program_sha256"]):
        raise ValueError("vision host source or packet changed")
    revision = run(["git", "-C", str(args.ide_source), "rev-parse", "HEAD"]).strip()
    if revision != IDE_REVISION:
        raise ValueError("Baremetal-IDE source differs from taped-out Chipyard submodule")
    env = dict(os.environ)
    env["PATH"] = f"{TOOLCHAIN}:{env.get('PATH', '')}"
    run(["cmake", "-S", str(args.ide_source), "-B", str(args.build_dir),
         "-DCHIP=default", "-DCMAKE_BUILD_TYPE=Release",
         f"-DCMAKE_TOOLCHAIN_FILE={args.ide_source / 'riscv-gcc.cmake'}"], env)
    run(["cmake", "--build", str(args.build_dir), "--target", "glossy", "-j4"], env)
    gcc = TOOLCHAIN / "riscv64-unknown-elf-gcc"
    cmd = [str(gcc), "-march=rv64imafd", "-mabi=lp64d", "-mcmodel=medany",
           "-O1", "-static", "-nostartfiles", "-specs=nosys.specs",
           f"-Wl,-T,{args.ide_source / 'glossy/glossy.ld'}"]
    for row in source_receipt["link_sections"]:
        if not re.fullmatch(r"\.dram_vision_(input_[0-3]|output|status)", row["section"]):
            raise ValueError("unexpected DDR3 linker section")
        cmd.append(f"-Wl,--section-start={row['section']}=0x{row['address']:x}")
    gb = args.build_dir
    cmd += ["-o", str(args.out_elf), str(args.host_source), str(args.host_assembly),
            "-Wl,--whole-archive", str(gb / "glossy/libglossy.a"),
            "-Wl,--no-whole-archive", str(gb / "platform/default/libchip-config.a"),
            str(gb / "driver/htif/libhtif.a"),
            str(gb / "driver/rocket-chip/rocketcore/librocketcore.a"),
            str(gb / "driver/rocket-chip/clint/libclint.a"),
            str(gb / "driver/rocket-chip/plic/libplic.a")]
    run(cmd, env)
    header = run(["readelf", "-h", str(args.out_elf)])
    if "Entry point address:               0x80000000" not in header:
        raise ValueError("Rocket host entry is not 0x80000000")
    symbols = run([str(TOOLCHAIN / "riscv64-unknown-elf-nm"), str(args.out_elf)])
    if not all(re.search(rf"\b{name}$", symbols, re.M)
               for name in ("_start", "main", "tohost", "fromhost")):
        raise ValueError("Glossy startup/HTIF symbols missing")
    segments = program_headers(args.out_elf)
    expected_regions = [(w["address"], w["address"] + w["bytes"], w["name"])
                        for w in packet["dram_windows"]]
    expected_regions += [(packet["expected_output"]["address"],
                          packet["expected_output"]["address"] + packet["expected_output"]["bytes"],
                          "output-sentinel"),
                         (packet["status_word"]["address"],
                          packet["status_word"]["address"] + packet["status_word"]["bytes"],
                          "status-zero")]
    for lo, hi, name in expected_regions:
        if not any(seg_lo <= lo and hi <= seg_hi for seg_lo, seg_hi, _ in segments):
            raise ValueError(f"DDR3 region missing from file-backed PT_LOAD: {name}")
    if not any(lo == 0x80000000 and mem_hi < 0x90000000
               for lo, _, mem_hi in segments):
        raise ValueError("Rocket host ELF overlaps DDR3 operand windows")
    receipt = {
        "schema": "atlas.firesim.vision_qproj_host_elf.v1",
        "packet_sha256": sha(args.manifest),
        "variant": source_receipt["variant"],
        "program_sha256": source_receipt["program_sha256"],
        "host_source_receipt_sha256": sha(args.host_source_receipt),
        "ide_revision": revision,
        "ide_glossy_linker_sha256": sha(args.ide_source / "glossy/glossy.ld"),
        "elf_sha256": sha(args.out_elf),
        "elf_bytes": args.out_elf.stat().st_size,
        "entry": 0x80000000,
        "file_backed_segments": [{"start": lo, "file_end": hi, "mem_end": mem_hi}
                                 for lo, hi, mem_hi in segments],
        "verified_ddr3_regions": [{"name": name, "start": lo, "end": hi}
                                   for lo, hi, name in expected_regions],
    }
    args.out_receipt.write_text(json.dumps(receipt, indent=2) + "\n")
    print(json.dumps({"elf": str(args.out_elf), "sha256": receipt["elf_sha256"],
                      "regions": len(expected_regions)}))


if __name__ == "__main__":
    main()
