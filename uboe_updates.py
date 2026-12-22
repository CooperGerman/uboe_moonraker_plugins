# Uboe Updates Plugin
# Moonraker plugin to check configured repositories for updates and update them.
#
# Reports update status to the Klipper console and offers a Mainsail prompt when
# updates are available.
from __future__ import annotations
import logging
import asyncio
import shlex
import os
from typing import TYPE_CHECKING, Dict, Any, Optional, List

from .uboe_libs.console import log_to_console

if TYPE_CHECKING:
	from ..confighelper import ConfigHelper
	from ..components.klippy_apis import KlippyAPI as APIComp
	from ..components.shell_command import ShellCommandFactory

# G-code that dismisses the action:prompt dialog
PROMPT_END_COMMAND = 'RESPOND TYPE=command MSG="action:prompt_end"'
# Button action for the same effect. Mainsail splits a ``prompt_button`` spec on
# ``|`` and sends the second field to ``printer.gcode.script``, so the action
# can be a RESPOND command (unquoted, since the spec is not shell-parsed).
PROMPT_END_ACTION = "RESPOND type=command msg=action:prompt_end"

class UboeUpdates:
	def __init__(self, config: ConfigHelper):
		self.config = config
		self.server = config.get_server()
		# Accept repos separated by newlines and/or commas, optionally quoted
		raw_repos = config.get("repos", "")
		self.repos : List[str] = [
			os.path.expanduser(r.strip().strip("\"'").strip())
			for r in raw_repos.replace(",", "\n").splitlines()
			if r.strip().strip("\"'").strip()
		]
		self.klippy_apis: APIComp = self.server.lookup_component("klippy_apis")
		self.shell_command: ShellCommandFactory

		self.server.register_remote_method(
			"uboe_has_updates",
			self.cmd_UBOE_HAS_UPDATES
		)
		self.server.register_remote_method(
			"uboe_update_all",
			self.cmd_UBOE_UPDATE_ALL
		)
		self.outdated_repos: List[str] = []
		self.update_lock = asyncio.Lock()

	async def _handle_klippy_ready(self) -> None:
		pass

	async def cmd_UBOE_HAS_UPDATES(self) -> None:
		"""
		Iterate over all repos and check if they have available updates.
		Report the status in the console; if updates are found also display a
		popup window prompting to resume or update them.
		"""
		updates_available = []
		check_failures = []
		self.outdated_repos = updates_available
		for repo in self.repos:
			try:
				if await self.check_for_updates(repo):
					updates_available.append(repo)
			except self.shell_command.error as e:
				logging.error("Unable to check repository %s for updates: %s", repo, e)
				check_failures.append(repo)

		status_lines: List[str] = []
		if updates_available:
			status_lines.append(
				"Updates available for:\n"
				+ "\n".join(f"  {os.path.basename(repo)}" for repo in updates_available)
			)
		if check_failures:
			status_lines.append(
				"Unable to check:\n"
				+ "\n".join(f"  {os.path.basename(repo)}" for repo in check_failures)
			)
		if not status_lines:
			status_lines = [
				f"No updates available for {os.path.basename(repo)}."
				for repo in self.repos
			]

		if updates_available:
			severity = "warning"
		elif check_failures:
			severity = "error"
		else:
			severity = "success"
		await self._log_to_console(
			msg="\n".join(status_lines),
			severity=severity,
			reason="Update Check",
		)

		# Clear the previous dialog before deciding whether to show a new one
		await self.close_popup()

		if check_failures and not updates_available:
			await self._build_custom_popup(
				title="Update Check Failed",
				message="Unable to check these repos:\n" + "\n".join(check_failures),
				custom_msg="Check the Moonraker log for details.",
				buttons=[],
			)
		elif updates_available:
			message = "The following repos have updates available:\n" + "\n".join(updates_available)
			if check_failures:
				message += "\n\nUnable to check these repos:\n" + "\n".join(check_failures)
			await self._build_custom_popup(
				title="Updates Available",
				message=message,
				custom_msg="Please update them before resuming the print.",
				buttons=[
					{"label": "UPDATE ALL", "action": "UBOE_UPDATE_ALL", "severity": "warning"},
					{"label": "RESUME", "action": "RESUME", "severity": "primary"},
				],
			)

	async def cmd_UBOE_UPDATE_ALL(self) -> None:
		"""
		Update every repo found outdated by the last check, then restart
		klipper and moonraker like the builtin update_manager does.
		"""
		await self.close_popup()
		if self.update_lock.locked():
			return
		async with self.update_lock:
			repos = list(self.outdated_repos)
			if not repos:
				for repo in self.repos:
					try:
						if await self.check_for_updates(repo):
							repos.append(repo)
					except self.shell_command.error as e:
						logging.error("Unable to check repository %s for updates: %s", repo, e)
			updated = []
			failed = []
			for repo in repos:
				try:
					await self.update_repo(repo)
					updated.append(repo)
				except self.shell_command.error as e:
					logging.error("Unable to update repository %s: %s", repo, e)
					failed.append(f"{os.path.basename(repo)}: {self._error_reason(e)}")
			self.outdated_repos = [r for r in self.outdated_repos if r not in updated]
			if failed:
				last_status = (
					"Updated:\n" + "\n".join(f"  {os.path.basename(r)}" for r in updated) + "\n"
					if updated else ""
				)
				await self._log_to_console(
					msg=f"{last_status}Unable to update:\n" + "\n".join(f"  {line}" for line in failed),
					severity="error",
					reason="Updates",
				)
				await self._build_custom_popup(
					title="Update Failed",
					message="Unable to update these repos:\n" + "\n".join(failed),
					custom_msg="Check the Moonraker log for details.",
					buttons=[],
				)
				return
			if updated:
				await self._log_to_console(
					msg="Updated:\n" + "\n".join(f"  {os.path.basename(r)}" for r in updated)
						+ "\nRestarting Klipper and Moonraker.",
					severity="success",
					reason="Updates",
				)
				await self._restart_services()
			else:
				await self._log_to_console(
					msg="No updates available.",
					severity="info",
					reason="Updates",
				)

	@staticmethod
	def _error_reason(e: Exception) -> str:
		"""Single-line, popup-safe reason: error message plus last stderr line."""
		reason = str(e)
		stderr = getattr(e, "stderr", b"") or b""
		if isinstance(stderr, bytes):
			stderr = stderr.decode(errors="replace")
		lines = [l.strip() for l in stderr.strip().splitlines() if l.strip()]
		if lines and lines[-1] not in reason:
			reason += f" - {lines[-1]}"
		return reason.replace('"', "'").replace("\n", " ")[:300]

	async def update_repo(self, repo: str) -> None:
		update_script = os.path.join(repo, "update.sh")
		if os.path.isfile(update_script):
			await self.shell_command.exec_cmd(
				f"bash {shlex.quote(update_script)}",
				timeout=600., attempts=1, log_stderr=True, cwd=repo
			)
			return
		git_command = f"git -C {shlex.quote(repo)}"
		dirty = await self.shell_command.exec_cmd(
			f"{git_command} status --porcelain --untracked-files=no",
			timeout=20., attempts=1, log_stderr=True
		)
		if dirty.strip():
			raise self.shell_command.error(
				f"Repo {repo} has local modifications, update aborted", None
			)
		await self.shell_command.exec_cmd(
			f"{git_command} pull --ff-only --progress",
			timeout=300., attempts=1, log_stderr=True
		)

	async def _restart_services(self) -> None:
		machine = self.server.lookup_component("machine")
		kconn = self.server.lookup_component("klippy_connection")
		await machine.do_service_action("restart", kconn.unit_name)
		# Launched async so this request can return before the server restarts
		machine.restart_moonraker_service()

	async def check_for_updates(self, repo: str) -> bool:
		git_command = f"git -C {shlex.quote(repo)}"
		await self.shell_command.exec_cmd(
			f"{git_command} fetch --prune",
			timeout=300.,
			attempts=1,
			log_stderr=True
		)
		commits = await self.shell_command.exec_cmd(
			f"{git_command} rev-parse HEAD @{{upstream}}",
			timeout=20.,
			attempts=1,
			log_stderr=True
		)
		current_commit, upstream_commit = commits.splitlines()
		return current_commit != upstream_commit


	async def component_init(self) -> None:
		"""Initialize component"""
		try:
			self.shell_command = self.server.lookup_component("shell_command")
		except Exception as e:
			raise self.config.error(f"[{self.config.get_name()}]: {e}")

	async def _log_to_console(self, msg: str = "Empty message", severity: str = "info", reason: str = "Updates", popup: bool = False) -> None:
		await log_to_console(self.klippy_apis, msg, severity, reason, popup=popup)

	async def close_popup(self) -> None:
		"""Close the action:prompt dialog, if one is open."""
		await self.klippy_apis.run_gcode(PROMPT_END_COMMAND)

	async def _build_custom_popup(self, title: str, message: str, custom_msg: str = "", buttons: Optional[List[Dict[str, Any]]] = None) -> None:
		'''
		Create a custom popup window with the given title, message, and optional buttons. see example below
		{% set message = params.MSG|string %}
		{% set reason = params.REASON|string %}
		RESPOND TYPE=command MSG="action:prompt_begin Uboe Error Notice"
		{% for line in message.split('\\n') %}
			RESPOND TYPE=command MSG='{"action:prompt_text %s" % line}'
		{% endfor %}
		{% if not custom_msg == "" %}
			{% for line in custom_msg %}
				RESPOND TYPE=command MSG='{"action:prompt_text %s" % line}'
			{% endfor %}
		{% else %}
			RESPOND TYPE=command MSG="action:prompt_text After fixing, call RESUME to continue printing"
		{% endif %}
		RESPOND TYPE=command MSG="action:prompt_button_group_start"
		RESPOND TYPE=command MSG="action:prompt_button ABORT|CANCEL_PRINT|error"
		RESPOND TYPE=command MSG="action:prompt_button RESUME|RESUME|warning"
		RESPOND TYPE=command MSG="action:prompt_button_group_end"
		RESPOND TYPE=command MSG="action:prompt_show"
		{% set custom_msg = "" %}
  		'''
		# Create the G-code commands used to display the custom popup.
		commands = []
		commands.append(f'RESPOND TYPE=command MSG="action:prompt_begin {title}"')
		for line in message.split('\n'):
			commands.append(f'RESPOND TYPE=command MSG="action:prompt_text {line}"')
		if not custom_msg == "":
			for line in custom_msg.split('\n'):
				commands.append(f'RESPOND TYPE=command MSG="action:prompt_text {line}"')
		else:
			commands.append('RESPOND TYPE=command MSG="action:prompt_text After fixing, call RESUME to continue printing"')
		# Every popup gets a CLOSE button so the dialog can always be dismissed
		buttons = list(buttons or [])
		if not any(button.get("action") == PROMPT_END_ACTION for button in buttons):
			buttons.append({"label": "CLOSE", "action": PROMPT_END_ACTION, "severity": "secondary"})
		commands.append('RESPOND TYPE=command MSG="action:prompt_button_group_start"')
		for button in buttons:
			commands.append(f'RESPOND TYPE=command MSG="action:prompt_button {button["label"]}|{button["action"]}|{button["severity"]}"')
		commands.append('RESPOND TYPE=command MSG="action:prompt_button_group_end"')

		commands.append('RESPOND TYPE=command MSG="action:prompt_show"')
		for cmd in commands:
			await self.klippy_apis.run_gcode(cmd)

def load_component(config: ConfigHelper) -> UboeUpdates:
	return UboeUpdates(config)