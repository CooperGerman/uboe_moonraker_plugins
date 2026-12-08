#!/usr/bin/env python3
# Uboe Metadata Enrichment Plugin
#
# Backfills filament_weights/filament_name for Moonraker versions that
# predate built-in support, and provides a hook for custom gcode processors,
# without patching moonraker's file_manager/metadata.py subprocess script.
from __future__ import annotations
import sys
import os
import re
import json
import logging
import asyncio
import pathlib
import argparse
import functools
import time
from packaging.version import Version
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

if TYPE_CHECKING:
    from ..confighelper import ConfigHelper
    from ..server import Server
    from .file_manager.file_manager import FileManager

MIN_NATIVE_WEIGHT_SUPPORT = Version("0.10.0")
MIN_NATIVE_OBJ_HEIGHT = None
EXTRUSION_POINTS_REF_FIELD = "extrusion_sample_points_ref"
EXTRUSION_POINTS_REF_VERSION = 1
SAMPLE_POINTS_RE = re.compile(
    rb"^[ \t]*;[ \t]*UBOE_EXTRUSION_SAMPLE_POINTS:"
    rb"[ \t]*(\[[^\r\n]*\])[ \t]*\r?\n?$"
)

def regex_find_float(pattern: str, data: str) -> Optional[float]:
    pattern = pattern.replace(r"(%F)", r"([0-9]*\.?[0-9]+)")
    match = re.search(pattern, data)
    val: Optional[float] = None
    if match:
        try:
            val = float(match.group(1))
        except Exception:
            return None
    return val

def regex_find_floats(pattern: str, data: str) -> List[float]:
    pattern = pattern.replace(r"(%F)", r"([0-9]*\.?[0-9]+)")
    matches = re.findall(pattern, data)
    try:
        return [float(m) for m in matches]
    except Exception:
        return []


def regex_find_string(pattern: str, separators: str, data: str) -> List[str]:
    match = re.search(pattern.replace(r"(%S)", r"(.*)"), data)
    if not match or not match.group(1):
        return []
    sep_esc = re.escape(separators)
    parsed: List[str] = []
    for m in re.finditer(rf'\s*(")(?:\\"|[^"])*"\s*|[^{sep_esc}]+', match.group(1)):
        val, sep = m.group(0, 1)
        val = val.strip()
        if sep:
            val = val[1:-1].replace(rf'\{sep}', sep).strip()
        if val:
            parsed.append(val)
    return parsed

class ExtrusionSamplePoint:
	def __init__(self, line_number: int, extruded_volume_mm3: float, minutes_remaining: float, progress_percent: float, layer: int, extr_id: int):
		self.line_number = line_number
		self.extruded_volume_mm3 = extruded_volume_mm3
		self.minutes_remaining = minutes_remaining
		self.progress_percent = progress_percent
		self.layer = layer
		self.extr_id = extr_id

	def to_dict(self) -> dict:
		return self.__dict__

class ExtrusionPoints:
    def __init__(self, dict_init=None):
        self.points: list[ExtrusionSamplePoint] = []
        if dict_init is not None:
            for point_dict in dict_init:
                __temp = {}
                __temp['line_number'] = int(point_dict.get('line_number'))
                __temp['extruded_volume_mm3'] = float(point_dict.get('extruded_volume_mm3'))
                __temp['minutes_remaining'] = float(point_dict.get('minutes_remaining'))
                __temp['progress_percent'] = float(point_dict.get('progress_percent'))
                __temp['layer'] = int(point_dict.get('layer'))
                __temp['extr_id'] = int(point_dict.get('extr_id'))
                point = ExtrusionSamplePoint(**__temp)
                self.points.append(point)

    def add_point(self, point: ExtrusionSamplePoint):
        self.points.append(point)

    def last(self) -> ExtrusionSamplePoint:
        if not self.points:
            raise ValueError("No points available.")
        return self.points[-1]

    def first(self) -> ExtrusionSamplePoint:
        if not self.points:
            raise ValueError("No points available.")
        return self.points[0]

    def __len__(self) -> int:
        return len(self.points)

    def __getitem__(self, index: int) -> ExtrusionSamplePoint:
        return self.points[index]

    def to_dict(self) -> list[dict]:
        return [point.to_dict() for point in self.points]

    def has_point(self, extr_id: int, volume: float) -> bool:
        """Check if a point with the given extr_id and volume exists."""
        for i, point in enumerate(self.points):
            if int(point.extr_id) == int(extr_id) and float(point.extruded_volume_mm3) == float(volume):
                return True
        logging.info(f"No points found starting from extruder ID {extr_id} and volume being exactly {volume}.")
        return False

