"""Headless, operator-confirmed VAOC alignment."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import math
import pathlib
from typing import TYPE_CHECKING, Any

from tornado.httpclient import AsyncHTTPClient, HTTPRequest

from ..common import RequestType
from .uboe_vaoc_archive import SnapshotArchive

if TYPE_CHECKING:
    from ..common import WebRequest
    from ..confighelper import ConfigHelper


class AlignmentError(Exception):
    pass


def parse_settings(defaults: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "max_iterations", "stable_iterations", "tolerance_mm", "repeatability_mm", "max_step_mm",
        "max_total_mm", "settle_seconds", "pixels_per_mm", "outer_diameter_mm",
        "pixel_to_xy", "image_width", "image_height", "allow_unverified_motion",
        "max_hole_offset_mm",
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
    return result


def select_representative(captures: list[tuple[str, dict[str, Any]]],
                          options: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    a, b, c, d = options["pixel_to_xy"]
    distances = [0.0] * len(captures)
    for i, (_, left) in enumerate(captures):
        for j in range(i + 1, len(captures)):
            right = captures[j][1]
            dx = left["center"][0] - right["center"][0]
            dy = left["center"][1] - right["center"][1]
            distance = math.hypot(a * dx + b * dy, c * dx + d * dy)
            if distance >= options["repeatability_mm"]:
                raise DetectionError("Nozzle detection is not repeatable across snapshots")
            distances[i] += distance
            distances[j] += distance
    image, detection = captures[min(range(len(captures)), key=distances.__getitem__)]
    detection = dict(detection)
    detection["requires_confirmation"] = any(
        result.get("requires_confirmation", False) for _, result in captures
    )
    return image, detection


class UboeVaoc:
    def __init__(self, config: ConfigHelper):
        self.server = config.get_server()
        self.klippy = self.server.lookup_component("klippy_apis")
        self.database = self.server.lookup_component("database")
        self.snapshot_url = config.get("snapshot_url", "http://127.0.0.1:8080/?action=snapshot")
        self.python = config.get("vision_python", "/usr/bin/python3")
        self.review_url = config.get("review_url", "/server/uboe_vaoc/review").replace("\n", "").replace("\r", "")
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
            self.archive = SnapshotArchive(directory, credentials)
        self.defaults = {
            "max_iterations": config.getint("max_iterations", 10),
            "stable_iterations": config.getint("stable_iterations", 3),
            "tolerance_mm": config.getfloat("tolerance_mm", 0.03),
            "repeatability_mm": config.getfloat("repeatability_mm", None),
            "max_step_mm": config.getfloat("max_step_mm", 0.5),
            "max_total_mm": config.getfloat("max_total_mm", 2),
            "settle_seconds": config.getfloat("settle_seconds", 1),
            "pixels_per_mm": config.getfloat("pixels_per_mm", 0),
            "outer_diameter_mm": config.getfloat("outer_diameter_mm", 0),
            "max_hole_offset_mm": config.getfloat("max_hole_offset_mm", 1.5),
            "pixel_to_xy": config.get("pixel_to_xy", ""),
            "image_width": config.getint("image_width", 0),
            "image_height": config.getint("image_height", 0),
            "allow_unverified_motion": config.getboolean("allow_unverified_motion", False),
        }
        self.status: dict[str, Any] = {"state": "idle", "message": ""}
        self.task: asyncio.Task | None = None
        self.decision = asyncio.Queue(maxsize=1)
        self.action_pending = False
        self.original: dict[str, float] | None = None
        self.server.register_remote_method("uboe_vaoc_auto_start", self.remote_start)
        self.server.register_remote_method("uboe_vaoc_auto_align", self.remote_align)
        self.server.register_remote_method("uboe_vaoc_action", self.remote_action)
        self.server.register_remote_method("uboe_vaoc_show", self.remote_show)
        self.server.register_endpoint("/server/uboe_vaoc/status", RequestType.GET, self.get_status)
        self.server.register_endpoint("/server/uboe_vaoc/start", RequestType.POST, self.api_start)
        self.server.register_endpoint("/server/uboe_vaoc/action", RequestType.POST, self.api_action)
        self.server.register_endpoint(
            "/server/uboe_vaoc/review", RequestType.GET, self.get_review,
            wrap_result=False, content_type="text/html; charset=UTF-8",
        )
        self.server.register_notification("uboe_vaoc:status", "uboe_vaoc_status")

    async def component_init(self):
        self.original = await self.database.get_item("uboe_vaoc", "pending", None)
        if self.original is not None:
            self.set_status("recovery", "An interrupted run needs its original XY offsets restored.")
        if self.archive is not None:
            await self.archive.start()

    async def close(self):
        if self.archive is not None:
            await self.archive.close()

    def set_status(self, state: str, message: str, **values: Any):
        self.status.update(state=state, message=message, **values)
        notification = {k: v for k, v in self.status.items() if k != "images"}
        self.server.send_event("uboe_vaoc:status", notification)
        if state in ("intervention", "awaiting_detection_confirmation", "awaiting_confirmation", "recovery"):
            self.show_prompt()
        elif state == "error":
            self.server.send_event("server:gcode_response", f"!! Automatic VAOC failed: {message}")
        logging.info("VAOC auto alignment: %s: %s", state, message)

    async def get_status(self, request: WebRequest):
        status = dict(self.status)
        if self.archive is not None:
            status["snapshot_archive"] = {
                "backend": self.archive.backend,
                "pending": self.archive.pending,
                "error": self.archive.error,
                "incomplete": self.archive.incomplete,
            }
        return status

    async def get_review(self, request: WebRequest):
        return self.review_page.read_text(encoding="utf-8")

    def show_prompt(self):
        state = self.status["state"]
        buttons = {
            "intervention": [("Retry", "UBOE_AUTO_VAOC_RETRY", "primary"),
                             ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_detection_confirmation": [("Approve correction", "UBOE_AUTO_VAOC_APPROVE", "warning"),
                                                 ("Retry", "UBOE_AUTO_VAOC_RETRY", "primary"),
                                                 ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "awaiting_confirmation": [("Accept alignment", "UBOE_AUTO_VAOC_ACCEPT", "primary"),
                                      ("Retry", "UBOE_AUTO_VAOC_RETRY", "warning"),
                                      ("Abort", "UBOE_AUTO_VAOC_ABORT", "error")],
            "recovery": [("Restore offsets", "UBOE_AUTO_VAOC_ABORT", "error")],
        }.get(state)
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
        if "residual_mm" in self.status:
            lines.append(f"action:prompt_text Measured XY residual: {self.status['residual_mm']:.4f} mm")
        lines.append("action:prompt_button_group_start")
        lines.extend(f"action:prompt_button {label}|{command}|{color}" for label, command, color in buttons)
        lines.extend(("action:prompt_button_group_end", "action:prompt_show"))
        for line in lines:
            self.server.send_event("server:gcode_response", f"// {line}")

    def remote_show(self):
        self.show_prompt()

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

    async def remote_action(self, action: str):
        try:
            await self.action(action)
        except Exception as exc:
            logging.exception("Automatic VAOC action failed")
            self.server.send_event("server:gcode_response", f"!! Automatic VAOC action failed: {exc}")

    async def action(self, action: str):
        if self.status["state"] == "recovery" and action == "abort":
            if self.action_pending:
                raise self.server.error("Offset restoration is already in progress", 409)
            self.action_pending = True
            try:
                await self.restore()
                self.server.send_event("server:gcode_response", "// action:prompt_end")
                self.set_status("aborted", "Original XY offsets restored. VAOC was left open.")
            finally:
                self.action_pending = False
            return
        allowed = {
            "starting": {"abort"},
            "running": {"abort"},
            "intervention": {"retry", "abort"},
            "awaiting_detection_confirmation": {"approve", "retry", "abort"},
            "awaiting_confirmation": {"accept", "retry", "abort"},
        }
        if action not in allowed.get(self.status["state"], set()) or self.action_pending:
            raise self.server.error("Action is not valid for the current VAOC state", 409)
        self.action_pending = True
        self.decision.put_nowait(action)
        self.server.send_event("server:gcode_response", "// action:prompt_end")
        if action == "abort" and self.status["state"] in ("starting", "running"):
            self.set_status(self.status["state"], "Abort requested; waiting for current operation.")

    def check_abort(self):
        if not self.decision.empty():
            action = self.decision.get_nowait()
            if action == "abort":
                raise AbortRequested()
            raise AlignmentError(f"Unexpected action while running: {action}")

    def remote_start(self, **overrides: Any):
        self._remote("start", overrides)

    def remote_align(self, **overrides: Any):
        self._remote("align", overrides)

    def _remote(self, mode: str, overrides: dict[str, Any]):
        try:
            self.start(mode, overrides)
        except (AlignmentError, TypeError, ValueError) as exc:
            logging.error("VAOC auto alignment request rejected: %s", exc)
            self.server.send_event("server:gcode_response", f"!! Automatic VAOC request rejected: {exc}")
            if self.task is None or self.task.done():
                self.set_status("error", str(exc))

    def start(self, mode: str, overrides: dict[str, Any]):
        if self.task is not None and not self.task.done():
            raise AlignmentError("VAOC automation is already running")
        if self.original is not None:
            raise AlignmentError("An interrupted VAOC run must be restored first")
        if mode not in ("start", "align"):
            raise AlignmentError("mode must be start or align")
        options = parse_settings(self.defaults, overrides)
        self.status = {"state": "starting", "message": "Checking printer", "mode": mode}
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

    async def capture(self, tool: int, options: dict[str, Any]):
        await self.check_active(tool)
        await self.klippy.run_gcode("M400")
        await asyncio.sleep(options["settle_seconds"])
        before = await self.check_active(tool)
        variables = before["save_variables"]["variables"]
        position = before["gcode_move"]["gcode_position"]
        if any(abs(position[i] - float(variables[key])) > 0.0001 for i, key in
               enumerate(("idex_xcontrolpoint", "idex_ycontrolpoint", "idex_zcontrolpoint"))):
            raise AlignmentError("Tool is not at the saved VAOC control point")
        sizes = variables.get("nozzle_sizes")
        if not isinstance(sizes, (list, tuple)) or len(sizes) <= tool:
            raise AlignmentError("saved_variables.nozzle_sizes is missing for the active tool")
        nozzle = float(sizes[tool])
        if not math.isfinite(nozzle) or not 0.1 <= nozzle <= 2:
            raise AlignmentError("Invalid saved nozzle diameter")
        captures = []
        current = before
        for sample in range(1, 4):
            self.check_abort()
            response = await AsyncHTTPClient().fetch(
                HTTPRequest(self.snapshot_url, request_timeout=10, connect_timeout=5,
                            headers={"Cache-Control": "no-cache"})
            )
            if self.archive is not None:
                await self.archive.store(response.body, {
                    "source": "automatic_vaoc",
                    "mode": self.status.get("mode"),
                    "iteration": self.status.get("iteration"),
                    "tool": f"T{tool}",
                    "sample": sample,
                    "nozzle_diameter_mm": nozzle,
                    "position": position,
                    "settings": options,
                })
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
            if "error" in result:
                self.status["images"] = {f"T{tool}": result["preview"]}
                raise DetectionError(f"T{tool}: {result['error']}")
            if (result["width"], result["height"]) != (options["image_width"], options["image_height"]):
                raise AlignmentError("Snapshot resolution differs from the calibrated resolution")
            current = await self.check_active(tool)
            if (current["gcode_move"]["gcode_position"] != position
                    or current["save_variables"]["variables"] != variables):
                raise AlignmentError("Printer position or saved variables changed during recognition")
            captures.append((image, result))
        try:
            image, result = select_representative(captures, options)
        except DetectionError:
            self.status["images"] = {f"T{tool}": captures[-1][1]["preview"]}
            raise
        return image, result, current

    async def vision(self, request: dict[str, Any]):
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
        if self.original is None:
            raise AlignmentError("No saved offsets to restore")
        status = await self.query()
        if status["print_stats"]["state"] in ("printing", "paused"):
            raise AlignmentError("Cannot restore offsets during an active or paused print")
        x, y = self.original["x"], self.original["y"]
        await self.klippy.run_gcode(f"_UBOE_VAOC_GUARDED_RESTORE X={x:.12f} Y={y:.12f}")
        await self.database.delete_item("uboe_vaoc", "pending")
        self.original = None

    async def run(self, mode: str, options: dict[str, Any]):
        try:
            self.check_abort()
            status = await self.query()
            self.check_printer(status, mode == "align")
            values = status["save_variables"]["variables"]
            original = {"x": float(values["idex_xoffset"]), "y": float(values["idex_yoffset"])}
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
            while iteration < options["max_iterations"]:
                self.check_abort()
                self.set_status("running", "Measuring both nozzles", iteration=iteration + 1,
                                stable_iterations=stable, images={})
                try:
                    await self.klippy.run_gcode("_UBOE_VAOC_GUARDED_LOAD T=0\nM400")
                    self.check_abort()
                    image0, t0, status0 = await self.capture(0, options)
                    self.check_abort()
                    await self.check_active(0)
                    await self.klippy.run_gcode("_UBOE_VAOC_GUARDED_LOAD T=1\nM400")
                    self.check_abort()
                    image1, t1, status1 = await self.capture(1, options)
                    self.check_abort()
                except DetectionError as exc:
                    self.set_status("intervention", str(exc), tool=None)
                    if await self.decision.get() == "abort":
                        await self.restore()
                        self.set_status("aborted", "Original XY offsets restored. VAOC was left open.")
                        return
                    self.action_pending = False
                    stable = 0
                    continue
                keys = ("idex_xcontrolpoint", "idex_ycontrolpoint", "idex_zcontrolpoint",
                        "idex_xoffset", "idex_yoffset")
                if any(status0["save_variables"]["variables"][key] !=
                       status1["save_variables"]["variables"][key] for key in keys):
                    raise AlignmentError("VAOC control point or offsets changed during measurement")
                iteration += 1
                dx = t1["center"][0] - t0["center"][0]
                dy = t1["center"][1] - t0["center"][1]
                a, b, c, d = options["pixel_to_xy"]
                x, y = -(a * dx + b * dy), -(c * dx + d * dy)
                residual = math.hypot(x, y)
                stable = stable + 1 if residual < options["tolerance_mm"] else 0
                self.status.update(residual_mm=residual, correction_xy=[x, y],
                                   iteration=iteration, stable_iterations=stable)
                if stable >= options["stable_iterations"]:
                    previews = {}
                    for tool, image, detection in ((0, image0, t0), (1, image1, t1)):
                        result = await self.vision({"operation": "preview", "image": image,
                                                    "detection": detection, "target": t0["center"],
                                                    "crop_half": max(100, 6 * max(t0["radius"], t1["radius"]))})
                        previews[f"T{tool}"] = result["preview"]
                    self.set_status("awaiting_confirmation", "Review the nozzles before accepting.",
                                    images=previews)
                    choice = await self.decision.get()
                    if choice == "abort":
                        await self.restore()
                        self.set_status("aborted", "Original XY offsets restored. VAOC was left open.")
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
                        self.set_status("completed", "Alignment accepted.")
                        return
                    stable = 0
                    self.action_pending = False
                    continue
                if residual < options["tolerance_mm"]:
                    continue
                step = min(residual, options["max_step_mm"])
                if total + step > options["max_total_mm"]:
                    raise AlignmentError("Correction exceeds configured safety limit")
                x *= step / residual
                y *= step / residual
                self.status["correction_xy"] = [x, y]
                if (not options["allow_unverified_motion"] or
                        t0.get("requires_confirmation") or t1.get("requires_confirmation")):
                    previews = {}
                    for tool, image, detection in ((0, image0, t0), (1, image1, t1)):
                        result = await self.vision({"operation": "preview", "image": image,
                                                    "detection": detection, "target": t0["center"],
                                                    "crop_half": max(100, 6 * max(t0["radius"], t1["radius"]))})
                        previews[f"T{tool}"] = result["preview"]
                    self.set_status("awaiting_detection_confirmation",
                                    "Verify both detected holes before the correction.", images=previews)
                    choice = await self.decision.get()
                    if choice == "abort":
                        await self.restore()
                        self.set_status("aborted", "Original XY offsets restored. VAOC was left open.")
                        return
                    if choice == "retry":
                        stable = 0
                        self.action_pending = False
                        continue
                    self.action_pending = False
                    self.set_status("running", "Applying approved correction.", images={})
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
            raise AlignmentError("Alignment did not converge within the iteration limit")
        except AbortRequested:
            try:
                if self.original is not None:
                    await self.restore()
                    message = "Original XY offsets restored. VAOC was left open."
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
                    message += " Original XY offsets restored; VAOC was left open."
                except Exception as restore_exc:
                    logging.exception("Automatic VAOC offset restoration failed")
                    message += f" Offset restoration failed: {restore_exc}. Use recovery before printing."
            self.set_status("recovery" if self.original is not None else "error", message)


class DetectionError(AlignmentError):
    pass


class AbortRequested(Exception):
    pass


def load_component(config: ConfigHelper) -> UboeVaoc:
    return UboeVaoc(config)
