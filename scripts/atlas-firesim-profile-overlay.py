#!/usr/bin/env python3
"""Add passive Atlas ROI events to a pinned FireSim FIRRTL elaboration.

This operates on generated collateral. It never edits the Atlas source or any
functional output. The raw observer starts after the first compiler-inserted
C00 read and includes the cycle of the second C00 read. On the pinned K32
image, that raw count is one idle tail cycle longer than the DBG1 delta.
Receipts retain the raw values, then remove one from the ROI and idle bin 0
only after exactly two markers and independent DBG1 parity are checked.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path


AUTOCNTR = "midas.targetutils.AutoCounterFirrtlAnnotation"
BRIDGE = "firesim.lib.bridgeutils.BridgeAnnotation"
ACCUMULATE = {"class": "midas.targetutils.PerfCounterOps$Accumulate$"}
MODULE_START = "  module AtlasCore :"
MODULE_END = re.compile(r"^  (?:module|extmodule) [A-Za-z0-9_]+ :", re.MULTILINE)
INSERT_AFTER = "    mreg.reset <= reset\n"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def and_all(terms: list[str]) -> str:
    expr = terms[0]
    for term in terms[1:]:
        expr = f"and({expr}, {term})"
    return expr


def build_run_bank() -> tuple[list[str], list[tuple[str, str]]]:
    """Passive counters gated only by Atlas execution, not by the C00 ROI.

    The C00 ROI register clears whenever Atlas halts, so a whole application
    of many unprofiled launches never opens it. These events accumulate over
    every launch: run cycles, launch starts, the eight MXU0/MXU1/VPU busy
    combinations while running, and every Atlas DMA A/D handshake (32-byte
    beats) whether or not Atlas is executing. They only read existing signals.
    """
    lines = [
        "    reg atlas_run_prev : UInt<1>, clock with :",
        '      reset => (reset, UInt<1>("h0"))',
        "    atlas_run_prev <= csrfile.io.execRun",
        "    node atlas_run_cycles_ev = csrfile.io.execRun",
        "    node atlas_run_starts_ev = and(csrfile.io.execRun, not(atlas_run_prev))",
    ]
    events = [("atlas_run_cycles_ev", "atlas_run_cycles"), ("atlas_run_starts_ev", "atlas_run_starts")]
    busy = ("mxu0.io.computeBusy", "mxu1.io.computeBusy", "vpu.io.busy")
    for bin_id in range(8):
        terms = ["csrfile.io.execRun"] + [
            f'eq({sig}, UInt<1>("h{(bin_id >> bit) & 1}"))' for bit, sig in enumerate(busy)]
        lines.append(f"    node atlas_run_bin_{bin_id}_ev = {and_all(terms)}")
        events.append((f"atlas_run_bin_{bin_id}_ev", f"atlas_run_bin_{bin_id}"))
    lines += [
        "    node atlas_all_dma_a_fire = and(io.dmaTL.a.valid, io.dmaTL.a.ready)",
        "    node atlas_all_dma_d_fire = and(io.dmaTL.d.valid, io.dmaTL.d.ready)",
        'node atlas_all_dma_get32_ev = and(atlas_all_dma_a_fire, eq(io.dmaTL.a.bits.opcode, UInt<3>("h4")))',
        'node atlas_all_dma_put32_ev = and(atlas_all_dma_a_fire, eq(io.dmaTL.a.bits.opcode, UInt<3>("h0")))',
        'node atlas_all_dma_d_data_ev = and(atlas_all_dma_d_fire, eq(io.dmaTL.d.bits.opcode, UInt<3>("h1")))',
        'node atlas_all_dma_d_ack_ev = and(atlas_all_dma_d_fire, eq(io.dmaTL.d.bits.opcode, UInt<3>("h0")))',
        "node atlas_all_dma_err_ev = or(and(atlas_all_dma_a_fire, or(or(neq(io.dmaTL.a.bits.size, "
        'UInt<4>("h5")), neq(bits(io.dmaTL.a.bits.address, 4, 0), UInt<5>("h0"))), and(neq('
        'io.dmaTL.a.bits.opcode, UInt<3>("h4")), neq(io.dmaTL.a.bits.opcode, UInt<3>("h0"))))), '
        "and(atlas_all_dma_d_fire, or(io.dmaTL.d.bits.denied, io.dmaTL.d.bits.corrupt)))",
        "node atlas_all_dma_command_ev = dma.io.command.valid",
    ]
    lines = [l if l.startswith("    ") else "    " + l for l in lines]
    events += [("atlas_all_dma_get32_ev", "atlas_all_dma_get32"),
               ("atlas_all_dma_put32_ev", "atlas_all_dma_put32"),
               ("atlas_all_dma_d_data_ev", "atlas_all_dma_d_access_ack_data"),
               ("atlas_all_dma_d_ack_ev", "atlas_all_dma_d_access_ack"),
               ("atlas_all_dma_err_ev", "atlas_all_dma_errors"),
               ("atlas_all_dma_command_ev", "atlas_all_dma_command")]
    return lines, events


def build_observer(dma_events: bool = False, run_bank: bool = False) -> tuple[str, list[tuple[str, str]]]:
    lines = [
        "    reg atlas_profile_active : UInt<1>, clock with :",
        '      reset => (reset, UInt<1>("h0"))',
        "    node atlas_profile_c00_read = " + and_all([
            "csrfile.io.execRun",
            "csrfile.io.csr.valid",
            'eq(csrfile.io.csr.addr, UInt<12>("hc00"))',
            'eq(csrfile.io.csr.op, UInt<3>("h2"))',
        ]),
        "    atlas_profile_active <= mux(csrfile.io.execRun, "
        "xor(atlas_profile_active, atlas_profile_c00_read), UInt<1>(\"h0\"))",
        "    node atlas_profile_roi_cycles = atlas_profile_active",
    ]
    events: list[tuple[str, str]] = [
        ("atlas_profile_roi_cycles", "atlas_roi_cycles"),
        ("atlas_profile_c00_read", "atlas_roi_c00_markers"),
    ]
    busy = (
        "mxu0.io.computeBusy",
        "mxu1.io.computeBusy",
        "vpu.io.busy",
    )
    for bin_id in range(8):
        conditions = ["atlas_profile_active"]
        for bit, signal in enumerate(busy):
            conditions.append(f'eq({signal}, UInt<1>("h{(bin_id >> bit) & 1}"))')
        name = f"atlas_profile_bin_{bin_id}"
        lines.append(f"    node {name} = {and_all(conditions)}")
        events.append((name, f"atlas_bin_{bin_id}"))
    for name, signal in (
        ("mxu0_data_busy", "mxu0.io.dataBusy"),
        ("mxu1_data_busy", "mxu1.io.dataBusy"),
        ("mxu0_cmd_issue", "mxu0.io.cmd.valid"),
        ("mxu1_cmd_issue", "mxu1.io.cmd.valid"),
        ("vpu_cmd_issue", "vpu.io.cmd.valid"),
    ):
        node = f"atlas_profile_{name}"
        lines.append(f"    node {node} = and(atlas_profile_active, {signal})")
        events.append((node, f"atlas_{name}"))
    if dma_events:
        # Native Atlas DMA TileLink uses one 32-byte A beat per request.
        # Count accepted requests and responses within the same C00 ROI as
        # the compute histogram; bad size/address/opcode/response flags are
        # separate fail-closed diagnostic events.
        lines.extend([
            "    node atlas_profile_dma_a_fire = " + and_all([
                "atlas_profile_active", "io.dmaTL.a.valid", "io.dmaTL.a.ready"]),
            "    node atlas_profile_dma_d_fire = " + and_all([
                "atlas_profile_active", "io.dmaTL.d.valid", "io.dmaTL.d.ready"]),
        ])
        for name, expression in (
            ("dma_a_get32", 'eq(io.dmaTL.a.bits.opcode, UInt<3>("h4"))'),
            ("dma_a_put32", 'eq(io.dmaTL.a.bits.opcode, UInt<3>("h0"))'),
            ("dma_a_bad_size", 'neq(io.dmaTL.a.bits.size, UInt<4>("h5"))'),
            ("dma_a_bad_align", 'neq(bits(io.dmaTL.a.bits.address, 4, 0), UInt<5>("h0"))'),
            ("dma_a_other_opcode", and_all([
                'neq(io.dmaTL.a.bits.opcode, UInt<3>("h4"))',
                'neq(io.dmaTL.a.bits.opcode, UInt<3>("h0"))'])),
        ):
            node = f"atlas_profile_{name}"
            lines.append(f"    node {node} = and(atlas_profile_dma_a_fire, {expression})")
            events.append((node, f"atlas_{name}"))
        for name, expression in (
            ("dma_d_access_ack_data", 'eq(io.dmaTL.d.bits.opcode, UInt<3>("h1"))'),
            ("dma_d_access_ack", 'eq(io.dmaTL.d.bits.opcode, UInt<3>("h0"))'),
            ("dma_d_denied", "io.dmaTL.d.bits.denied"),
            ("dma_d_corrupt", "io.dmaTL.d.bits.corrupt"),
        ):
            node = f"atlas_profile_{name}"
            lines.append(f"    node {node} = and(atlas_profile_dma_d_fire, {expression})")
            events.append((node, f"atlas_{name}"))
        node = "atlas_profile_dma_command"
        lines.append(f"    node {node} = and(atlas_profile_active, dma.io.command.valid)")
        events.append((node, "atlas_dma_command"))
    if run_bank:
        extra_lines, extra_events = build_run_bank()
        lines += extra_lines
        events += extra_events
    return "\n".join(lines) + "\n", events


def instrument(firrtl: str, annotations: list[dict], clean: bool = False,
               dma_events: bool = False, run_bank: bool = False,
               topology: str = "tethered") -> tuple[str, list[dict], dict]:
    if firrtl.count(MODULE_START) != 1:
        raise ValueError("Expected one AtlasCore module")
    start = firrtl.index(MODULE_START)
    remainder = firrtl[start + len(MODULE_START):]
    next_module = MODULE_END.search(remainder)
    if next_module is None:
        raise ValueError("AtlasCore module has no following module boundary")
    end = start + len(MODULE_START) + next_module.start()
    module = firrtl[start:end]
    for required in (
        "inst csrfile of CSRFile_1",
        "inst mxu0 of SystolicArrayTop",
        "inst mxu1 of InnerProductTreesTop",
        "inst vpu of VectorEngineTop",
        INSERT_AFTER,
    ):
        if required not in module:
            raise ValueError(f"Missing pinned AtlasCore structure: {required.strip()}")
    if "atlas_profile_active" in module:
        raise ValueError("FIRRTL is already instrumented")
    if (dma_events or run_bank) and ("inst dma of DmaEngine" not in module or "dmaTL : { a :" not in module):
        raise ValueError("Pinned Atlas DMA TileLink interface is absent")
    if topology == "tethered" and (firrtl.count("  module ChipTop :") != 1
                                   or firrtl.count("  module ChipTop_1 :") != 1):
        raise ValueError("Expected taped-out ChipTop0 and bringup-host ChipTop1")
    if topology == "direct" and (firrtl.count("  module ChipTop :") != 1
                                 or "  module ChipTop_1 :" in firrtl):
        raise ValueError("Expected a single EE290SimConfig ChipTop")
    if "  module SerialRAM :" in firrtl:
        # Direct topology: the harness SerialRAM is the TSI-to-TileLink loader
        # on the chip's client-only SerialTL; it must hold no memory.
        sr_start = firrtl.index("  module SerialRAM :")
        sr_end = MODULE_END.search(firrtl, sr_start + 10).start()
        if topology != "direct" or re.search(r"(?m)^\s+(?:mem|smem|cmem) ", firrtl[sr_start:sr_end]):
            raise ValueError("Untimed SerialRAM memory is present in the target")

    fased = [
        a for a in annotations
        if a.get("class") == BRIDGE
        and a.get("widgetClass") == "midas.models.FASEDMemoryTimingModel"
    ]
    if len(fased) != 1:
        raise ValueError(f"Expected one FASED bridge, found {len(fased)}")
    if "~FireSim|FASEDBridge" != fased[0].get("target"):
        raise ValueError("Unexpected FASED bridge target")

    kept = [a for a in annotations if a.get("class") != AUTOCNTR]
    if clean:
        return firrtl, kept, {
            "variant": "clean",
            "window_id": "atlas.dbg1_c00_delta32.v1",
            "event_labels": [],
            "removed_upstream_cover_counters": len(annotations) - len(kept),
            "fased_bridge_present": True,
            "traffic_reaches_bridge": False,
        }

    observer, events = build_observer(dma_events=dma_events, run_bank=run_bank)
    if module.count(INSERT_AFTER) != 1:
        raise ValueError("AtlasCore observer insertion point is not unique")
    module = module.replace(INSERT_AFTER, INSERT_AFTER + observer)
    output_firrtl = firrtl[:start] + module + firrtl[end:]

    # The upstream property library emits thousands of unrelated cover events.
    # Keep the model small and the measurement scope explicit.
    for node, label in events:
        kept.append({
            "class": AUTOCNTR,
            "target": f"~FireSim|AtlasCore>{node}",
            "clock": "~FireSim|AtlasCore>clock",
            "reset": "~FireSim|AtlasCore>reset",
            "label": label,
            "description": ("Atlas run bank: execution-gated or ungated DMA"
                            if label.startswith(("atlas_run_", "atlas_all_"))
                            else "Atlas compiler-profile C00-to-C00 ROI"),
            "opType": ACCUMULATE,
            "coverGenerated": False,
        })
    metadata = {
        "variant": "profiled",
        "window_id": "atlas.profile_c00_pair_raw.v1",
        "corrected_window_id": "atlas.dbg1_c00_delta32.v1",
        "boundary_correction": "exclude_one_idle_tail_C00_cycle_from_bin0",
        "bin_bits": {"0": "MXU0 computeBusy", "1": "MXU1 computeBusy", "2": "VPU busy"},
        "event_labels": [label for _, label in events],
        "dma_event_semantics": ({
            "a_beat_bytes": 32,
            "a_get_opcode": 4, "a_put_full_opcode": 0,
            "d_access_ack_data_opcode": 1, "d_access_ack_opcode": 0,
            "window": "first to second compiler C00 read, raw extra idle tail removed only from ROI bin0",
            "request_bytes": "32 * accepted A Get/PutFull beats; useful payload may be lower",
        } if dma_events else None),
        "run_bank": ({
            "gating": "csrfile.io.execRun for run cycles/starts/bins; DMA A/D handshakes ungated",
            "purpose": "accumulate across every Atlas launch for unprofiled whole-application runs",
        } if run_bank else None),
        "topology": topology,
        "removed_upstream_cover_counters": len(annotations) - len(kept) + len(events),
        "fased_bridge_present": True,
        "traffic_reaches_bridge": False,
    }
    return output_firrtl, kept, metadata


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--firrtl-in", type=Path, required=True)
    parser.add_argument("--annotations-in", type=Path, required=True)
    parser.add_argument("--firrtl-out", type=Path, required=True)
    parser.add_argument("--annotations-out", type=Path, required=True)
    parser.add_argument("--manifest-out", type=Path, required=True)
    parser.add_argument("--clean", action="store_true", help="Strip upstream cover counters without adding Atlas observers")
    parser.add_argument("--dma-events", action="store_true", help="Add passive 32-byte Atlas DMA A/D ROI handshake events")
    parser.add_argument("--run-bank", action="store_true",
                        help="Add execution-gated busy bins and ungated DMA handshake counters")
    parser.add_argument("--topology", choices=("tethered", "direct"), default="tethered")
    args = parser.parse_args()
    for source, dest in (
        (args.firrtl_in, args.firrtl_out),
        (args.annotations_in, args.annotations_out),
    ):
        if source.resolve() == dest.resolve():
            raise ValueError("Input and output paths must differ")
    firrtl_raw = args.firrtl_in.read_bytes()
    annotations_raw = args.annotations_in.read_bytes()
    output_firrtl, output_annotations, metadata = instrument(
        firrtl_raw.decode("utf-8"), json.loads(annotations_raw), clean=args.clean,
        dma_events=args.dma_events, run_bank=args.run_bank, topology=args.topology
    )
    firrtl_bytes = output_firrtl.encode("utf-8")
    annotation_bytes = (json.dumps(output_annotations, indent=2) + "\n").encode()
    args.firrtl_out.write_bytes(firrtl_bytes)
    args.annotations_out.write_bytes(annotation_bytes)
    metadata.update({
        "firrtl_input_sha256": sha256(firrtl_raw),
        "annotations_input_sha256": sha256(annotations_raw),
        "firrtl_output_sha256": sha256(firrtl_bytes),
        "annotations_output_sha256": sha256(annotation_bytes),
    })
    args.manifest_out.write_text(json.dumps(metadata, indent=2) + "\n")


if __name__ == "__main__":
    main()