class UboeMetadata:
    def __init__(self, config: ConfigHelper) -> None:
        self.server: Server = config.get_server()
        moonraker_version = self.server.get_app_args()["software_version"]
        self.needs_weight_patch = False
        self.needs_obj_height_patch = False
        try:
            self.needs_weight_patch = Version(
                moonraker_version.split("-")[0]
            ) < MIN_NATIVE_WEIGHT_SUPPORT
            if MIN_NATIVE_OBJ_HEIGHT is not None:
                self.needs_obj_height_patch = Version(
                    moonraker_version.split("-")[0]
                ) < MIN_NATIVE_OBJ_HEIGHT
            else :
                self.needs_obj_height_patch = True
        except Exception:
            logging.info(
                f"UboeMetadata: Unable to parse Moonraker version "
                f"'{moonraker_version}', skipping legacy weight patch"
            )
        if self.needs_weight_patch:
            logging.warning(
                f"UboeMetadata: Detected older Moonraker version "
                f"({moonraker_version}) without built-in filament weight "
                "support, enriching metadata after extraction"
            )
        if self.needs_obj_height_patch:
            logging.warning(
                f"UboeMetadata: Detected older Moonraker version "
                f"({moonraker_version}) with old BEFORE_LAYER_CHANGE built-in object height "
                "support, enriching metadata after extraction"
            )
        self.server.register_event_handler(
            "file_manager:metadata_processed", self._on_metadata_processed
        )
        self.file_manager: FileManager = self.server.lookup_component("file_manager")
        self._processing_lock = asyncio.Lock()
        self._extrusion_points_cache: Dict[
            str, Tuple[Dict[str, Any], ExtrusionPoints]
        ] = {}
        self._extrusion_points_loads: Dict[
            str,
            Tuple[
                Dict[str, Any],
                asyncio.Future[Tuple[ExtrusionPoints, Dict[str, Any]]],
            ],
        ] = {}

    @staticmethod
    def _reference_signature(reference: Dict[str, Any]) -> Dict[str, Any]:
        fields = (
            "version",
            "source",
            "count",
            "offset",
            "length",
            "file_size",
            "mtime_ns",
            "uuid",
            "modified",
        )
        return {field: reference.get(field) for field in fields}

    async def load_extrusion_sample_points(
        self, fname: str
    ) -> ExtrusionPoints:
        """Load points from their G-code footer outside the event loop."""
        metadata = self.file_manager.get_metadata_storage().get(fname)
        if not metadata:
            raise ValueError(f"No metadata found for {fname}")

        reference = metadata.get(EXTRUSION_POINTS_REF_FIELD)
        if not isinstance(reference, dict):
            legacy_points = metadata.get("extrusion_sample_points")
            if isinstance(legacy_points, list):
                return ExtrusionPoints(dict_init=legacy_points)
            raise ValueError(f"No extrusion sample point reference for {fname}")

        try:
            expected_count = int(reference["count"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Invalid extrusion sample point reference for {fname}")
        signature = self._reference_signature(reference)
        cached = self._extrusion_points_cache.get(fname)
        if cached is not None and cached[0] == signature:
            return cached[1]

        pending = self._extrusion_points_loads.get(fname)
        if pending is not None and pending[0] == signature:
            points, _reference = await asyncio.shield(pending[1])
            return points

        gc_path = pathlib.Path(self.file_manager.get_directory()).joinpath(fname)
        loop = asyncio.get_running_loop()
        task = loop.run_in_executor(
            None,
            functools.partial(
                load_extrusion_sample_points_from_reference,
                str(gc_path),
                signature,
            ),
        )
        self._extrusion_points_loads[fname] = (signature, task)
        try:
            points, loaded_reference = await asyncio.shield(task)
            if len(points) != expected_count and loaded_reference == signature:
                raise ValueError(f"Extrusion sample point count changed in {fname}")
            loaded_signature = self._reference_signature(loaded_reference)
            current = self._extrusion_points_loads.get(fname)
            if current is not None and current[1] is task:
                if loaded_signature != signature:
                    loaded_reference = self._update_extrusion_points_reference(
                        fname, signature, loaded_reference
                    )
                    loaded_signature = self._reference_signature(loaded_reference)
                self._extrusion_points_cache[fname] = (loaded_signature, points)
            return points
        finally:
            current = self._extrusion_points_loads.get(fname)
            if current is not None and current[1] is task:
                self._extrusion_points_loads.pop(fname, None)

    def _update_extrusion_points_reference(
        self,
        fname: str,
        expected_signature: Dict[str, Any],
        reference: Dict[str, Any],
    ) -> Dict[str, Any]:
        storage = self.file_manager.get_metadata_storage()
        metadata = storage.get(fname)
        if not metadata:
            return reference
        current_reference = metadata.get(EXTRUSION_POINTS_REF_FIELD)
        if (
            not isinstance(current_reference, dict)
            or self._reference_signature(current_reference) != expected_signature
        ):
            return reference
        updated_reference = dict(reference)
        updated_reference["uuid"] = metadata.get("uuid")
        updated_reference["modified"] = metadata.get("modified")
        updated = dict(metadata)
        updated[EXTRUSION_POINTS_REF_FIELD] = updated_reference
        storage.insert(fname, updated)
        logging.info(f"UboeMetadata: Refreshed the sample point reference for {fname}.")
        return updated_reference

    def release_extrusion_sample_points(self, fname: Optional[str] = None) -> None:
        """Release active-print data without waiting on background tasks."""
        if fname is None:
            self._extrusion_points_cache.clear()
            self._extrusion_points_loads.clear()
            return
        self._extrusion_points_cache.pop(fname, None)
        self._extrusion_points_loads.pop(fname, None)

    async def _on_metadata_processed(self, fname: str) -> None:
        '''
        Patch metadata to include filament weight and name if missing.
        Also extract volumes at layers for spool change estimations.
        The additional_pre_print_checks plugin will use this to check if the
        spool changes happen during presence times and other stuff.
        '''
        await self.server.send_event("uboe_metadata:update_started", fname)
        gc_metadata = self.file_manager.get_metadata_storage()
        metadata = gc_metadata.get(fname)
        if metadata is None:
            logging.error(f"UboeMetadata: No metadata found for {fname}")
            await self.server.send_event("uboe_metadata:update_finished", fname, False)
            return
        updated = dict(metadata)
        gc_path = self.file_manager.get_directory()
        # only read the header and footer if we need to patch object height or filament weight
        if self.needs_obj_height_patch or self.needs_weight_patch:
            try:
                with open(f"{gc_path}/{fname}", "rb") as f:
                    f.seek(0, 2)
                    size = f.tell()
                    f.seek(max(0, size - 1024 * 1024))
                    footer_data = f.read().decode(errors="ignore")
                with open(f"{gc_path}/{fname}", "rb") as f:
                    f.seek(0, 0)
                    header_data = f.read(1024 * 1024).decode(errors="ignore")
            except OSError:
                logging.exception(f"UboeMetadata: Unable to read {fname}")
                await self.server.send_event("uboe_metadata:update_finished", fname, False)
                return

        if self.needs_weight_patch:
            if metadata is None or metadata.get("slicer") != "PrusaSlicer":
                await self.server.send_event("uboe_metadata:update_finished", fname, False)
                return
            if "filament_weights" in metadata and "filament_name" in metadata:
                await self.server.send_event("uboe_metadata:update_finished", fname, False)
                return
            if "filament_weights" not in updated:
                line = regex_find_string(
                    r'filament\sused\s\[g\]\s=\s(%S)\n', ",;", footer_data
                )
                weights = regex_find_floats(r"(%F)", " ".join(line))
                if weights:
                    updated["filament_weights"] = weights
            if "filament_name" not in updated:
                names = regex_find_string(
                    r";\sfilament_settings_id\s=\s(%S)", ",;", footer_data
                )
                if len(names) > 1:
                    updated["filament_name"] = json.dumps(names)
                elif names:
                    updated["filament_name"] = names[0]

        if self.needs_obj_height_patch:
            line= regex_find_float(r"; max_z_height: (%F)", header_data)
            if not "object_height" in updated and line is not None:
                updated["object_height"] = line

        # Invalidate enrichment and any cached points from an earlier attempt.
        updated.pop("extrusion_sample_points", None)
        updated.pop(EXTRUSION_POINTS_REF_FIELD, None)
        updated.pop("processed_by_uboe", None)
        self.release_extrusion_sample_points(fname)

        async with self._processing_lock:
            try:
                loop = asyncio.get_running_loop()
                extraction = await loop.run_in_executor(
                    None,
                    extract_extrusion_sample_points_with_reference,
                    f"{gc_path}/{fname}",
                )
                extrusion_sample_points, reference = extraction
            except (OSError, ValueError):
                logging.exception(
                    f"UboeMetadata: Failed to extract sample points for {fname}"
                )
                gc_metadata.insert(fname, updated)
                await self.server.send_event("uboe_metadata:update_finished", fname, False)
                return
            # Keep points with strictly increasing cumulative weight for interpolation.
            non_monotonic_points: list[ExtrusionSamplePoint] = []
            prev_point: ExtrusionSamplePoint = None
            for i, point in enumerate(extrusion_sample_points.points):
                if i > 0 and point.extr_id == prev_point.extr_id and point.extruded_volume_mm3 < prev_point.extruded_volume_mm3:
                    non_monotonic_points.append(point)
                    logging.warning(f"{point.to_dict()} is non-monotonic and will be ignored for interpolation.")
                    logging.warning(f"Previous point was {prev_point.to_dict()}.")
                prev_point = point

            if non_monotonic_points:
                logging.warning(f"Found {len(non_monotonic_points)} non-monotonic points in extrusion sample points. This should not happen. Please check the gcode file for inconsistencies.")

            if len(extrusion_sample_points.points) < 2:
                logging.warning(
                    "Could not extract enough paired points. Make sure OrcaSlicer runs "
                    "~/.local/bin/orca-post-proc-script and appends the "
                    "UBOE_EXTRUSION_SAMPLE_POINTS footer."
                )
                gc_metadata.insert(fname, updated)
                await self.server.send_event("uboe_metadata:update_finished", fname, False)
                return

        reference["uuid"] = updated.get("uuid")
        reference["modified"] = updated.get("modified")
        updated[EXTRUSION_POINTS_REF_FIELD] = reference
        updated["processed_by_uboe"] = True
        logging.info(
            f"UboeMetadata: Stored a reference to "
            f"{reference['count']} extrusion sample points for {fname}."
        )
        gc_metadata.insert(fname, updated)
        await self.server.send_event("uboe_metadata:update_finished", fname, True)

def _parse_sample_points_payload(
    payload: bytes, gc_path: str
) -> ExtrusionPoints:
    try:
        point_data = json.loads(payload)
        if not isinstance(point_data, list):
            raise ValueError("sample point marker must contain a JSON list")
        return ExtrusionPoints(dict_init=point_data)
    except (AttributeError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        raise ValueError(f"Invalid UBOE_EXTRUSION_SAMPLE_POINTS footer in {gc_path}")


def extract_extrusion_sample_points_with_reference(
    gc_path: str,
) -> Tuple[ExtrusionPoints, Dict[str, Any]]:
    """Extract points once while recording a direct footer location."""
    executable_block_end_found = False
    marker_match = None
    marker_offset = 0
    try:
        with open(gc_path, "rb") as gcode_file:
            initial_stat = os.fstat(gcode_file.fileno())
            line_offset = 0
            for line in gcode_file:
                if not executable_block_end_found:
                    if line.strip() == b"; EXECUTABLE_BLOCK_END":
                        executable_block_end_found = True
                else:
                    match = SAMPLE_POINTS_RE.search(line)
                    if match:
                        marker_match = match
                        marker_offset = line_offset + match.start(1)
                line_offset += len(line)
            final_stat = os.fstat(gcode_file.fileno())
    except OSError:
        raise OSError(f"Unable to read GCode file: {gc_path}")

    if (
        initial_stat.st_size != final_stat.st_size
        or initial_stat.st_mtime_ns != final_stat.st_mtime_ns
    ):
        raise ValueError(f"GCode file changed while reading {gc_path}")
    if not executable_block_end_found:
        raise ValueError(f"No ; EXECUTABLE_BLOCK_END marker found in {gc_path}")
    if marker_match is None:
        raise ValueError(
            f"No UBOE_EXTRUSION_SAMPLE_POINTS footer found after "
            f"; EXECUTABLE_BLOCK_END in {gc_path}"
        )

    payload = marker_match.group(1)
    points = _parse_sample_points_payload(payload, gc_path)
    reference = {
        "version": EXTRUSION_POINTS_REF_VERSION,
        "source": "gcode_footer",
        "count": len(points),
        "offset": marker_offset,
        "length": len(payload),
        "file_size": final_stat.st_size,
        "mtime_ns": final_stat.st_mtime_ns,
    }
    return points, reference


def extract_extrusion_sample_points_from_reference(
    gc_path: str, reference: Dict[str, Any]
) -> ExtrusionPoints:
    """Load a known JSON payload without rescanning the G-code."""
    if reference.get("version") != EXTRUSION_POINTS_REF_VERSION:
        raise ValueError("Unsupported extrusion sample point reference version")
    if reference.get("source") != "gcode_footer":
        raise ValueError("Unsupported extrusion sample point reference source")
    try:
        offset = int(reference["offset"])
        length = int(reference["length"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid extrusion sample point reference")
    if offset < 0 or length <= 2:
        raise ValueError("Invalid extrusion sample point reference location")

    try:
        file_stat = os.stat(gc_path)
        expected_size = reference.get("file_size")
        expected_mtime = reference.get("mtime_ns")
        if (
            expected_size is not None
            and int(file_stat.st_size) != int(expected_size)
        ):
            raise ValueError("G-code size changed after reference creation")
        if (
            expected_mtime is not None
            and int(file_stat.st_mtime_ns) != int(expected_mtime)
        ):
            raise ValueError("G-code modification time changed after reference creation")
        with open(gc_path, "rb") as gcode_file:
            gcode_file.seek(offset)
            payload = gcode_file.read(length)
    except OSError:
        raise OSError(f"Unable to read GCode file: {gc_path}")
    if len(payload) != length:
        raise ValueError(f"Extrusion sample point payload is truncated in {gc_path}")
    return _parse_sample_points_payload(payload, gc_path)


def load_extrusion_sample_points_from_reference(
    gc_path: str, reference: Dict[str, Any]
) -> Tuple[ExtrusionPoints, Dict[str, Any]]:
    """Use a direct lookup, falling back to a rescan after file changes."""
    try:
        points = extract_extrusion_sample_points_from_reference(gc_path, reference)
        if len(points) != int(reference["count"]):
            raise ValueError("Extrusion sample point count changed")
        return points, reference
    except (OSError, ValueError, KeyError, TypeError):
        for attempt in range(3):
            try:
                points, refreshed_reference = (
                    extract_extrusion_sample_points_with_reference(gc_path)
                )
            except (OSError, ValueError) as err:
                if attempt < 2:
                    time.sleep(0.05)
                    continue
                raise
            refreshed_reference["uuid"] = reference.get("uuid")
            refreshed_reference["modified"] = reference.get("modified")
            return points, refreshed_reference
        raise RuntimeError("Unable to rescan extrusion sample points")


def extract_extrusion_sample_points(gc_path: str) -> ExtrusionPoints:
    points, _reference = extract_extrusion_sample_points_with_reference(gc_path)
    return points


def load_component(config: ConfigHelper) -> UboeMetadata:
    return UboeMetadata(config)


def main(args) -> None:
    sys.stdout.write( json.dumps(extract_extrusion_sample_points(args.gc_path).to_dict()) + "\n" )

if __name__ == "__main__":
    # Parse start arguments
    parser = argparse.ArgumentParser(
        description="GCode Metadata Extraction Utility")
    parser.add_argument(
        "gc_path",
        default=None,
        help="Path to the GCode file to extract metadata from"
    )
    args = parser.parse_args()
    main(args)