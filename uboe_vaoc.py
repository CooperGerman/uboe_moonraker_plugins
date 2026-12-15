"""Headless, operator-confirmed VAOC alignment.

Moonraker component driving an automatic View-Assisted Offset Correction
(VAOC) run: it photographs both nozzle tips through the VAOC camera, detects
the nozzle holes with an external vision worker, applies guarded IDEX tool
offset corrections in a closed loop, and journals every step so an
interrupted run can be safely restored. Operator touchpoints (detection
approvals, corrections and the final review) are surfaced either as Mainsail
action:prompt dialogs or as console notices plus the review web page,
depending on ``prompt_mode`` and the review-iframe configuration.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import pathlib
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from tornado.httpclient import AsyncHTTPClient, HTTPRequest

from ..common import RequestType
from .uboe_libs.console import log_to_console
from .uboe_vaoc_archive import SnapshotArchive

if TYPE_CHECKING:
    from ..common import WebRequest
    from ..confighelper import ConfigHelper


class AlignmentError(Exception):
    """A VAOC request or automated run step failed and must be surfaced."""


# Number of automatic retries for transient detection failures in full-auto
# mode before the run breaks out to operator intervention.
FULL_AUTO_DETECTION_RETRIES = 3

# How many times a full-auto run recaptures on a fallback detection that
# fails validation before escalating (see capture()).
FULL_AUTO_FALLBACK_RETRIES = 3


# Single source of truth for actions accepted per automation state. The API,
# remote methods and prompts all consult this table so they cannot drift apart.
STATE_ACTIONS: dict[str, set[str]] = {
    "starting": {"abort"},
    "running": {"abort"},
    "starting_calibration": {"abort_calibration"},
    "awaiting_calibration_reference": {"capture_calibration", "abort_calibration"},
    "awaiting_calibration_x": {"capture_calibration", "abort_calibration"},
    "awaiting_calibration_return_x": {"confirm_calibration_return", "abort_calibration"},
    "awaiting_calibration_y": {"capture_calibration", "abort_calibration"},
    "awaiting_calibration_return_y": {"confirm_calibration_return", "abort_calibration"},
    "awaiting_calibration_confirmation": {"accept_calibration", "retry_calibration", "abort_calibration"},
    "intervention": {"retry", "abort"},
    "awaiting_fallback_confirmation": {"approve", "retry", "abort"},
    "awaiting_reference_center": {"approve", "retry", "abort"},
    "awaiting_detection_confirmation": {"approve", "retry", "abort"},
    "awaiting_center_confirmation": {"approve", "retry", "abort"},
    "awaiting_confirmation": {"accept", "retry", "abort"},
}


def allowed_actions(state: str) -> set[str]:
    """Return the actions permitted in the given automation state."""
    return STATE_ACTIONS.get(state, set())


# Automation states that represent a decision the operator may be asked to
# make through a Mainsail action:prompt. Map each to the prompt_mode values
# that surface it. States absent from this table never raise a prompt.
PROMPT_STATES: dict[str, set[str]] = {
    "intervention": {"always"},
    "awaiting_fallback_confirmation": {"always", "detection_approval"},
    "awaiting_reference_center": {"always", "detection_approval"},
    "awaiting_detection_confirmation": {"always", "detection_approval"},
    "awaiting_center_confirmation": {"always"},
    "awaiting_confirmation": {"always", "final"},
    "recovery": {"always"},
    "awaiting_calibration_reference": {"always", "detection_approval"},
    "awaiting_calibration_x": {"always"},
    "awaiting_calibration_return_x": {"always"},
    "awaiting_calibration_y": {"always"},
    "awaiting_calibration_return_y": {"always"},
    "awaiting_calibration_confirmation": {"always"},
    "completed_calibration": {"always", "final"},
}

# Ordered choices for the prompt_mode setting (config and session parameter).
# "never" never raises a dialog: notices and the button actions are written
# to the console as plain text instead.
PROMPT_MODES = ("auto", "always", "final", "detection_approval", "never")


# Session parameters accepted by the uboe_vaoc_set_param remote method.
# They are validated with the same rules as run options and merged under
# per-call overrides by start().
SESSION_PARAM_NAMES = frozenset({
    "prompt_mode", "allow_unverified_motion", "repeatability_mm",
    "outer_diameter_mm", "max_hole_offset_mm", "pixel_to_xy",
    "image_width", "image_height",
})


def validate_prompt_mode(mode: Any) -> str:
    """Validate and normalize a prompt_mode value from config or a remote call."""
    if not isinstance(mode, str) or mode.lower() not in PROMPT_MODES:
        raise AlignmentError(
            f"prompt_mode must be one of {', '.join(PROMPT_MODES)} (got '{mode}')")
    return mode.lower()


def camera_center_offset(center: list[float], options: dict[str, Any]) -> tuple[float, float]:
    dx = float(center[0]) - options["image_width"] / 2
    dy = float(center[1]) - options["image_height"] / 2
    a, b, c, d = options["pixel_to_xy"]
    x, y = -(a * dx + b * dy), -(c * dx + d * dy)
    if not math.isfinite(x) or not math.isfinite(y):
        raise AlignmentError("Camera centering requires a finite detected center")
    return x, y


def camera_center_correction(center: list[float], options: dict[str, Any]) -> tuple[float, float]:
    x, y = camera_center_offset(center, options)
    distance = math.hypot(x, y)
    if distance > options["max_total_mm"]:
        raise AlignmentError("Camera centering exceeds the configured total motion limit")
    if distance > options["max_step_mm"]:
        scale = options["max_step_mm"] / distance
        x, y = x * scale, y * scale
    return x, y


def validate_full_auto_detection(result: dict[str, Any], expected_nozzle: float,
                                 allow_reviewable_fallback: bool = False):
    candidates = result.get("nozzle_diameter_candidates_mm")
    outer = result.get("outer")
    support = result.get("edge_support")
    method = result.get("outer_method")
    if method != "circle" and not (allow_reviewable_fallback and method in ("targeted_circle", "saturated_color")):
        raise DetectionError("Full-auto requires a standard edge-detected outer circle; fallback needs review")
    if (not isinstance(outer, (list, tuple)) or len(outer) != 3
            or not all(isinstance(value, (int, float)) and math.isfinite(value) for value in outer)
            or outer[2] <= 0):
        raise DetectionError("Full-auto requires a valid outer nozzle detection")
    if (not isinstance(support, (int, float)) or not math.isfinite(support) or support < 0.6):
        raise DetectionError("Full-auto nozzle hole detection has insufficient edge support")
    if (not isinstance(candidates, (list, tuple)) or len(candidates) != 2
            or not all(isinstance(value, (int, float)) and math.isfinite(value) and value > 0
                       for value in candidates)):
        raise DetectionError("Full-auto requires two detected nozzle-size estimates")
    if any(abs(value - expected_nozzle) > 0.2 * expected_nozzle for value in candidates):
        raise DetectionError(
            f"Detected nozzle size differs from the configured nozzle size "
            f"(configured {expected_nozzle:.4f} mm; estimates {candidates[0]:.4f} and {candidates[1]:.4f} mm; "
            f"allowed {expected_nozzle * 0.8:.4f}-{expected_nozzle * 1.2:.4f} mm)"
        )


def solve_pixel_to_xy(origin: list[float], x_sample: list[float], y_sample: list[float],
                      origin_xy: list[float], x_xy: list[float], y_xy: list[float]) -> list[float]:
    pixel_x = [x_sample[0] - origin[0], x_sample[1] - origin[1]]
    pixel_y = [y_sample[0] - origin[0], y_sample[1] - origin[1]]
    machine_x = [x_xy[0] - origin_xy[0], x_xy[1] - origin_xy[1]]
    machine_y = [y_xy[0] - origin_xy[0], y_xy[1] - origin_xy[1]]
    determinant = pixel_x[0] * pixel_y[1] - pixel_y[0] * pixel_x[1]
    if abs(determinant) < 1e-6:
        raise AlignmentError("Calibration pixel movements are too small or nearly parallel")
    inverse = [pixel_y[1] / determinant, -pixel_y[0] / determinant,
               -pixel_x[1] / determinant, pixel_x[0] / determinant]
    matrix = [
        machine_x[0] * inverse[0] + machine_y[0] * inverse[2],
        machine_x[0] * inverse[1] + machine_y[0] * inverse[3],
        machine_x[1] * inverse[0] + machine_y[1] * inverse[2],
        machine_x[1] * inverse[1] + machine_y[1] * inverse[3],
    ]
    if not all(math.isfinite(value) for value in matrix):
        raise AlignmentError("Calibration matrix is not finite")
    if max(abs(value) for value in matrix) > 0.1:
        raise AlignmentError("Calibration matrix exceeds the permitted scale")
    return matrix


def parse_settings(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    """Merge run defaults with remote/API overrides and validate every field.

    Raises AlignmentError listing unknown keys and any value failing its
    range/type/consistency check. Returns a fully typed options dictionary
    used by ``run()``.
    """
    allowed = {
        "max_iterations", "stable_iterations", "tolerance_mm", "repeatability_mm", "max_step_mm",
        "max_total_mm", "settle_seconds", "pixels_per_mm", "outer_diameter_mm",
        "pixel_to_xy", "image_width", "image_height", "allow_unverified_motion",
        "max_hole_offset_mm", "full_auto", "final_confirmation",
    }
    unknown = set(overrides) - allowed
    if unknown:
        raise AlignmentError(f"Unknown settings: {', '.join(sorted(unknown))}")
    result = {**defaults, **overrides}
    value = result["allow_unverified_motion"]
    if isinstance(value, str) and value.lower() in ("true", "false"):
        value = value.lower() == "true"
    if not isinstance(value, bool):
        raise AlignmentError("allow_unverified_motion must be true or false")
    result["allow_unverified_motion"] = value
    full_auto = result.get("full_auto", False)
    if isinstance(full_auto, str) and full_auto.lower() in ("true", "false"):
        full_auto = full_auto.lower() == "true"
    if not isinstance(full_auto, bool):
        raise AlignmentError("full_auto must be true or false")
    if full_auto and not value:
        raise AlignmentError("full_auto requires allow_unverified_motion: True")
    result["full_auto"] = full_auto
    final_confirmation = result.get("final_confirmation", True)
    if isinstance(final_confirmation, str) and final_confirmation.lower() in ("true", "false"):
        final_confirmation = final_confirmation.lower() == "true"
    if not isinstance(final_confirmation, bool):
        raise AlignmentError("final_confirmation must be true or false")
    if not final_confirmation and not full_auto:
        raise AlignmentError("disabling final_confirmation requires full_auto: True")
    result["final_confirmation"] = final_confirmation
    for key in ("max_iterations", "stable_iterations", "image_width", "image_height"):
        value = result[key]
        if isinstance(value, bool) or int(value) != float(value):
            raise AlignmentError(f"{key} must be an integer")
        result[key] = int(value)
    for key in ("tolerance_mm", "max_step_mm", "max_total_mm", "settle_seconds",
                "pixels_per_mm", "outer_diameter_mm", "max_hole_offset_mm"):
        result[key] = float(result[key])
        if not math.isfinite(result[key]):
            raise AlignmentError(f"{key} must be finite")
    repeatability = result["repeatability_mm"]
    result["repeatability_mm"] = result["tolerance_mm"] / 2 if repeatability is None else float(repeatability)
    if not math.isfinite(result["repeatability_mm"]):
        raise AlignmentError("repeatability_mm must be finite")
    matrix = result["pixel_to_xy"]
    if isinstance(matrix, str):
        matrix = matrix.split(",")
    if len(matrix) != 4:
        raise AlignmentError("pixel_to_xy must contain four calibrated values")
    result["pixel_to_xy"] = [float(v) for v in matrix]
    a, b, c, d = result["pixel_to_xy"]
    if not all(math.isfinite(v) for v in (a, b, c, d)) or abs(a * d - b * c) < 1e-10:
        raise AlignmentError("pixel_to_xy must be a finite, non-singular calibrated matrix")
    if max(abs(a), abs(b), abs(c), abs(d)) > 0.1:
        raise AlignmentError("pixel_to_xy exceeds the maximum permitted scale")
    checks = [
        (1 <= result["stable_iterations"] <= result["max_iterations"] <= 50, "iteration limits"),
        (0.001 <= result["tolerance_mm"] <= 0.5, "tolerance_mm"),
        (0.0005 <= result["repeatability_mm"] <= result["tolerance_mm"], "repeatability_mm"),
        (0.001 <= result["max_step_mm"] <= 1, "max_step_mm"),
        (result["max_step_mm"] <= result["max_total_mm"] <= 5, "max_total_mm"),
        (0.2 <= result["settle_seconds"] <= 30, "settle_seconds"),
        (5 <= result["pixels_per_mm"] <= 5000, "pixels_per_mm"),
        (0.5 <= result["outer_diameter_mm"] <= 30, "outer_diameter_mm"),
        (0.05 <= result["max_hole_offset_mm"] <= result["outer_diameter_mm"] / 2,
         "max_hole_offset_mm"),
        (100 <= result["image_width"] <= 8192 and 100 <= result["image_height"] <= 8192,
         "camera resolution"),
    ]
    for valid, name in checks:
        if not valid:
            raise AlignmentError(f"Invalid {name}")
    result["settle_seconds"] = max(2.0, result["settle_seconds"])
    return result


def select_representative(captures: list[tuple[str, dict[str, Any]]],
                          options: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Pick the most representative capture from a settled series.

    Computes the machine-space distance between every pair of detected
    centers, refuses the series when the spread exceeds the configured
    repeatability limit, and returns the capture whose center is closest to
    all others. The returned detection carries a ``requires_confirmation``
    flag when any capture needed a fallback method.
    """
    a, b, c, d = options["pixel_to_xy"]
    distances = [0.0] * len(captures)
    max_distance = 0.0
    for i, (_, left) in enumerate(captures):
        for j in range(i + 1, len(captures)):
            right = captures[j][1]
            dx = left["center"][0] - right["center"][0]
            dy = left["center"][1] - right["center"][1]
            distance = math.hypot(a * dx + b * dy, c * dx + d * dy)
            max_distance = max(max_distance, distance)
            distances[i] += distance
            distances[j] += distance
    if max_distance >= options["repeatability_mm"]:
        raise DetectionError(
            f"Nozzle detection is not repeatable across snapshots "
            f"(maximum spread {max_distance:.4f} mm; limit {options['repeatability_mm']:.4f} mm)"
        )
    image, detection = captures[min(range(len(captures)), key=distances.__getitem__)]
    detection = dict(detection)
    detection["requires_confirmation"] = any(
        result.get("requires_confirmation", False) for _, result in captures
    )
    return image, detection


