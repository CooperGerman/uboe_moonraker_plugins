# /// script
# requires-python = ">=3.12"
# dependencies = []
#
# [tool.orcaslicer.plugin]
# name = "Uboe Extrusion Samples"
# description = "Adds extrusion sample points to exported G-code for Uboe spool analysis."
# author = "Uboe S.A.S"
# version = "1.0.0"
# ///
# Copyright 2025 Uboe S.A.S.
# SPDX-License-Identifier: MIT
"""Generate the Uboe extrusion sample marker in exported G-code."""

import json
import re

import orca


UBOE_METADATA = re.compile(r"^\s*;\s*UBOE_METADATA\b")
EXTR_ID = re.compile(r"\bEXTR_ID\s*[:=]\s*([0-9]+)")
VOLUME = re.compile(r"\bV\s*[:=]\s*([^\s]+)")
BEFORE_LAYER_CHANGE = re.compile(
    r"\bBEFORE_LAYER_CHANGE\b[^\n\r]*\bHEIGHT\s*=\s*([0-9]+(?:\.[0-9]+)?)\s*LAYER\s*=\s*([0-9]+)"
)
M73 = re.compile(r"\bM73\b(?:[^\n\r]*\bP([0-9]+(?:\.[0-9]+)?))?[^\n\r]*\bR([0-9]+(?:\.[0-9]+)?)")
SAMPLE_MARKER = re.compile(r"^\s*;\s*UBOE_EXTRUSION_SAMPLE_POINTS\s*:")


def add_sample_points(content):
    lines = content.splitlines(keepends=True)
    if any(SAMPLE_MARKER.match(line) for line in lines):
        raise ValueError(
            "UBOE_EXTRUSION_SAMPLE_POINTS already exists; disable the legacy post-processing script "
            "and any duplicate plugin before exporting."
        )

    points = []
    last_progress = None
    last_remaining = None
    current_layer = None
    for line_number, line in enumerate(lines, start=1):
        m73_match = M73.search(line)
        if m73_match:
            last_progress = float(m73_match.group(1)) if m73_match.group(1) else 0.0
            last_remaining = float(m73_match.group(2))
        layer_match = BEFORE_LAYER_CHANGE.search(line)
        if layer_match:
            current_layer = int(layer_match.group(2))
        if not UBOE_METADATA.search(line):
            continue

        extr_id = EXTR_ID.search(line)
        volume = VOLUME.search(line)
        if extr_id is None or volume is None:
            missing = [name for name, match in (("EXTR_ID", extr_id), ("V", volume)) if match is None]
            raise ValueError(f"line {line_number}: UBOE_METADATA is missing {', '.join(missing)}: {line.rstrip()!r}")
        if current_layer is None:
            raise ValueError(f"line {line_number}: no preceding BEFORE_LAYER_CHANGE LAYER value: {line.rstrip()!r}")
        if last_remaining is None:
            raise ValueError(f"line {line_number}: no preceding M73 R value: {line.rstrip()!r}")
        try:
            volume_value = float(volume.group(1))
        except ValueError as error:
            raise ValueError(f"line {line_number}: invalid UBOE_METADATA volume: {line.rstrip()!r}") from error
        points.append({
            "line_number": line_number,
            "extr_id": int(extr_id.group(1)),
            "extruded_volume_mm3": volume_value,
            "minutes_remaining": last_remaining,
            "progress_percent": last_progress,
            "layer": current_layer,
        })

    if not points:
        raise ValueError("no UBOE_METADATA records found")
    block_end = next((index for index, line in enumerate(lines) if line.strip() == "; EXECUTABLE_BLOCK_END"), None)
    if block_end is None:
        raise ValueError("'; EXECUTABLE_BLOCK_END' not found")

    insertion_line = block_end + 1
    for point in points:
        if point["line_number"] > insertion_line:
            point["line_number"] += 1
    ending = "\r\n" if lines[block_end].endswith("\r\n") else "\n"
    if not lines[block_end].endswith(("\n", "\r")):
        lines[block_end] += ending
    lines.insert(block_end + 1, f"; UBOE_EXTRUSION_SAMPLE_POINTS: {json.dumps(points)}{ending}")
    return "".join(lines)


class UboeExtrusionSamples(orca.slicing.SlicingPipelineCapabilityBase):
    def get_name(self):
        return "Uboe Extrusion Samples"

    def execute(self, ctx):
        if ctx.step != orca.slicing.Step.psGCodePostProcess:
            return orca.ExecutionResult.success()
        if not ctx.gcode_path:
            return orca.ExecutionResult.failure(orca.PluginResult.RecoverableError, "No G-code path was provided.")
        try:
            with open(ctx.gcode_path, "r", encoding="utf-8", newline="") as source:
                result = add_sample_points(source.read())
            with open(ctx.gcode_path, "w", encoding="utf-8", newline="") as destination:
                destination.write(result)
        except (OSError, ValueError) as error:
            return orca.ExecutionResult.failure(
                orca.PluginResult.RecoverableError, f"{ctx.gcode_path}: {error}"
            )
        return orca.ExecutionResult.success("Uboe extrusion sample points added.")


@orca.plugin
class UboeExtrusionSamplesPlugin(orca.base):
    def register_capabilities(self):
        orca.register_capability(UboeExtrusionSamples)
