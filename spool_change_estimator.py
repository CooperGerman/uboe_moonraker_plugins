# Spool Change Estimator Plugin
# Moonraker plugin to perform spool change estimations during print
#
# This plugin updates the spool change estimation data in the database and provides an API to retrieve it.
from __future__ import annotations
import json
import logging
import asyncio
from logging import config, error
import os
from typing import TYPE_CHECKING, Dict, Any, Optional, List, Callable
from packaging.version import Version
from datetime import datetime, time, timedelta
from .additional_pre_print_checks import AdditionalPrePrintChecks
from ..common import JobEvent
from ..components.uboe_metadata import ExtrusionPoints

if TYPE_CHECKING:
	from ..components.spoolman import SpoolManager
	from ..components.mmu_server import MmuServer
	from ..confighelper import ConfigHelper, ConfigError
	from ..components.klippy_apis import KlippyAPI as APIComp
	from ..components.klippy_connection import KlippyConnection
	from ..components.file_manager.file_manager import FileManager
	from ..components.file_manager.metadata import MetadataStorage
	from ..components.database import MoonrakerDatabase

class SpoolChangeEstimator:
	def __init__(self, config: ConfigHelper):
		self.config = config
		self.server = config.get_server()

		self.trigger_distance : float = config.getfloat("trigger_distance", default=5, minval=0.05)*1000.0

		self.printing = False
		self._job_active = False
		self._current_extr = None
		self._current_extr_id = 0

		self._highest_epos = {}
		self.cumulated_length: Dict[int, float] = {}

		self._prep_checks_ok = False
		self.klippy_apis: APIComp = self.server.lookup_component("klippy_apis")
		self.idle_timeout_state = None

		self.server.register_remote_method(
			"uboe_spool_change_estimate",
			self.cmd_UBOE_SPOOL_CHANGE_ESTIMATE
		)

		self.server.register_event_handler(
			"server:klippy_ready", self._handle_klippy_ready
		)
		self.server.register_event_handler(
			"job_state:state_changed", self._on_job_state_changed)
		self.server.register_event_handler(
			"additional_pre_print_checks:prepared", self._on_checks_prepared)

	async def _handle_klippy_ready(self) -> None:
		result: Dict[str, Dict[str, Any]]
		result = await self.klippy_apis.subscribe_objects(
			{"toolhead": ["position", "extruder"]}, self._handle_status_update, {}
		)
		toolhead = result.get("toolhead", {})
		self._current_extr = toolhead.get("extruder")
		extr_id = self._get_extruder_id(self._current_extr)
		if extr_id is not None:
			self._current_extr_id = extr_id
		initial_e_pos = toolhead.get("position", [None]*4)[3]
		logging.debug(f"Initial epos: {initial_e_pos}")
		if initial_e_pos is not None:
			self._highest_epos[self._current_extr] = initial_e_pos
		else:
			logging.error("Spool change estimator integration unable to subscribe to epos")
			raise self.server.error("Unable to subscribe to e position")

		# if a print is already ongoing we need to initialize everything for scheduled estimations to trigger
		result = await self.klippy_apis.query_objects({"print_stats": ["state"]}, {})
		state = result.get("print_stats", {}).get("state")
		if state is not None:
			logging.debug(f"Initializing klipper ready with current state being {state}")
			await self._on_job_state_changed(state)
		else :
			logging.error("Unable to determine current print state during klippy ready initialization")
			raise self.server.error("Unable to determine current print state during klippy ready initialization")

	def _on_checks_prepared(self, referenced_tools: List[int]) -> None:
		if not self._job_active:
			return
		self.cumulated_length = {
			tool_id: self.cumulated_length.get(tool_id, 0.0)
			for tool_id in referenced_tools
		}
		self._prep_checks_ok = True
		logging.info("Spool change estimator initialized after pre-print checks")

	async def _on_job_state_changed(self, job_event: JobEvent, *args) -> None:
		callback: Optional[Callable] = getattr(self, f"_on_print_{job_event}", None)
		if callback is not None:
			logging.debug(f"Handling job event: {job_event}")
			await callback(*args)
		else:
			logging.info(f"No defined callback for Job Event: {job_event}")

	async def _on_print_cancelled(self, *args) -> None:
		await self._on_print_end(*args)

	async def _on_print_error(self, *args) -> None:
		await self._on_print_end(*args)

	async def _on_print_standby(self, *args) -> None:
		await self._on_print_end(*args)

	async def _on_print_paused(self, *args) -> None:
		self.printing = False

	async def _on_print_resumed(self, *args) -> None:
		await self._on_print_started(*args)

	async def _on_print_complete(self, *args) -> None:
		await self._on_print_end(*args)

	async def _on_print_printing(self, *args) -> None:
		await self._on_print_started(*args)

	async def _on_print_started(self, *args) -> None:
		'''
		Callback for when a print starts. In this case register the extruder length
		consumption reactor. It should fire a cmd_UBOE_SPOOL_CHANGE_ESTIMATE every
		X meters of filament consumed.
		'''
		self.printing = True
		self._job_active = True

	async def _on_print_end(self, *args) -> None:
		self.printing = False
		self._job_active = False
		self.additional_pre_print_checks.uboe_metadata.release_extrusion_sample_points(
			self.additional_pre_print_checks.filename
		)
		self.additional_pre_print_checks.extracted_metadata = None
		'''
		Callback for when a print ends. In this case reset the extruder length
		consumption reactor.
		'''
		self.cumulated_length = {}
		self._highest_epos = {}
		self._prep_checks_ok = False

	@staticmethod
	def _get_extruder_id(extr: Optional[str]) -> Optional[int]:
		if extr == "extruder":
			return 0
		if extr is not None and extr.startswith("extruder"):
			extr_id = extr[len("extruder"):]
			if extr_id.isdigit():
				return int(extr_id)
		logging.error(f"Unable to determine extruder ID from {extr}")
		return None

	async def _handle_status_update(self, status: Dict[str, Any], _: float) -> None:
		if not self.printing:
			return
		toolhead: Optional[Dict[str, Any]] = status.get("toolhead")
		if toolhead is None:
			return
		extr = toolhead.get("extruder", self._current_extr)
		extr_id = self._get_extruder_id(extr)
		if extr_id is None:
			return
		self._current_extr = extr
		self._current_extr_id = extr_id
		# add current extruder to the watchlist if not already present
		if not extr in self._highest_epos:
			self._highest_epos[extr] = 0
		# get the current extruder position, defaulting to the highest recorded position for this extruder
		epos: float = toolhead.get("position", [0, 0, 0, self._highest_epos.get(extr)])[3]
		logging.debug(f"Status update received while printing. Current extruder: {extr}, position: {epos}")
		if epos > self._highest_epos.get(extr, 0):
			extrusion_delta = epos - self._highest_epos.get(extr, 0)
			self._highest_epos[extr] = epos
			if not self._prep_checks_ok:
				return
			if extr_id not in self.cumulated_length:
				logging.debug(f"Skipping spool estimate for unreferenced extruder {extr_id}")
				return
			self.cumulated_length[extr_id] += extrusion_delta
			if self.cumulated_length[self._current_extr_id] >= self.trigger_distance:
				logging.info(f"Triggering spool change estimate for extruder {extr}")
				await self.cmd_UBOE_SPOOL_CHANGE_ESTIMATE()
				self.cumulated_length[self._current_extr_id] = 0

	async def cmd_UBOE_SPOOL_CHANGE_ESTIMATE(self) -> None:
		"""Estimate the spool change for a given extruder ID and volume."""
		if not self.printing:
			await self._log_to_console(f"No print is currently active. Cannot estimate spool change.", "warning")
			return
		if not self._prep_checks_ok:
			await self._log_to_console("Pre-print checks have not prepared the spool change estimator.", "warning")
			return
		# cast args to correct types directly
		extr_id = self._current_extr_id
		# calc volume from length knowing the filament is 1.75mm in diameter
		volume = self._highest_epos.get(self._current_extr) * (3.141592653589793 * (1.75 / 2) ** 2)

		if not self.additional_pre_print_checks.enabled:
			await self._log_to_console("Additional Pre-Print Checks component is not enabled. Spool Change Estimator will not function properly.", "warning", "Spool Change Estimator Initialization")
		# get current remaining from active spool (spoolman)
		spool_id = await self.additional_pre_print_checks._init_spool()
		if spool_id is None:
			await self._log_to_console("No active spool found. Cannot estimate spool change.", "warning")
			return

		current_spool = await self.additional_pre_print_checks._fetch_spool_info(spool_id)
		if current_spool is None:
			await self._log_to_console(f"Cannot fetch spool info for spool ID {spool_id}. Cannot estimate spool change.", "error")
			return

		current_remaining_g = current_spool.get("remaining_weight")
		density = current_spool.get("filament").get("density")
		spool_size_g = current_spool.get("filament").get("weight")
		if any(x is None for x in [current_remaining_g, density, spool_size_g]):
			await self._log_to_console(f"Spool info is incomplete for spool ID {spool_id}. Cannot estimate spool change.", "error")
			return
		if current_remaining_g == 0:
			await self._log_to_console(f"Spool {spool_id} is considered empty. Cannot estimate spool change.", "error")
			return

		# start sample point for estimation (get from volume and extr_id associated to sample point)
		if not self.additional_pre_print_checks.extracted_metadata:
			await self._log_to_console("No extracted metadata found. Cannot estimate spool change.", "error")
			return
		if not self.additional_pre_print_checks.extracted_metadata.extrusion_sample_points:
			await self._log_to_console("No extrusion sample points found in extracted metadata. Cannot estimate spool change.", "error")
			return

		self.additional_pre_print_checks.extracted_metadata.extrusion_sample_points.has_point(extr_id, volume)

		runouts = self.additional_pre_print_checks.estimate_runouts(current_remaining_g=current_remaining_g, density=density, spool_size_g=spool_size_g, start_volume=volume, extr_id=extr_id)
		if not runouts:
			# await self._log_to_console(f"No spool change runouts estimated for extruder ID {extr_id} and volume {volume}.", "debug")
			return

		nxt_runout = runouts[0]
		eta = (datetime.now() + timedelta(minutes=nxt_runout.estimated_minutes_from_now))
		await self._log_to_console(f"Estimated spool change for extruder {extr_id} is:", "info")
		await self._log_to_console(f"   in {nxt_runout.estimated_minutes_from_now:.2f} min ({str(timedelta(minutes=nxt_runout.estimated_minutes_from_now))[:-3]})", "info", reason='')
		await self._log_to_console(f"   ETA : {eta.strftime('%Y-%m-%d %H:%M:%S')}", "info", reason='')
		await self._log_to_console(f"   layer : {nxt_runout.estimated_layer}", "info", reason='')

	async def component_init(self) -> None:
		"""Initialize component"""
		try:
			self.additional_pre_print_checks : AdditionalPrePrintChecks = self.server.lookup_component("additional_pre_print_checks")
		except Exception as e:
			raise self.config.error(f"[{self.config.get_name()}]: {e}")

	async def _log_to_console(self, msg: str = "Empty message", severity: str = "info", reason: str = "Spool Change Estimate", popup: bool = False) -> None:
		await self.additional_pre_print_checks._log_to_console(msg, severity, reason, popup=popup)

def load_component(config: ConfigHelper) -> SpoolChangeEstimator:
	return SpoolChangeEstimator(config)