class UboeVaoc:
    """Moonraker component orchestrating automatic VAOC alignment runs."""

    def __init__(self, config: ConfigHelper):
        """Parse the [uboe_vaoc] config, load calibration defaults and
        register the HTTP endpoints, remote methods and notifications."""
        self.server = config.get_server()
        self.klippy = self.server.lookup_component("klippy_apis")
        self.database = self.server.lookup_component("database")
        self.snapshot_url = config.get("snapshot_url", "http://127.0.0.1:8080/?action=snapshot")
        self.python = config.get("vision_python", "/usr/bin/python3")
        self.review_url = config.get("review_url", "/server/uboe_vaoc/review").replace("\n", "").replace("\r", "")
        self.prompt_mode = self._config_prompt_mode(config)
        # Per-session parameter overrides set through uboe_vaoc_set_param.
        # Validated at call time; consulted by show_prompt().
        self.session_params: dict[str, str] = {}
        self.worker = pathlib.Path(__file__).resolve().parent / "tools" / "vaoc_vision.py"
        self.review_page = pathlib.Path(__file__).resolve().parent / "web" / "vaoc-review.html"
        self.archive = None
        if config.getboolean("snapshot_archive_enabled", True):
            default_dir = pathlib.Path(self.server.get_app_args()["data_path"]) / "uboe_vaoc_snapshots"
            directory = pathlib.Path(config.get("snapshot_archive_dir", str(default_dir)))
            credentials_path = config.get("snapshot_archive_credentials", None)
            backend = config.get("snapshot_archive_backend", None)
            if backend is None:
                backend = "nextcloud" if credentials_path is not None else "local"
                if credentials_path is not None:
                    logging.info("VAOC snapshot archive: using Nextcloud for legacy credentials configuration")
            if backend not in ("local", "nextcloud"):
                raise config.error("snapshot_archive_backend must be local or nextcloud")
            credentials = None
            if backend == "nextcloud":
                if not credentials_path:
                    raise config.error("snapshot_archive_credentials is required for the Nextcloud backend")
                credentials = pathlib.Path(credentials_path)
            self.archive = SnapshotArchive(directory, credentials,
                                           config.getboolean("snapshot_archive_prune_uploaded", True))
        self.defaults = {
            "max_iterations": config.getint("max_iterations", 10),
            "stable_iterations": config.getint("stable_iterations", 3),
            "tolerance_mm": config.getfloat("tolerance_mm", 0.03),
            "repeatability_mm": config.getfloat("repeatability_mm", None),
            "max_step_mm": config.getfloat("max_step_mm", 0.5),
            "max_total_mm": config.getfloat("max_total_mm", 2),
            "settle_seconds": config.getfloat("settle_seconds", 2),
            "pixels_per_mm": config.getfloat("pixels_per_mm", 0),
            "outer_diameter_mm": config.getfloat("outer_diameter_mm", 0),
            "max_hole_offset_mm": config.getfloat("max_hole_offset_mm", 1.5),
            "pixel_to_xy": config.get("pixel_to_xy", ""),
            "image_width": config.getint("image_width", 0),
            "image_height": config.getint("image_height", 0),
            "allow_unverified_motion": config.getboolean("allow_unverified_motion", False),
            "full_auto": config.getboolean("full_auto", False),
            "final_confirmation": config.getboolean("final_confirmation", True),
        }
        self.config_defaults = dict(self.defaults)
        self.status: dict[str, Any] = {"state": "idle", "message": ""}
        self.run_stats: dict[str, int] = {}
        self.reset_run_stats()
        self.calibration: dict[str, Any] | None = None
        self.task: asyncio.Task | None = None
        self.decision = asyncio.Queue(maxsize=1)
        self.action_pending = False
        self.prompt_open = False
        self.session_in_progress = False
        self.session_task: asyncio.Task | None = None
        self.session_status: dict[str, str] | None = None
        self.original: dict[str, float] | None = None
        self.server.register_remote_method("uboe_vaoc_auto_start", self.remote_start)
        self.server.register_remote_method("uboe_vaoc_auto_align", self.remote_align)
        self.server.register_remote_method("uboe_vaoc_calibrate", self.remote_calibrate)
        self.server.register_remote_method("uboe_vaoc_action", self.remote_action)
        self.server.register_remote_method("uboe_vaoc_show", self.remote_show)
        self.server.register_remote_method("uboe_vaoc_set_param", self.remote_set_param)
        self.server.register_endpoint("/server/uboe_vaoc/status", RequestType.GET, self.get_status)
        self.server.register_endpoint("/server/uboe_vaoc/start", RequestType.POST, self.api_start)
        self.server.register_endpoint("/server/uboe_vaoc/action", RequestType.POST, self.api_action)
        self.server.register_endpoint("/server/uboe_vaoc/calibrate", RequestType.POST, self.api_calibrate)
        self.server.register_endpoint(
            "/server/uboe_vaoc/review", RequestType.GET, self.get_review,
            wrap_result=False, content_type="text/html; charset=UTF-8",
        )
        self.server.register_notification("uboe_vaoc:status", "uboe_vaoc_status")

    async def component_init(self):
        """Restore a journaled interrupted run and stored calibration, then
        start the snapshot-archive uploader."""
        self.original = await self.database.get_item("uboe_vaoc", "pending", None)
        self.calibration = await self.database.get_item("uboe_vaoc", "calibration", None)
        if isinstance(self.calibration, dict):
            for key in ("pixels_per_mm", "outer_diameter_mm", "pixel_to_xy", "image_width", "image_height"):
                if key == "outer_diameter_mm" and self.config_defaults[key]:
                    continue
                if key in self.calibration:
                    self.defaults[key] = self.calibration[key]
        if self.original is not None:
            self.set_status("recovery", "An interrupted run needs its journaled settings restored.")
        if self.archive is not None:
            await self.archive.start()

    async def close(self):
        """Stop background workers on server shutdown."""
        if self.archive is not None:
            await self.archive.close()

    def effective_prompt_mode(self) -> str:
        """Resolve the active prompt mode: the session override set through
        uboe_vaoc_set_param wins over the configured prompt_mode."""
        override = self.session_params.get("prompt_mode")
        return validate_prompt_mode(override) if override else self.prompt_mode
    def should_prompt(self, state: str) -> bool:
        """Decide whether a state raises a Mainsail prompt.

        Combines the effective prompt mode (config or session override) with
        the review-iframe detection: in ``auto`` mode an intermediate gate is
        demoted to a console notice when the review iframe is configured,
        because the operator is assumed to already watch the review page.
        The final review always pops in ``auto``; ``final`` and
        ``detection_approval`` pop only their dedicated decision states.
        """
        mode = self.effective_prompt_mode()
        if mode == "never":
            return False
        allowed_modes = PROMPT_STATES.get(state)
        if not allowed_modes:
            return False
        if mode == "auto":
            if state == "awaiting_confirmation":
                return True
            return not self.has_review_iframe()
        return mode in allowed_modes

    def set_status(self, state: str, message: str, **values: Any):
        """Update run state, broadcast it, and raise/close the prompt dialog
        as dictated by should_prompt()."""
        self.status.update(state=state, message=message, **values)
        notification = {k: v for k, v in self.status.items()
                if k not in ("images", "calibration_images")}
        self.server.send_event("uboe_vaoc:status", notification)
        if state in PROMPT_STATES:
            if self.should_prompt(state):
                self.show_prompt()
            else:
                # Suppressed dialog: still surface the decision as console
                # text so "never" mode keeps the operator informed.
                self.log_prompt_as_text(state)
                if self.prompt_open:
                    self.close_prompt()
        elif state == "error":
            self.server.send_event("server:gcode_response", f"!! Automatic VAOC failed: {message}")
        logging.info("VAOC auto alignment: %s: %s", state, message)

    def reset_run_stats(self):
        """Reset per-run counters used for the recap and archive annotations."""
        self.run_stats = {
            "captures": 0,
            "archived_snapshots": 0,
            "detection_failures": 0,
            "auto_retries": 0,
            "ring_recaptures": 0,
            "fallbacks_accepted": 0,
            "fallbacks_approved_by_operator": 0,
            "operator_interventions": 0,
            "iterations": 0,
            "corrections_applied": 0,
            "centering_moves": 0,
        }

    def current_run_stats(self) -> dict[str, int]:
        """Return run counters, initializing them if a test bypassed __init__."""
        if not getattr(self, "run_stats", None):
            self.reset_run_stats()
        return self.run_stats

    def bump(self, key: str, amount: int = 1):
        stats = self.current_run_stats()
        stats[key] = stats.get(key, 0) + amount

    @staticmethod
    def annotation_settings(options: dict[str, Any]) -> dict[str, Any]:
        """Return archive-safe run settings (JSON-serializable, no preview blobs)."""
        return {key: value for key, value in options.items()
                if key in ("max_iterations", "stable_iterations", "tolerance_mm",
                           "repeatability_mm", "max_step_mm", "max_total_mm",
                           "settle_seconds", "pixels_per_mm", "outer_diameter_mm",
                           "max_hole_offset_mm", "pixel_to_xy", "image_width",
                           "image_height", "allow_unverified_motion", "full_auto",
                           "final_confirmation")}

    @staticmethod
    def annotation_detection(result: dict[str, Any]) -> dict[str, Any]:
        """Return the vision detection as a compact ML-training annotation."""
        detection = {
            "center_px": result.get("center"),
            "radius_px": result.get("radius"),
            "outer_circle_px": result.get("outer"),
            "outer_method": result.get("outer_method"),
            "edge_support": result.get("edge_support"),
            "nozzle_diameter_candidates_mm": result.get("nozzle_diameter_candidates_mm"),
            "requires_confirmation": result.get("requires_confirmation", False),
        }
        return {key: value for key, value in detection.items() if value is not None}

    async def get_status(self, request: WebRequest):
        """HTTP status API: run state, review config, run stats, calibration
        and snapshot-archive health."""
        status = dict(self.status)
        status["allow_unverified_motion_default"] = self.defaults["allow_unverified_motion"]
        status["review_iframe_configured"] = self.has_review_iframe()
        status["prompt_mode"] = self.prompt_mode
        status["session_params"] = dict(self.session_params)
        status["run_stats"] = dict(self.current_run_stats())
        if self.session_status is not None:
            status["session_control"] = dict(self.session_status)
        if self.calibration is not None:
            status["stored_calibration"] = self.calibration
        if self.archive is not None:
            status["snapshot_archive"] = {
                "backend": self.archive.backend,
                "pending": self.archive.pending,
                "error": self.archive.error,
                "incomplete": self.archive.incomplete,
            }
        return status

    async def get_review(self, request: WebRequest):
        """Serve the standalone review page (snapshots + action buttons)."""
        return self.review_page.read_text(encoding="utf-8")

    def has_review_iframe(self) -> bool:
        """Check whether Moonraker's webcam registry holds an enabled iframe
        webcam pointing at the review page."""
        manager = self.server.lookup_component("webcam", None)
        if manager is None or not callable(getattr(manager, "get_webcams", None)):
            return False
        webcams = manager.get_webcams()
        if not isinstance(webcams, dict):
            return False
        review = urlsplit(self.review_url)
        for webcam in webcams.values():
            stream_url = getattr(webcam, "stream_url", None)
            if (getattr(webcam, "enabled", False) is not True or
                    getattr(webcam, "service", "").lower() != "iframe" or
                    not isinstance(stream_url, str)):
                continue
            stream = urlsplit(stream_url)
            same_relative_path = (not stream.scheme and not stream.netloc and
                                  stream.path.startswith("/") and stream.path == review.path)
            same_explicit_url = bool(review.scheme and review.netloc and stream_url == self.review_url)
            if same_relative_path or same_explicit_url:
                return True
        return False

    def prompt_buttons(self, state: str):
        """Return the (label, command, color) dialog buttons for a state, or
        None when the state has no dialog."""
        return {
            "intervention": [("Retry", "UBOE_AUTO_VAOC_RETRY", "primary"),
                             ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_fallback_confirmation": [("Approve detection", "UBOE_AUTO_VAOC_APPROVE", "warning"),
                                                ("Retry capture", "UBOE_AUTO_VAOC_RETRY", "primary"),
                                                ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_reference_center": [("Approve T0 centering", "UBOE_AUTO_VAOC_APPROVE", "warning"),
                                          ("Retry", "UBOE_AUTO_VAOC_RETRY", "primary"),
                                          ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_detection_confirmation": [("Approve correction", "UBOE_AUTO_VAOC_APPROVE", "warning"),
                                                 ("Retry", "UBOE_AUTO_VAOC_RETRY", "primary"),
                                                 ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_center_confirmation": [("Approve result", "UBOE_AUTO_VAOC_APPROVE", "primary"),
                                               ("Retry", "UBOE_AUTO_VAOC_RETRY", "warning"),
                                               ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_confirmation": [("Accept alignment", "UBOE_AUTO_VAOC_ACCEPT", "primary"),
                                      ("Retry", "UBOE_AUTO_VAOC_RETRY", "warning"),
                                      ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "recovery": [("Restore saved values", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_calibration_reference": [("Capture origin", "UBOE_AUTO_VAOC_CALIBRATION_CAPTURE", "primary"),
                                                ("Abort calibration", "UBOE_AUTO_VAOC_CALIBRATION_ABORT", "error")],
            "awaiting_calibration_x": [("Capture X jog", "UBOE_AUTO_VAOC_CALIBRATION_CAPTURE", "primary"),
                                       ("Abort calibration", "UBOE_AUTO_VAOC_CALIBRATION_ABORT", "error")],
            "awaiting_calibration_return_x": [("Confirm return to origin", "UBOE_AUTO_VAOC_CALIBRATION_RETURN", "primary"),
                                               ("Abort calibration", "UBOE_AUTO_VAOC_CALIBRATION_ABORT", "error")],
            "awaiting_calibration_y": [("Capture Y jog", "UBOE_AUTO_VAOC_CALIBRATION_CAPTURE", "primary"),
                                       ("Abort calibration", "UBOE_AUTO_VAOC_CALIBRATION_ABORT", "error")],
            "awaiting_calibration_return_y": [("Confirm return to origin", "UBOE_AUTO_VAOC_CALIBRATION_RETURN", "primary"),
                                               ("Abort calibration", "UBOE_AUTO_VAOC_CALIBRATION_ABORT", "error")],
            "awaiting_calibration_confirmation": [("Accept calibration", "UBOE_AUTO_VAOC_CALIBRATION_ACCEPT", "primary"),
                                                  ("Retry", "UBOE_AUTO_VAOC_CALIBRATION_RETRY", "warning"),
                                                  ("Abort calibration", "UBOE_AUTO_VAOC_CALIBRATION_ABORT", "error")],
            "completed_calibration": [("Run alignment", "UBOE_AUTO_VAOC_ALIGN", "primary"),
                                      ("Discard calibration", "UBOE_AUTO_VAOC_CALIBRATION_DISCARD", "error")],
        }.get(state)

    def log_prompt_as_text(self, state: str):
        """Write a suppressed dialog to the console as plain text: the state
        message, the review URL, and the dialog buttons as operator-oriented
        action hints (macro name + what it does)."""
        buttons = self.prompt_buttons(state)
        message = str(self.status["message"]).replace("\n", " ").replace("\r", " ")
        lines = [f"{message} Review: {self.review_url}"]
        for label, command, _color in buttons or []:
            lines.append(f"To {label.lower()}, send: {command}")
        if not buttons:
            lines.append("No actions are available in this state.")
        self.server.send_event(
            "server:gcode_response",
            "\n".join(f"// {line}" for line in lines))

    def show_prompt(self, force: bool = False):
        """Emit the action:prompt dialog lines for the current state, or a
        console notice (with the available actions spelled out as text) when
        prompting is suppressed. ``force`` (used by uboe_vaoc_show) bypasses
        every suppression rule."""
        state = self.status["state"]
        if not force:
            if not self.should_prompt(state):
                self.log_prompt_as_text(state)
                return
        buttons = self.prompt_buttons(state)
        if state in ("awaiting_calibration_x", "awaiting_calibration_return_x",
                     "awaiting_calibration_y", "awaiting_calibration_return_y"):
            expected = self.status.get("expected_position")
            control = self.status.get("control_point")
            offsets = self.status.get("saved_offsets")
            jog = self.status.get("jog_mm")
            if expected and control and offsets and jog:
                moves = {
                    "awaiting_calibration_x": (jog, 0, "capture_calibration", f"Jog X +{jog:.3f} mm and capture"),
                    "awaiting_calibration_return_x": (-jog, 0, "confirm_calibration_return", "Return X to origin"),
                    "awaiting_calibration_y": (0, jog, "capture_calibration", f"Jog Y +{jog:.3f} mm and capture"),
                    "awaiting_calibration_return_y": (0, -jog, "confirm_calibration_return", "Return Y to origin"),
                }
                dx, dy, action, label = moves[state]
                command = (
                    f"UBOE_AUTO_VAOC_CALIBRATION_JOG X={dx:.6f} Y={dy:.6f} "
                    f"EXPECTED_X={expected[0]:.9f} EXPECTED_Y={expected[1]:.9f} "
                    f"CONTROL_X={control[0]:.9f} CONTROL_Y={control[1]:.9f} CONTROL_Z={control[2]:.9f} "
                    f"OFFSET_X={offsets[0]:.9f} OFFSET_Y={offsets[1]:.9f} NEXT_ACTION={action}"
                )
                buttons = [(label, command, "primary"),
                           ("Abort calibration", "UBOE_AUTO_VAOC_CALIBRATION_ABORT", "error")]
        if buttons is None:
            self.server.send_event("server:gcode_response", f"// Automatic VAOC: {state}")
            return
        message = str(self.status["message"]).replace("\n", " ").replace("\r", " ")
        lines = [
            "action:prompt_begin Uboe automatic VAOC",
            f"action:prompt_text {message}",
            f"action:prompt_text Review images: {self.review_url}",
            "action:prompt_text If the address is relative, open it on the Mainsail host.",
        ]
        if state == "awaiting_center_confirmation":
            lines.append(f"action:prompt_text Post-move camera-center error: {self.status['center_error_mm']:.4f} mm")
        elif state != "awaiting_fallback_confirmation" and "residual_mm" in self.status:
            lines.append(f"action:prompt_text Measured XY residual: {self.status['residual_mm']:.4f} mm")
        lines.append("action:prompt_button_group_start")
        lines.extend(f"action:prompt_button {label}|{command}|{color}" for label, command, color in buttons)
        lines.extend(("action:prompt_button_group_end", "action:prompt_show"))
        for line in lines:
            self.server.send_event("server:gcode_response", f"// {line}")
        self.prompt_open = True

    def close_prompt(self):
        """Close the currently open action:prompt dialog, if any."""
        if self.prompt_open:
            self.server.send_event("server:gcode_response", "// action:prompt_end")
            self.prompt_open = False

    def remote_show(self):
        """Remote method: force-show the prompt for the current state."""
        self.show_prompt(force=True)

    def _config_prompt_mode(self, config: ConfigHelper) -> str:
        """Read and validate the configured prompt_mode, raising Moonraker's
        config error type on a bad value."""
        try:
            return validate_prompt_mode(config.get("prompt_mode", "auto"))
        except AlignmentError as exc:
            raise config.error(str(exc)) from exc

    async def remote_set_param(self, **params: Any):
        """Remote method: apply session parameter overrides from a Klipper
        macro (uboe_vaoc_set_param). Accepted names are SESSION_PARAM_NAMES;
        values are validated and coerced through parse_settings exactly like
        run options, then persist until changed again. Call with no arguments
        to echo the accepted parameter names to the console."""
        if not params:
            await log_to_console(
                self.klippy,
                "Allowed session parameters: " + ", ".join(sorted(SESSION_PARAM_NAMES)),
                reason="VAOC session")
            return
        unknown = {str(key).lower() for key in params} - SESSION_PARAM_NAMES
        if unknown:
            raise AlignmentError(
                f"Unknown session parameters: {', '.join(sorted(unknown))}")
        for raw_key, value in params.items():
            key = str(raw_key).lower()
            if key == "prompt_mode":
                self.session_params[key] = validate_prompt_mode(value)
            else:
                coerced = parse_settings(self.defaults, {key: value})
                self.session_params[key] = coerced[key]
            await log_to_console(
                self.klippy, f"session parameter set: {key} = {self.session_params[key]!r}",
                reason="VAOC session")

    async def api_start(self, request: WebRequest):
        args = dict(request.get_args())
        mode = args.pop("mode", "align")
        try:
            self.start(mode, args)
        except (AlignmentError, TypeError, ValueError) as exc:
            raise self.server.error(str(exc), 400) from exc
        return self.status

    async def api_action(self, request: WebRequest):
        await self.action(request.get_str("action"))
        return self.status

    async def api_calibrate(self, request: WebRequest):
        args = dict(request.get_args())
        try:
            unknown = set(args) - {"jog_mm", "allow_unverified_motion"}
            if unknown:
                raise AlignmentError(f"Unknown calibration settings: {', '.join(sorted(unknown))}")
            self.start_calibration(args.get("jog_mm", 3), args.get("allow_unverified_motion"))
        except (AlignmentError, TypeError, ValueError) as exc:
            raise self.server.error(str(exc), 400) from exc
        return self.status

    async def remote_action(self, action: str):
        try:
            await self.action(action)
        except Exception as exc:
            logging.exception("Automatic VAOC action failed")
            self.server.send_event("server:gcode_response", f"!! Automatic VAOC action failed: {exc}")

    async def action(self, action: str):
        if action in ("session_start", "session_end"):
            if (self.session_in_progress or self.action_pending or self.original is not None
                    or (self.task is not None and not self.task.done())):
                raise self.server.error("Cannot change VAOC session during automation or recovery", 409)
            self.session_in_progress = True
            try:
                status = await self.query()
                if status["print_stats"]["state"] in ("printing", "paused"):
                    raise self.server.error("Cannot change VAOC session during a print", 409)
                started = bool(status["gcode_macro _VAOC"]["is_started"])
                if started != (action == "session_end"):
                    raise self.server.error("VAOC session state changed", 409)
                if started and "xyz" not in status["toolhead"]["homed_axes"]:
                    raise self.server.error("Cannot end VAOC while axes are not homed", 409)
                self.session_status = {"state": "starting" if action == "session_start" else "ending",
                                       "message": "VAOC session command is running."}
                self.session_task = asyncio.create_task(self.run_session_control(action))
            except (Exception, asyncio.CancelledError):
                self.session_in_progress = False
                raise
            return
        if action == "discard_calibration":
            if (self.session_in_progress or self.action_pending or (self.task is not None and not self.task.done())
                    or self.original is not None):
                raise self.server.error("Cannot discard calibration while VAOC work or recovery is active", 409)
            if self.calibration is None:
                raise self.server.error("No saved camera calibration to discard", 409)
            self.action_pending = True
            try:
                await self.database.delete_item("uboe_vaoc", "calibration")
                self.calibration = None
                for key in ("pixels_per_mm", "outer_diameter_mm", "pixel_to_xy", "image_width", "image_height"):
                    self.defaults[key] = self.config_defaults[key]
                self.close_prompt()
                self.status = {"state": "idle", "message": "Saved camera calibration discarded. No offsets or snapshots were changed."}
                self.set_status("idle", self.status["message"])
            finally:
                self.action_pending = False
            return
        if self.status["state"].startswith(("starting_calibration", "awaiting_calibration")):
            if action not in allowed_actions(self.status["state"]) or self.action_pending:
                raise self.server.error("Action is not valid for the current calibration state", 409)
            self.action_pending = True
            queue_action = {
                "capture_calibration": "capture_calibration",
                "confirm_calibration_return": "confirm_calibration_return",
                "abort_calibration": "abort",
                "retry_calibration": "retry",
                "accept_calibration": "accept",
            }[action]
            self.decision.put_nowait(queue_action)
            self.close_prompt()
            if queue_action == "abort":
                self.set_status(self.status["state"], "Calibration abort requested.")
            return
        if self.status["state"] == "recovery" and action == "abort":
            if self.action_pending:
                raise self.server.error("Offset restoration is already in progress", 409)
            self.action_pending = True
            try:
                await self.restore()
                self.close_prompt()
                self.set_status("aborted", "Journaled values restored. VAOC was left open.")
            finally:
                self.action_pending = False
            return
        if action not in allowed_actions(self.status["state"]) or self.action_pending:
            raise self.server.error("Action is not valid for the current VAOC state", 409)
        self.action_pending = True
        self.decision.put_nowait(action)
        self.close_prompt()
        if action == "abort" and self.status["state"] in ("starting", "running"):
            self.set_status(self.status["state"], "Abort requested; waiting for current operation.")

    def check_abort(self):
        if not self.decision.empty():
            action = self.decision.get_nowait()
            if action == "abort":
                raise AbortRequested()
            raise AlignmentError(f"Unexpected action while running: {action}")

    async def run_session_control(self, action: str):
        command = "_UBOE_VAOC_SESSION_START" if action == "session_start" else "_UBOE_VAOC_SESSION_END"
        try:
            await self.klippy.run_gcode(command + "\nM400")
        except Exception as exc:
            logging.exception("VAOC session command failed")
            self.session_status = {"state": "error", "message": str(exc)}
            self.server.send_event("server:gcode_response", f"!! VAOC session command failed: {exc}")
        else:
            self.session_status = {"state": "completed", "message": "VAOC session command completed."}
        finally:
            self.session_in_progress = False

    def remote_start(self, **overrides: Any):
        """Remote method: launch a full automatic run in ``start`` mode
        (opens the VAOC session, aligns, closes it on success)."""
        self._remote("start", overrides)

    def remote_align(self, **overrides: Any):
        """Remote method: launch an automatic run in ``align`` mode inside an
        already-open VAOC session."""
        logging.info("[remote_align] called with overrides: %s", overrides)
        self._remote("align", overrides)

    def remote_calibrate(self, jog_mm: float = 3, allow_unverified_motion: bool | str | None = None):
        try:
            self.start_calibration(jog_mm, allow_unverified_motion)
        except (AlignmentError, TypeError, ValueError) as exc:
            logging.error("VAOC calibration request rejected: %s", exc)
            self.server.send_event("server:gcode_response", f"!! Assisted VAOC calibration rejected: {exc}")
            if self.task is None or self.task.done():
                self.set_status("error", str(exc))

    def start_calibration(self, jog_mm: float, allow_unverified_motion: bool | str | None = None):
        if self.session_in_progress:
            raise AlignmentError("VAOC session control is in progress")
        if self.task is not None and not self.task.done():
            raise AlignmentError("VAOC automation is already running")
        if self.original is not None:
            raise AlignmentError("Restore the interrupted VAOC run before calibrating")
        try:
            distance = float(jog_mm)
        except (TypeError, ValueError) as exc:
            raise AlignmentError("Calibration jog distance must be numeric") from exc
        if not math.isfinite(distance) or not 0.1 <= distance <= 4:
            raise AlignmentError("Calibration jog distance must be between 0.1 and 4 mm")
        allow_auto = (self.defaults["allow_unverified_motion"] if allow_unverified_motion is None
                      else allow_unverified_motion)
        if isinstance(allow_auto, str):
            if allow_auto.lower() not in ("true", "false"):
                raise AlignmentError("allow_unverified_motion must be true or false")
            allow_auto = allow_auto.lower() == "true"
        if not isinstance(allow_auto, bool):
            raise AlignmentError("allow_unverified_motion must be true or false")
        self.status = {"state": "starting_calibration", "message": "Starting assisted VAOC calibration",
                       "mode": "calibration", "jog_mm": distance,
                       "automatic_jogs": bool(allow_auto)}
        self.reset_run_stats()
        self.decision = asyncio.Queue(maxsize=1)
        self.action_pending = False
        self.task = asyncio.create_task(self.run_calibration(distance, bool(allow_auto)))

    def _remote(self, mode: str, overrides: dict[str, Any]):
        """Common remote-entry wrapper: normalize the uppercase keys Klipper
        passes via action_call_remote_method, start the run and surface any
        rejection both to the log and to the Klipper console."""
        overrides = {str(k).lower(): v for k, v in overrides.items()}
        try:
            self.start(mode, overrides)
        except (AlignmentError, TypeError, ValueError) as exc:
            logging.error("VAOC auto alignment request rejected: %s", exc)
            self.server.send_event("server:gcode_response", f"!! Automatic VAOC request rejected: {exc}")
            if self.task is None or self.task.done():
                self.set_status("error", str(exc))

    async def run_calibration(self, jog_mm: float, automatic_jogs: bool):
        origin_xy = None
        try:
            status = await self.query()
            self.check_printer(status, True)
            await self.klippy.run_gcode("_UBOE_VAOC_GUARDED_LOAD T=0\nM400")
            status = await self.check_active(0)
            position = status["gcode_move"]["gcode_position"]
            variables = status["save_variables"]["variables"]
            if any(abs(position[i] - float(variables[key])) > 0.0001 for i, key in
                   enumerate(("idex_xcontrolpoint", "idex_ycontrolpoint", "idex_zcontrolpoint"))):
                raise AlignmentError("T0 is not at the saved VAOC control point")

            while True:
                choice = await self.wait_calibration_action(
                    "awaiting_calibration_reference",
                    "T0 is loaded. Verify its nozzle hole, then capture the origin.")
                if choice == "abort":
                    self.set_status("aborted", "Calibration aborted; manual jogs are not moved automatically.")
                    return
                origin = await self.capture_calibration_snapshot(0)
                origin_center = origin["center"]
                origin_xy = origin["machine_xy"]
                provisional_ppm = float(self.defaults["pixels_per_mm"])
                if not 5 <= provisional_ppm <= 5000:
                    provisional_ppm = 160
                image_center = [origin["width"] / 2, origin["height"] / 2]
                origin_offset = math.dist(origin_center, image_center) / provisional_ppm
                sample_search_radius = max(1.5, origin_offset + jog_mm + 0.25)

                if automatic_jogs:
                    await self.run_calibration_jog(jog_mm, 0)
                    x_sample = await self.capture_calibration_snapshot(0, search_radius_mm=sample_search_radius)
                    await self.run_calibration_jog(-jog_mm, 0)
                    await self.run_calibration_jog(0, jog_mm)
                    y_sample = await self.capture_calibration_snapshot(0, search_radius_mm=sample_search_radius)
                    await self.run_calibration_jog(0, -jog_mm)
                    # Verify each axis return optically: gcode position is
                    # commanded, not achieved, so a lost/slipping return at
                    # larger jogs is invisible to confirm_calibration_origin
                    # but corrupts the pixel_to_xy solve.
                    await self.confirm_calibration_origin(
                        origin_xy, tol=max(0.02, jog_mm * 0.02),
                        origin_center_px=origin_center, provisional_ppm=provisional_ppm)
                else:
                    choice = await self.wait_calibration_action(
                        "awaiting_calibration_x",
                        f"Jog T0 +{jog_mm:.3f} mm in machine X, keep Y unchanged, then capture X.",
                        expected_position=origin["machine_position"], control_point=origin["control_point"],
                        saved_offsets=origin["saved_offsets"], jog_mm=jog_mm)
                    if choice == "abort":
                        self.set_status("aborted", "Calibration aborted; return T0 to the VAOC origin manually.")
                        return
                    x_sample = await self.capture_calibration_snapshot(0, search_radius_mm=sample_search_radius)
                    choice = await self.wait_calibration_action(
                        "awaiting_calibration_return_x",
                        "Return T0 to the captured origin, then confirm before the Y jog.",
                        expected_position=x_sample["machine_position"], control_point=x_sample["control_point"],
                        saved_offsets=x_sample["saved_offsets"], jog_mm=jog_mm)
                    if choice == "abort":
                        self.set_status("aborted", "Calibration aborted; return T0 to the VAOC origin manually.")
                        return
                    await self.confirm_calibration_origin(origin_xy)
                    choice = await self.wait_calibration_action(
                        "awaiting_calibration_y",
                        f"From the origin, jog T0 +{jog_mm:.3f} mm in machine Y, then capture Y.",
                        expected_position=origin["machine_position"], control_point=origin["control_point"],
                        saved_offsets=origin["saved_offsets"], jog_mm=jog_mm)
                    if choice == "abort":
                        self.set_status("aborted", "Calibration aborted; return T0 to the VAOC origin manually.")
                        return
                    y_sample = await self.capture_calibration_snapshot(0, search_radius_mm=sample_search_radius)
                    choice = await self.wait_calibration_action(
                        "awaiting_calibration_return_y",
                        "Return T0 to the captured origin, then confirm the measurements.",
                        expected_position=y_sample["machine_position"], control_point=y_sample["control_point"],
                        saved_offsets=y_sample["saved_offsets"], jog_mm=jog_mm)
                    if choice == "abort":
                        self.set_status("aborted", "Calibration aborted; return T0 to the VAOC origin manually.")
                        return
                    await self.confirm_calibration_origin(origin_xy)

                matrix = solve_pixel_to_xy(origin_center, x_sample["center"], y_sample["center"],
                                           origin_xy, x_sample["machine_xy"], y_sample["machine_xy"])
                x_delta = [x_sample["machine_xy"][0] - origin_xy[0],
                           x_sample["machine_xy"][1] - origin_xy[1]]
                y_delta = [y_sample["machine_xy"][0] - origin_xy[0],
                           y_sample["machine_xy"][1] - origin_xy[1]]
                if (not 0.1 <= x_delta[0] <= 4 or abs(x_delta[1]) > 0.05
                    or not 0.1 <= y_delta[1] <= 4 or abs(y_delta[0]) > 0.05):
                    raise AlignmentError("Calibration samples must be positive, axis-aligned X and Y jogs")
                x_distance = math.dist(origin_xy, x_sample["machine_xy"])
                y_distance = math.dist(origin_xy, y_sample["machine_xy"])
                if not 0.1 <= x_distance <= 4 or not 0.1 <= y_distance <= 4:
                    raise AlignmentError("Measured calibration jogs must each be between 0.1 and 4 mm")
                pixels_per_mm = (
                    math.dist(origin_center, x_sample["center"]) / x_distance
                    + math.dist(origin_center, y_sample["center"]) / y_distance
                ) / 2
                if not 5 <= pixels_per_mm <= 5000:
                    raise AlignmentError("Measured pixels-per-mm scale is outside the supported range")
                outer_diameter = float(self.defaults["outer_diameter_mm"])
                if not 0.5 <= outer_diameter <= 30:
                    raise AlignmentError("Configure a measured outer_diameter_mm before calibration")
                calibration = {
                    "pixel_to_xy": matrix,
                    "pixels_per_mm": round(pixels_per_mm, 6),
                    "outer_diameter_mm": outer_diameter,
                    "image_width": int(self.defaults["image_width"] or origin["width"]),
                    "image_height": int(self.defaults["image_height"] or origin["height"]),
                }
                calibration_images = {}
                for key, sample in (("origin", origin), ("x", x_sample), ("y", y_sample)):
                    result = await self.vision({
                        "operation": "calibration_preview",
                        "image": sample["source_image"],
                        "pixel_to_xy": matrix,
                        "reference": origin_center,
                        "point": sample["center"],
                        "hole_diameter_mm": sample["nozzle_diameter_mm"],
                        "outer_diameter_mm": outer_diameter,
                    })
                    calibration_images[key] = result["preview"]
                choice = await self.wait_calibration_action(
                    "awaiting_calibration_confirmation",
                    "Review all three calibration captures before saving.",
                    calibration_images=calibration_images,
                    calibration=calibration,
                    calibration_jog_mm=jog_mm,
                    measured_x_mm=x_distance,
                    measured_y_mm=y_distance,
                )
                if choice == "abort":
                    self.set_status("aborted", "Calibration aborted; no settings were changed.")
                    return
                if choice == "retry":
                    continue
                if choice == "accept":
                    if self.calibration is None:
                        await self.database.insert_item("uboe_vaoc", "calibration", calibration)
                    else:
                        await self.database.update_item("uboe_vaoc", "calibration", calibration)
                    self.calibration = calibration
                    for key, value in calibration.items():
                        self.defaults[key] = value
                    self.set_status("completed_calibration",
                                    "Calibration accepted and saved for this printer.",
                                    calibration=calibration, run_stats=dict(self.current_run_stats()))
                    return
        except AbortRequested:
            message = "Assisted calibration aborted."
            if not automatic_jogs and origin_xy is not None:
                message += " If T0 is offset, return it to the VAOC origin manually."
            self.set_status("aborted", message)
        except Exception as exc:
            logging.exception("Assisted VAOC calibration failed")
            message = str(exc)
            if not automatic_jogs and origin_xy is not None:
                message += " If T0 is offset, return it to the VAOC origin manually."
            self.set_status("error", message)
        finally:
            if automatic_jogs and origin_xy is not None:
                try:
                    status = await self.check_active(0)
                    position = status["gcode_move"]["gcode_position"]
                    dx, dy = origin_xy[0] - position[0], origin_xy[1] - position[1]
                    if math.hypot(dx, dy) > 0.05:
                        if abs(dx) > 4 or abs(dy) > 4:
                            raise AlignmentError("Cannot safely return automatic calibration jog to origin")
                        # Axis-split return: the guarded-jog macro rejects
                        # diagonal moves, so return X then Y separately.
                        if dx:
                            await self.run_calibration_jog(dx, 0)
                        if dy:
                            await self.run_calibration_jog(0, dy)
                except Exception as exc:
                    logging.exception("Could not return T0 to the calibration origin")
                    message = self.status.get("message", "Assisted calibration stopped.")
                    self.set_status("error", f"{message} Automatic return failed: {exc}. Verify T0 position before continuing.")

    async def wait_calibration_action(self, state: str, message: str, **values: Any):
        self.action_pending = False
        self.set_status(state, message, **values)
        choice = await self.decision.get()
        self.action_pending = False
        return choice

    async def run_calibration_jog(self, dx: float, dy: float):
        status = await self.check_active(0)
        position = status["gcode_move"]["gcode_position"]
        variables = status["save_variables"]["variables"]
        await self.klippy.run_gcode(
            f"_UBOE_VAOC_GUARDED_CALIBRATION_JOG X={dx:.6f} Y={dy:.6f} "
            f"EXPECTED_X={position[0]:.9f} EXPECTED_Y={position[1]:.9f} "
            f"OFFSET_X={variables['idex_xoffset']:.9f} OFFSET_Y={variables['idex_yoffset']:.9f} "
            f"CONTROL_X={variables['idex_xcontrolpoint']:.9f} "
            f"CONTROL_Y={variables['idex_ycontrolpoint']:.9f} "
            f"CONTROL_Z={variables['idex_zcontrolpoint']:.9f}\nM400")

    def start(self, mode: str, overrides: dict[str, Any]):
        """Validate the request and spawn the alignment task.

        Rejects concurrent runs, un-restored interrupted runs and invalid
        modes/options. Session parameters survive across runs until changed;
        the per-run run statistics are reset here.
        """
        if self.session_in_progress:
            raise AlignmentError("VAOC session control is in progress")
        if self.task is not None and not self.task.done():
            raise AlignmentError("VAOC automation is already running")
        if self.original is not None:
            raise AlignmentError("An interrupted VAOC run must be restored first")
        if mode not in ("start", "align"):
            raise AlignmentError("mode must be start or align")
        # Session parameters act as defaults; per-call overrides win over them.
        session = {k: v for k, v in self.session_params.items() if k != "prompt_mode"}
        merged = {**self.defaults, **session, **overrides}
        options = parse_settings(self.defaults, merged)
        self.status = {"state": "starting", "message": "Checking printer", "mode": mode,
                   "full_auto": options["full_auto"]}
        self.reset_run_stats()
        self.decision = asyncio.Queue(maxsize=1)
        self.action_pending = False
        self.task = asyncio.create_task(self.run(mode, options))

    async def query(self):
        names = [
            "print_stats", "toolhead", "gcode_move", "save_variables",
            "gcode_macro _VAOC", "gcode_macro RatOS", "gcode_macro T0",
            "gcode_macro T1", "dual_carriage",
        ]
        return await self.klippy.query_objects({name: None for name in names})

    def check_printer(self, status: dict[str, Any], started: bool):
        if status["print_stats"]["state"] in ("printing", "paused"):
            raise AlignmentError("Cannot align during an active or paused print")
        if "xyz" not in status["toolhead"]["homed_axes"]:
            raise AlignmentError("Home all axes before starting automatic VAOC")
        if bool(status["gcode_macro _VAOC"]["is_started"]) != started:
            raise AlignmentError("VAOC session state changed unexpectedly")
        if "done" not in status["gcode_macro _VAOC"]:
            raise AlignmentError("gcode_macro _VAOC must define variable_done")
        if int(status["gcode_macro RatOS"]["default_toolhead"]) != 0:
            raise AlignmentError("Automatic alignment currently requires T0 as the default tool")

    async def capture_calibration_snapshot(self, tool: int, search_radius_mm: float = 1.5):
        before = await self.check_active(tool)
        await self.klippy.run_gcode("M400")
        await asyncio.sleep(max(2.0, float(self.defaults["settle_seconds"])))
        before = await self.check_active(tool)
        position = before["gcode_move"]["gcode_position"]
        variables = before["save_variables"]["variables"]
        if abs(position[2] - float(variables["idex_zcontrolpoint"])) > 0.0001:
            raise AlignmentError("Calibration toolhead Z changed from the VAOC control point")
        if (abs(position[0] - float(variables["idex_xcontrolpoint"])) > 4.01
                or abs(position[1] - float(variables["idex_ycontrolpoint"])) > 4.01):
            raise AlignmentError("Calibration jog exceeded the two-millimeter bound")
        response = await AsyncHTTPClient().fetch(
            HTTPRequest(self.snapshot_url, request_timeout=10, connect_timeout=5,
                        headers={"Cache-Control": "no-cache"})
        )
        if len(response.body) > 20 * 1024 * 1024:
            raise AlignmentError("Snapshot is larger than 20 MiB")
        sizes = variables.get("nozzle_sizes")
        if not isinstance(sizes, (list, tuple)) or len(sizes) <= tool:
            raise AlignmentError("saved_variables.nozzle_sizes is missing for the active tool")
        nozzle = float(sizes[tool])
        if not math.isfinite(nozzle) or not 0.1 <= nozzle <= 2:
            raise AlignmentError("Invalid saved nozzle diameter")
        provisional_ppm = float(self.defaults["pixels_per_mm"])
        if not 5 <= provisional_ppm <= 5000:
            provisional_ppm = 160
        provisional_outer = float(self.defaults["outer_diameter_mm"])
        if not 0.5 <= provisional_outer <= 30:
            provisional_outer = 12.5
        width = int(self.defaults["image_width"] or 3840)
        height = int(self.defaults["image_height"] or 3104)
        image = base64.b64encode(response.body).decode("ascii")
        result = await self.vision({
            "operation": "calibration_detect", "image": image,
            "pixels_per_mm": provisional_ppm,
            "nozzle_diameter": nozzle,
            "search_radius_mm": search_radius_mm,
        })
        annotation = {
            "source": "assisted_vaoc_calibration",
            "tool": f"T{tool}",
            "position": position,
            "settings": {"pixels_per_mm": provisional_ppm,
                          "outer_diameter_mm": provisional_outer,
                          "nozzle_diameter_mm": nozzle,
                          "jog_mm": self.status.get("jog_mm")},
            "vision_operation": "calibration_detect",
        }
        if "error" in result:
            annotation["vision_outcome"] = "error"
            annotation["vision_error"] = result.get("error")
            if self.archive is not None:
                await self.archive.store(response.body, annotation)
            preview = result.get("preview")
            if preview:
                self.status["images"] = {f"T{tool}": preview}
            raise DetectionError(f"T{tool}: {result['error']}")
        annotation["vision_outcome"] = "detected"
        annotation["detection"] = self.annotation_detection(result)
        if self.archive is not None:
            await self.archive.store(response.body, annotation)
            self.bump("archived_snapshots")
        self.bump("captures")
        if (result["width"], result["height"]) != (width, height):
            raise AlignmentError("Snapshot resolution differs from the calibrated resolution")
        current = await self.check_active(tool)
        if current["gcode_move"]["gcode_position"] != position:
            raise AlignmentError("Printer position changed during calibration image recognition")
        result["machine_xy"] = [float(position[0]), float(position[1])]
        result["machine_position"] = [float(position[0]), float(position[1]), float(position[2])]
        result["control_point"] = [float(variables[key]) for key in
                       ("idex_xcontrolpoint", "idex_ycontrolpoint", "idex_zcontrolpoint")]
        result["saved_offsets"] = [float(variables[key]) for key in ("idex_xoffset", "idex_yoffset")]
        result["source_image"] = image
        result["nozzle_diameter_mm"] = nozzle
        return result

    async def confirm_calibration_origin(self, origin_xy: list[float], tol: float = 0.02,
                                         origin_center_px: list[float] | None = None,
                                         provisional_ppm: float | None = None):
        """Verify the toolhead physically returned to the calibration origin.

        The gcode-position check catches commanded-vs-expected mismatches;
        when an optical reference is supplied, a post-Y-return snapshot
        verifies the nozzle hole is actually back at the origin's image
        position — detecting mechanical slip that gcode cannot see.
        """
        status = await self.check_active(0)
        position = status["gcode_move"]["gcode_position"]
        if math.dist(position[:2], origin_xy) > tol:
            raise AlignmentError(
                f"T0 has not returned to the calibration origin within {tol:.2f} mm")
        if origin_center_px is None:
            return
        optical = await self.capture_calibration_snapshot(0)
        dx_mm = (optical["center"][0] - origin_center_px[0]) / provisional_ppm
        dy_mm = (optical["center"][1] - origin_center_px[1]) / provisional_ppm
        if math.hypot(dx_mm, dy_mm) > tol:
            raise AlignmentError(
                f"T0 did not mechanically return to the calibration origin after the Y jog "
                f"(optical residual {math.hypot(dx_mm, dy_mm):.3f} mm exceeds {tol:.2f} mm). "
                "Reduce the calibration jog or check T0 carriage/belt for slip.")

    async def check_active(self, tool: int):
        status = await self.query()
        self.check_printer(status, True)
        if (not status[f"gcode_macro T{tool}"]["active"]
                or status[f"gcode_macro T{1 - tool}"]["active"]):
            raise AlignmentError("Active tool changed unexpectedly")
        expected_carriage = "primary" if tool == 1 else "inactive"
        if status["dual_carriage"]["carriage_1"].lower() != expected_carriage:
            raise AlignmentError("Active carriage does not match the selected tool")
        return status

    async def capture(self, tool: int, options: dict[str, Any], expected_position=None):
        await self.check_active(tool)
        await self.klippy.run_gcode("M400")
        await asyncio.sleep(max(2.0, options["settle_seconds"]))
        before = await self.check_active(tool)
        variables = before["save_variables"]["variables"]
        position = before["gcode_move"]["gcode_position"]
        if expected_position is None:
            expected_position = [float(variables[key]) for key in
                                 ("idex_xcontrolpoint", "idex_ycontrolpoint", "idex_zcontrolpoint")]
        if any(abs(position[i] - expected_position[i]) > 0.0001 for i in range(3)):
            raise AlignmentError("Tool is not at the expected VAOC position")
        sizes = variables.get("nozzle_sizes")
        if not isinstance(sizes, (list, tuple)) or len(sizes) <= tool:
            raise AlignmentError("saved_variables.nozzle_sizes is missing for the active tool")
        nozzle = float(sizes[tool])
        if not math.isfinite(nozzle) or not 0.1 <= nozzle <= 2:
            raise AlignmentError("Invalid saved nozzle diameter")
        captures = []
        current = before
        sample = 1
        attempt = 0
        ring_recaptures = 0
        fallback_rejections = 0
        while sample <= 3:
            self.check_abort()
            attempt += 1
            response = await AsyncHTTPClient().fetch(
                HTTPRequest(self.snapshot_url, request_timeout=10, connect_timeout=5,
                            headers={"Cache-Control": "no-cache"})
            )
            if len(response.body) > 20 * 1024 * 1024:
                raise AlignmentError("Snapshot is larger than 20 MiB")
            current = await self.check_active(tool)
            if (current["gcode_move"]["gcode_position"] != position
                    or current["save_variables"]["variables"] != variables):
                raise AlignmentError("Printer position or saved variables changed during capture")
            image = base64.b64encode(response.body).decode("ascii")
            result = await self.vision({
                "operation": "detect", "image": image,
                "pixels_per_mm": options["pixels_per_mm"],
                "outer_diameter": options["outer_diameter_mm"],
                "nozzle_diameter": nozzle,
                "max_hole_offset_mm": options["max_hole_offset_mm"],
            })
            annotation = {
                "source": "automatic_vaoc",
                "mode": self.status.get("mode"),
                "iteration": self.status.get("iteration"),
                "tool": f"T{tool}",
                "sample": sample,
                "capture_attempt": attempt,
                "nozzle_diameter_mm": nozzle,
                "position": position,
                "settings": self.annotation_settings(options),
                "vision_operation": "detect",
            }
            if "error" in result:
                annotation["vision_outcome"] = "error"
                annotation["vision_error"] = result.get("error")
                if result.get("error_code"):
                    annotation["vision_error_code"] = result["error_code"]
                if self.archive is not None:
                    await self.archive.store(response.body, annotation)
                    self.bump("archived_snapshots")
                if result.get("error_code") == "outer_not_found" and ring_recaptures < 3:
                    ring_recaptures += 1
                    self.bump("ring_recaptures")
                    self.set_status("running", f"T{tool} outer ring not found; recapturing ({ring_recaptures}/3).",
                                    images={})
                    await asyncio.sleep(0.25)
                    continue
                self.bump("detection_failures")
                self.status["images"] = {f"T{tool}": result["preview"]}
                raise DetectionError(f"T{tool}: {result['error']}")
            annotation["vision_outcome"] = "detected"
            annotation["detection"] = self.annotation_detection(result)
            if self.archive is not None:
                await self.archive.store(response.body, annotation)
                self.bump("archived_snapshots")
            if options["full_auto"]:
                # A fallback detection that fails full-auto validation is
                # retried automatically: fresh frames usually clear glare or
                # lighting glitches.  Only a sustained failure escalates as
                # a DetectionError, which feeds the run-level retry budget
                # and finally the operator.
                try:
                    validate_full_auto_detection(result, nozzle, allow_reviewable_fallback=True)
                except DetectionError as exc:
                    fallback_rejections += 1
                    if fallback_rejections < FULL_AUTO_FALLBACK_RETRIES:
                        self.bump("auto_retries")
                        self.set_status(
                            "running",
                            f"T{tool} fallback detection rejected ({exc}); "
                            f"recapturing ({fallback_rejections}/{FULL_AUTO_FALLBACK_RETRIES}).",
                            images={})
                        await asyncio.sleep(0.25)
                        continue
                    self.bump("detection_failures")
                    self.status["images"] = {f"T{tool}": result.get("preview")}
                    raise DetectionError(
                        f"T{tool}: {exc} Fallback validation failed "
                        f"{FULL_AUTO_FALLBACK_RETRIES} times.") from exc
            if (result["width"], result["height"]) != (options["image_width"], options["image_height"]):
                raise AlignmentError("Snapshot resolution differs from the calibrated resolution")
            current = await self.check_active(tool)
            if (current["gcode_move"]["gcode_position"] != position
                    or current["save_variables"]["variables"] != variables):
                raise AlignmentError("Printer position or saved variables changed during recognition")
            if result.get("outer_method") in ("targeted_circle", "saturated_color"):
                preview = result.get("preview")
                if not preview:
                    raise DetectionError(f"T{tool}: Fallback detection has no review image")
                if options["full_auto"]:
                    # True full-auto trusts validated fallback detections and keeps
                    # converging without pausing for operator review.
                    self.bump("fallbacks_accepted")
                    self.set_status(
                        "running",
                        f"T{tool} fallback detection accepted automatically "
                        f"(method: {result.get('outer_method')}, snapshot {sample} of 3).")
                else:
                    self.check_abort()
                    self.set_status("awaiting_fallback_confirmation",
                                    f"Review T{tool} fallback detection, snapshot {sample} of 3.",
                                    tool=f"T{tool}", images={f"T{tool}": preview})
                    choice = await self.decision.get()
                    if choice == "abort":
                        raise AbortRequested()
                    self.bump("fallbacks_approved_by_operator")
                    self.action_pending = False
                    self.set_status("running", f"Checking T{tool} fallback detection.")
                    self.check_abort()
                    current = await self.check_active(tool)
                    if (current["gcode_move"]["gcode_position"] != position
                            or current["save_variables"]["variables"] != variables):
                        raise AlignmentError("Printer position or saved variables changed during fallback review")
                    self.check_abort()
                    if choice == "retry":
                        continue
            captures.append((image, result))
            sample += 1
        try:
            image, result = select_representative(captures, options)
        except DetectionError as exc:
            self.status["images"] = {f"T{tool}": captures[-1][1]["preview"]}
            raise DetectionError(f"T{tool}: {exc}") from exc
        return image, result, current

    async def vision(self, request: dict[str, Any]):
        """Run the external vision worker on a snapshot request."""
        proc = await asyncio.create_subprocess_exec(
            self.python, str(self.worker), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(json.dumps(request).encode()), timeout=45
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise AlignmentError("Image recognition timed out")
        if proc.returncode:
            raise AlignmentError(f"Image recognition failed: {err.decode(errors='replace')[-1000:]}")
        return json.loads(out)

    async def restore(self):
        """Restore the journaled original offsets after a failed or aborted
        run; leaves the VAOC session open."""
        if self.original is None:
            raise AlignmentError("No saved offsets to restore")
        status = await self.query()
        if status["print_stats"]["state"] in ("printing", "paused"):
            raise AlignmentError("Cannot restore offsets during an active or paused print")
        x, y = self.original["x"], self.original["y"]
        control = ""
        if "control_x" in self.original and "control_y" in self.original:
            control = (f" CONTROL_X={self.original['control_x']:.12f}"
                       f" CONTROL_Y={self.original['control_y']:.12f}")
        await self.klippy.run_gcode(f"_UBOE_VAOC_GUARDED_RESTORE X={x:.12f} Y={y:.12f}{control}")
        await self.database.delete_item("uboe_vaoc", "pending")
        self.original = None

    async def review_centered_position(self, tool: int, options: dict[str, Any], expected_position):
        while True:
            self.set_status("running", f"Measuring T{tool} after the correction.", images={})
            try:
                image, detection, measured = await self.capture(tool, options, expected_position=expected_position)
            except DetectionError as exc:
                self.set_status("intervention", str(exc), tool=f"T{tool}")
                if await self.decision.get() == "abort":
                    raise AbortRequested()
                self.action_pending = False
                continue
            self.check_abort()
            nozzle = measured["save_variables"]["variables"]["nozzle_sizes"][tool]
            result = await self.vision({
                "operation": "calibration_preview", "image": image,
                "pixel_to_xy": options["pixel_to_xy"],
                "reference": [options["image_width"] / 2, options["image_height"] / 2],
                "point": detection["center"], "hole_diameter_mm": nozzle,
                "outer_diameter_mm": options["outer_diameter_mm"],
            })
            self.check_abort()
            self.set_status("awaiting_center_confirmation", f"Review T{tool} after the correction.",
                            tool=f"T{tool}", images={f"T{tool}": result["preview"]},
                            center_error_mm=math.hypot(*camera_center_offset(detection["center"], options)))
            choice = await self.decision.get()
            if choice == "abort":
                raise AbortRequested()
            self.action_pending = False
            if choice == "retry":
                continue
            self.set_status("running", f"Checking T{tool} after review.")
            current = await self.check_active(tool)
            if (current["gcode_move"]["gcode_position"] != measured["gcode_move"]["gcode_position"] or
                    current["save_variables"]["variables"] != measured["save_variables"]["variables"]):
                raise AlignmentError("Printer position or saved variables changed during post-move review")
            self.check_abort()
            return

    async def run(self, mode: str, options: dict[str, Any]):
        try:
            self.check_abort()
            status = await self.query()
            self.check_printer(status, mode == "align")
            values = status["save_variables"]["variables"]
            original = {"x": float(values["idex_xoffset"]), "y": float(values["idex_yoffset"]),
                        "control_x": float(values["idex_xcontrolpoint"]),
                        "control_y": float(values["idex_ycontrolpoint"])}
            if not all(math.isfinite(v) for v in original.values()):
                raise AlignmentError("Current XY offsets are invalid")
            await self.database.insert_item("uboe_vaoc", "pending", original)
            self.original = original
            await self.klippy.run_gcode("SET_GCODE_VARIABLE MACRO=_VAOC VARIABLE=done VALUE=False")
            if mode == "start":
                self.check_abort()
                await self.klippy.run_gcode("_UBOE_VAOC_GUARDED_START\nM400")
                self.check_printer(await self.query(), True)
            stable = 0
            total = 0.0
            iteration = 0
            centering_attempts = 0
            detection_failures = 0
            while iteration < options["max_iterations"]:
                self.check_abort()
                self.set_status("running", "Measuring both nozzles", iteration=iteration + 1,
                                stable_iterations=stable, correction_xy=None, images={})
                try:
                    await self.klippy.run_gcode("_UBOE_VAOC_GUARDED_LOAD T=0\nM400")
                    self.check_abort()
                    image0, t0, status0 = await self.capture(0, options)
                    self.bump("captures")
                    self.check_abort()
                    center_x, center_y = camera_center_correction(t0["center"], options)
                    center_step = math.hypot(center_x, center_y)
                    reference_error = math.hypot(*camera_center_offset(t0["center"], options))
                    if reference_error >= options["tolerance_mm"]:
                        if centering_attempts >= options["max_iterations"] or total + center_step > options["max_total_mm"]:
                            raise AlignmentError("Camera centering exceeded the configured motion or iteration limit")
                        if not options["full_auto"]:
                            nozzle = status0["save_variables"]["variables"]["nozzle_sizes"][0]
                            result = await self.vision({
                                "operation": "calibration_preview", "image": image0,
                                "pixel_to_xy": options["pixel_to_xy"],
                                "reference": [options["image_width"] / 2, options["image_height"] / 2],
                                "point": t0["center"], "hole_diameter_mm": nozzle,
                                "outer_diameter_mm": options["outer_diameter_mm"],
                            })
                            self.set_status("awaiting_reference_center",
                                            "Review T0 detection and the camera-centering move.",
                                            images={"T0": result["preview"]},
                                            correction_xy=[center_x, center_y])
                            choice = await self.decision.get()
                            if choice == "abort":
                                await self.restore()
                                self.set_status("aborted", "Original XY offsets and control point restored. VAOC was left open.")
                                return
                            self.action_pending = False
                            if choice == "retry":
                                continue
                        else:
                            self.set_status("running", "Centering T0 over the camera.",
                                            correction_xy=[center_x, center_y])
                        current = await self.check_active(0)
                        position = current["gcode_move"]["gcode_position"]
                        saved = current["save_variables"]["variables"]
                        if (position != status0["gcode_move"]["gcode_position"] or
                                saved != status0["save_variables"]["variables"]):
                            raise AlignmentError("Printer position or saved variables changed before T0 centering")
                        self.check_abort()
                        await self.klippy.run_gcode(
                            f"_UBOE_VAOC_GUARDED_CENTER_REFERENCE X={center_x:.6f} Y={center_y:.6f} "
                            f"EXPECTED_X={position[0]:.9f} EXPECTED_Y={position[1]:.9f} "
                            f"OFFSET_X={saved['idex_xoffset']:.9f} OFFSET_Y={saved['idex_yoffset']:.9f} "
                            f"CONTROL_X={saved['idex_xcontrolpoint']:.9f} "
                            f"CONTROL_Y={saved['idex_ycontrolpoint']:.9f} "
                            f"CONTROL_Z={saved['idex_zcontrolpoint']:.9f}\nM400")
                        total += center_step
                        centering_attempts += 1
                        self.bump("centering_moves")
                        stable = 0
                        if not options["full_auto"]:
                            expected = [position[0] + center_x, position[1] + center_y, position[2]]
                            await self.review_centered_position(0, options, expected)
                        continue
                    await self.check_active(0)
                    await self.klippy.run_gcode("_UBOE_VAOC_GUARDED_LOAD T=1\nM400")
                    self.check_abort()
                    image1, t1, status1 = await self.capture(1, options)
                    self.bump("captures")
                    self.check_abort()
                except DetectionError as exc:
                    if options["full_auto"]:
                        # True full-auto retries transient detection failures itself;
                        # only a sustained failure breaks out to the operator.
                        detection_failures += 1
                        if detection_failures <= FULL_AUTO_DETECTION_RETRIES:
                            self.bump("auto_retries")
                            self.set_status(
                                "running",
                                f"{exc} Retrying automatically "
                                f"({detection_failures}/{FULL_AUTO_DETECTION_RETRIES}).")
                            await asyncio.sleep(0.25)
                            continue
                        self.status["images"] = {}
                        self.bump("operator_interventions")
                        self.set_status(
                            "intervention",
                            f"{exc} Full-auto exhausted its {FULL_AUTO_DETECTION_RETRIES} automatic retries; "
                            "operator review required.")
                        if await self.decision.get() == "abort":
                            await self.restore()
                            self.set_status("aborted", "Journaled values restored. VAOC was left open.")
                            return
                        self.action_pending = False
                        stable = 0
                        continue
                    self.set_status("intervention", str(exc), tool=None)
                    if await self.decision.get() == "abort":
                        await self.restore()
                        self.set_status("aborted", "Journaled values restored. VAOC was left open.")
                        return
                    self.action_pending = False
                    stable = 0
                    continue
                detection_failures = 0
                keys = ("idex_xcontrolpoint", "idex_ycontrolpoint", "idex_zcontrolpoint",
                        "idex_xoffset", "idex_yoffset")
                if any(status0["save_variables"]["variables"][key] !=
                       status1["save_variables"]["variables"][key] for key in keys):
                    raise AlignmentError("VAOC control point or offsets changed during measurement")
                iteration += 1
                self.current_run_stats()["iterations"] = iteration
                dx = t1["center"][0] - t0["center"][0]
                dy = t1["center"][1] - t0["center"][1]
                a, b, c, d = options["pixel_to_xy"]
                x, y = -(a * dx + b * dy), -(c * dx + d * dy)
                residual = math.hypot(x, y)
                t1_error = math.hypot(*camera_center_offset(t1["center"], options))
                centered = reference_error < options["tolerance_mm"] and t1_error < options["tolerance_mm"]
                stable = stable + 1 if centered and residual < options["tolerance_mm"] else 0
                self.status.update(residual_mm=residual, correction_xy=[x, y],
                                   camera_center_errors_mm=[reference_error, t1_error],
                                   iteration=iteration, stable_iterations=stable)
                if stable >= options["stable_iterations"]:
                    previews = {}
                    for tool, image, detection in ((0, image0, t0), (1, image1, t1)):
                        nozzle = status0["save_variables"]["variables"]["nozzle_sizes"][tool]
                        result = await self.vision({
                            "operation": "calibration_preview", "image": image,
                            "pixel_to_xy": options["pixel_to_xy"],
                            "reference": [options["image_width"] / 2, options["image_height"] / 2],
                            "point": detection["center"],
                            "hole_diameter_mm": nozzle,
                            "outer_diameter_mm": options["outer_diameter_mm"],
                        })
                        previews[f"T{tool}"] = result["preview"]
                    # Report the converged result to the console before asking
                    # the operator (or proceeding automatically).
                    stats = self.current_run_stats()
                    await log_to_console(
                        self.klippy,
                        "\n".join([
                            f"Full-auto VAOC converged after {stats['iterations']} iterations.",
                            f"XY residual {residual:.4f} mm; "
                            f"T0 camera error {reference_error:.4f} mm; "
                            f"T1 camera error {t1_error:.4f} mm.",
                            f"Corrections {stats['corrections_applied']}, "
                            f"centering moves {stats['centering_moves']}, "
                            f"fallbacks {stats['fallbacks_accepted'] + stats['fallbacks_approved_by_operator']}, "
                            f"recaptures {stats['ring_recaptures']}, "
                            f"auto-retries {stats['auto_retries']}.",
                            f"Review snapshots: {self.review_url}",
                        ]),
                        severity="success",
                        reason="End of calibration",
                    )
                    if not options["final_confirmation"]:
                        choice = "accept"
                    else:
                        self.set_status("awaiting_confirmation", "Review the nozzles before accepting.",
                                        images=previews)
                        choice = await self.decision.get()
                    if choice == "abort":
                        await self.restore()
                        self.set_status("aborted", "Journaled values restored. VAOC was left open.")
                        return
                    if choice == "accept":
                        current = await self.check_active(1)
                        if (current["gcode_move"]["gcode_position"] != status1["gcode_move"]["gcode_position"]
                                or any(current["save_variables"]["variables"][key] !=
                                       status1["save_variables"]["variables"][key] for key in keys)):
                            raise AlignmentError("Printer position or offsets changed before confirmation")
                        if mode == "start":
                            position = current["gcode_move"]["gcode_position"]
                            saved = current["save_variables"]["variables"]
                            await self.klippy.run_gcode(
                                f"_UBOE_VAOC_GUARDED_END EXPECTED_X={position[0]:.9f} "
                                f"EXPECTED_Y={position[1]:.9f} OFFSET_X={saved['idex_xoffset']:.9f} "
                                f"OFFSET_Y={saved['idex_yoffset']:.9f} "
                                f"CONTROL_X={saved['idex_xcontrolpoint']:.9f} "
                                f"CONTROL_Y={saved['idex_ycontrolpoint']:.9f} "
                                f"CONTROL_Z={saved['idex_zcontrolpoint']:.9f}\nM400"
                            )
                        await self.database.delete_item("uboe_vaoc", "pending")
                        self.original = None
                        self.set_status("completed", "Alignment accepted.",
                                        run_stats=dict(self.current_run_stats()),
                                        images=previews)
                        return
                    stable = 0
                    self.action_pending = False
                    continue
                if centered and residual < options["tolerance_mm"]:
                    continue
                if t1_error >= options["tolerance_mm"]:
                    x, y = camera_center_correction(t1["center"], options)
                    step = math.hypot(x, y)
                else:
                    step = min(residual, options["max_step_mm"])
                    x *= step / residual
                    y *= step / residual
                if total + step > options["max_total_mm"]:
                    raise AlignmentError("Correction exceeds configured safety limit")
                self.status["correction_xy"] = [x, y]
                if not options["full_auto"]:
                    previews = {}
                    for tool, image, detection in ((0, image0, t0), (1, image1, t1)):
                        nozzle = status0["save_variables"]["variables"]["nozzle_sizes"][tool]
                        result = await self.vision({
                            "operation": "calibration_preview", "image": image,
                            "pixel_to_xy": options["pixel_to_xy"],
                            "reference": [options["image_width"] / 2, options["image_height"] / 2],
                            "point": detection["center"],
                            "hole_diameter_mm": nozzle,
                            "outer_diameter_mm": options["outer_diameter_mm"],
                        })
                        previews[f"T{tool}"] = result["preview"]
                    self.set_status("awaiting_detection_confirmation",
                                    "Verify both detected holes before the correction.", images=previews)
                    choice = await self.decision.get()
                    if choice == "abort":
                        await self.restore()
                        self.set_status("aborted", "Journaled values restored. VAOC was left open.")
                        return
                    if choice == "retry":
                        stable = 0
                        self.action_pending = False
                        continue
                    self.action_pending = False
                    self.set_status("running", "Applying approved correction.", images={})
                else:
                    self.set_status("running", "Centering T1 over the camera.", correction_xy=[x, y])
                self.check_abort()
                status = await self.check_active(1)
                position = status["gcode_move"]["gcode_position"]
                saved = status["save_variables"]["variables"]
                if (position != status1["gcode_move"]["gcode_position"] or
                        any(saved[key] != status1["save_variables"]["variables"][key] for key in keys)):
                    raise AlignmentError("Printer position or offsets changed before correction")
                self.check_abort()
                await self.klippy.run_gcode(
                    f"_UBOE_VAOC_GUARDED_CORRECT X={x:.6f} Y={y:.6f} "
                    f"EXPECTED_X={position[0]:.9f} EXPECTED_Y={position[1]:.9f} "
                    f"OFFSET_X={saved['idex_xoffset']:.9f} OFFSET_Y={saved['idex_yoffset']:.9f} "
                    f"CONTROL_X={saved['idex_xcontrolpoint']:.9f} "
                    f"CONTROL_Y={saved['idex_ycontrolpoint']:.9f} "
                    f"CONTROL_Z={saved['idex_zcontrolpoint']:.9f}"
                )
                total += step
                self.bump("corrections_applied")
                if not options["full_auto"]:
                    expected = [position[0] + x, position[1] + y, position[2]]
                    await self.review_centered_position(1, options, expected)
            raise AlignmentError("Alignment did not converge within the iteration limit")
        except AbortRequested:
            try:
                if self.original is not None:
                    await self.restore()
                    message = "Journaled values restored. VAOC was left open."
                else:
                    message = "Run aborted before changing offsets."
                self.set_status("aborted", message)
            except Exception as exc:
                logging.exception("Automatic VAOC offset restoration failed")
                self.set_status("recovery", f"Offset restoration failed: {exc}. Use recovery before printing.")
        except Exception as exc:
            logging.exception("Automatic VAOC failed")
            message = str(exc)
            if self.original is not None:
                try:
                    await self.restore()
                    message += " Journaled values restored; VAOC was left open."
                except Exception as restore_exc:
                    logging.exception("Automatic VAOC offset restoration failed")
                    message += f" Offset restoration failed: {restore_exc}. Use recovery before printing."
            self.set_status("recovery" if self.original is not None else "error", message)
        finally:
            self.action_pending = False


class DetectionError(AlignmentError):
    """Vision detection failed or produced an implausible result."""


class AbortRequested(Exception):
    """Raised inside a run loop when the operator issued an abort."""


def load_component(config: ConfigHelper) -> UboeVaoc:
    return UboeVaoc(config)
