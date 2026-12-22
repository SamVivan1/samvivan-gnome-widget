"""Printer control rules: which command is allowed in which state.

Pure functions so they can be tested without a printer. The client calls
``check_action`` before sending anything over MQTT and raises the returned
``ControlError`` instead of letting the printer reject (or worse, accept) a
command that makes no sense in the current state.
"""

from __future__ import annotations

import re

ACTIVE_STATES = {"PREPARE", "RUNNING", "PAUSE"}
# Anything else (UNKNOWN, SLICING, ...) may be a running print: refuse, do not guess.
READY_STATES = {"IDLE", "FINISH", "FAILED"}
ACTIONS = ("pause", "resume", "stop", "light_on", "light_off")

# Printer files: keep it boring so FTP and the printer screen both cope.
_SAFE_NAME = re.compile(r"[^A-Za-z0-9 ._-]+")
MAX_PRINT_BYTES = 200 * 1024 * 1024


class ControlError(Exception):
    """A command that must not be sent. ``status`` is the HTTP status to return."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def check_action(action: str, state: str, connected: bool) -> None:
    if action not in ACTIONS:
        raise ControlError(400, f"unknown action: {action}")
    if not connected:
        raise ControlError(503, "printer is not connected")
    state = (state or "").upper()
    if action == "pause" and state not in {"RUNNING", "PREPARE"}:
        raise ControlError(409, f"cannot pause while {state or 'UNKNOWN'}")
    if action == "resume" and state != "PAUSE":
        raise ControlError(409, f"cannot resume while {state or 'UNKNOWN'}")
    if action == "stop" and state not in ACTIVE_STATES:
        raise ControlError(409, f"nothing to stop while {state or 'UNKNOWN'}")


def check_start(state: str, connected: bool) -> None:
    if not connected:
        raise ControlError(503, "printer is not connected")
    state = (state or "UNKNOWN").upper()
    if state not in READY_STATES:
        raise ControlError(409, f"printer is not ready ({state})")


def check_power_off(state: str) -> None:
    """Never cut power mid-print. ``state`` is the last one the printer reported,
    so a dropped link during a print still refuses."""
    state = (state or "UNKNOWN").upper()
    if state not in READY_STATES:
        raise ControlError(409, f"printer may be printing ({state}); use the plug itself to force it off")


def sanitize_print_name(name: str) -> str:
    """``"../Bracket kiri (v2).gcode.3mf"`` -> ``"Bracket kiri v2.gcode.3mf"``."""
    base = str(name or "").replace("\\", "/").split("/")[-1]
    base = _SAFE_NAME.sub("", base).strip(" .")
    base = re.sub(r"\s+", " ", base)
    lower = base.lower()
    if not lower.endswith(".3mf"):
        raise ControlError(400, "only sliced .3mf files can be printed")
    if lower.endswith(".gcode.3mf"):
        stem = base[: -len(".gcode.3mf")]
    else:
        stem = base[: -len(".3mf")]
    stem = stem.strip(" .")[:80]
    if not stem:
        raise ControlError(400, "file name is empty")
    return f"{stem}.gcode.3mf"
