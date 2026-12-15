"""Console and dialog helpers shared across Uboe Moonraker plugins.

Heavily inspired by RatOS' console_echo (ratos.py) and Happy Hare's pause
dialog. Messages are rendered as colored HTML paragraphs in the Klipper
console via M118; ``popup=True`` routes the message through the
``_UBOE_DIALOG`` Klipper macro instead (action:prompt dialog).
"""

from __future__ import annotations

import logging
from typing import Optional


SEVERITY_STYLES: dict[str, tuple[str, float]] = {
    "info": ("#38bdf8", 1.0),
    "success": ("#a3e635", 1.0),
    "warning": ("#fbbf24", 1.0),
    "alert": ("#f87171", 1.0),
    "error": ("#f87171", 1.0),
    "debug": ("#38bdf8", 0.7),
}


async def log_to_console(
    klippy_apis,
    msg: str,
    severity: str = "info",
    reason: str = "",
    popup: bool = False,
) -> None:
    """Send a message to the Klipper console with appropriate severity.

    Args:
        klippy_apis: Moonraker's ``klippy_apis`` component (used to run gcode).
        msg: Message to log. Newlines become ``<br>`` in console output.
        severity: 'info', 'success', 'warning', 'alert', 'error' or 'debug'.
        reason: Optional title/label prefix shown above the message.
        popup: When True, show a ``_UBOE_DIALOG`` action:prompt instead of a
            plain console line (requires the ``_UBOE_DIALOG`` Klipper macro).
    """
    color, opacity = SEVERITY_STYLES.get(severity, ("white", 1.0))

    console_msg = msg
    if not popup:
        console_msg = "<br>".join(str(msg).split("\n"))

    if severity in ("error", "alert"):
        logging.error(f"{reason}: {msg}" if reason else str(msg))
    elif severity == "warning":
        logging.warning(f"{reason}: {msg}" if reason else str(msg))
    elif severity == "debug":
        logging.debug(f"{reason}: {msg}" if reason else str(msg))
    else:
        logging.info(f"{reason}: {msg}" if reason else str(msg))

    if reason:
        _title = ('<p style="font-weight: bold; margin:0; opacity:'
                  + str(opacity) + '; color:' + color + '">' + reason + '</p>')
    else:
        _title = ''
    if console_msg:
        _msg = ('<p style="margin:0; opacity:' + str(opacity)
                + '; color:' + color + '">' + str(console_msg) + '</p>')
    else:
        _msg = ''

    try:
        escaped = str(msg).replace("\n", "\\n")
        if popup:
            await klippy_apis.run_gcode(
                '_UBOE_DIALOG MSG="%s" REASON="%s"' % (escaped, reason))
        else:
            await klippy_apis.run_gcode(f"M118 <div>{_title}{_msg}</div>")
    except Exception as e:
        logging.error(f"Failed to send message to console: {e}")
