"""Persistent Bambu Lab printer client.

Keeps a single MQTT connection to the printer alive and exposes a
thread-safe normalized status snapshot for the HTTP API.

Uses ``bambulabs_api`` (https://github.com/BambuTools/bambulabs_api).
For A1 / A1 mini the printer must be in LAN mode (or Developer Mode)
so the local MQTT broker accepts the ``bblp`` / access-code login.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, BinaryIO

try:
    import bambulabs_api as bl
except ImportError:  # pragma: no cover - installed in the Docker image
    bl = None

from control import ControlError, check_action, check_start

_LOGGER = logging.getLogger("bambu_bridge")

_GCODE_SUFFIX = ".gcode.3mf"


@dataclass(frozen=True)
class PrintOptions:
    """Calibration flags for ``project_file``. Only bed leveling runs by default:
    bambulabs_api hard-codes vibration_cali and defaults flow_cali to True."""

    bed_leveling: bool = True
    flow_cali: bool = False
    vibration_cali: bool = False
    timelapse: bool = False


def _project_file_payload(name: str, plate: int, use_ams: bool, ams_slot: int | None,
                          options: PrintOptions) -> dict[str, Any]:
    """MQTT ``print.project_file`` body, same shape as bambulabs_api plus our flags."""
    # External spool on the A1 mini: use_ams False and mapping [-1] (tested 2026-12-04).
    mapping = [ams_slot] if use_ams and ams_slot is not None else [-1]
    return {
        "print": {
            "command": "project_file",
            "param": f"Metadata/plate_{plate}.gcode",
            "file": name,
            "url": f"ftp:///{name}",
            "subtask_name": name.removesuffix(_GCODE_SUFFIX),
            "bed_leveling": options.bed_leveling,
            "bed_type": "textured_plate",
            "flow_cali": options.flow_cali,
            "vibration_cali": options.vibration_cali,
            "timelapse": options.timelapse,
            "layer_inspect": False,
            "sequence_id": "10000000",
            "use_ams": bool(use_ams),
            "ams_mapping": mapping,
            "skip_objects": None,
        }
    }

# gcode_state values reported by the printer.
_STATE_LABELS = {
    "IDLE": "IDLE",
    "RUNNING": "RUNNING",
    "PAUSE": "PAUSE",
    "FINISH": "FINISH",
    "FAILED": "FAILED",
    "PREPARE": "PREPARE",
    "SLICING": "SLICING",
    "UNKNOWN": "UNKNOWN",
}

_ACTIVE_STATES = {"PREPARE", "RUNNING", "PAUSE"}

_SPEED_LABELS = {0: "Silent", 1: "Standard", 2: "Sport", 3: "Ludicrous"}


def _as_number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number


def _as_int(value: Any) -> int | None:
    number = _as_number(value)
    return None if number is None else int(number)


class BambuClient:
    """Owns the MQTT connection and a cached status snapshot."""

    def __init__(self, printer_ip: str, access_code: str, serial: str,
                 poll_seconds: float = 1.0, mock: bool = False,
                 camera=None, recorder=None) -> None:
        self._ip = printer_ip
        self._access_code = access_code
        self._serial = serial
        self._poll_seconds = max(0.5, float(poll_seconds))
        self._mock = mock
        self._camera = camera
        self._recorder = recorder
        self._last_cleanup = 0.0

        self._printer: bl.Printer | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

        self._snapshot: dict[str, Any] = _empty_snapshot()
        self._connected = False
        self._last_error = ""
        self._mock_started = 0.0
        # Mock mode remembers commands so the API behaves like a real printer.
        self._mock_state: str | None = None
        self._mock_file: str | None = None
        self._mock_light = "on"
        # Mock mode keeps the last project_file payload so tests can check it.
        self._mock_print_payload: dict[str, Any] | None = None
        # One command at a time: an upload must not interleave with a pause.
        self._cmd_lock = threading.Lock()

        if self._mock:
            self._mock_started = time.time()

    # ------------------------------------------------------------------ API

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, name="bambu-poll", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        self._disconnect()

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def last_print_payload(self) -> dict[str, Any] | None:
        """Mock mode only: the ``project_file`` payload the last start would have sent."""
        return copy.deepcopy(self._mock_print_payload)

    def status(self) -> dict[str, Any]:
        with self._lock:
            snapshot = copy.deepcopy(self._snapshot)
        snapshot["connected"] = self._connected
        snapshot["error"] = self._last_error
        snapshot["updated"] = int(time.time())
        return snapshot

    def _state(self) -> str:
        with self._lock:
            return str((self._snapshot.get("job") or {}).get("state") or "").upper()

    def control(self, action: str) -> None:
        """pause / resume / stop / light_on / light_off. Raises ``ControlError``."""
        with self._cmd_lock:
            check_action(action, self._state(), self._connected)
            if self._mock:
                if action == "pause":
                    self._mock_state = "PAUSE"
                elif action == "resume":
                    self._mock_state = None
                elif action == "stop":
                    self._mock_state = "IDLE"
                else:
                    self._mock_light = "on" if action == "light_on" else "off"
                self._update_mock()
                return
            printer = self._printer
            if printer is None:
                raise ControlError(503, "printer is not connected")
            calls = {
                "pause": printer.pause_print,
                "resume": printer.resume_print,
                "stop": printer.stop_print,
                "light_on": printer.turn_light_on,
                "light_off": printer.turn_light_off,
            }
            try:
                ok = calls[action]()
            except Exception as error:
                raise ControlError(502, f"printer rejected {action}: {error}") from error
            if ok is False:
                raise ControlError(502, f"printer rejected {action}")
            _LOGGER.info("control: %s", action)

    def start_print_file(self, file: BinaryIO, name: str, plate: int = 1,
                         use_ams: bool = False, ams_slot: int | None = None,
                         options: PrintOptions = PrintOptions()) -> None:
        """Upload a sliced ``.gcode.3mf`` over FTPS and start it. ``name`` is already sanitized."""
        if plate < 1:
            raise ControlError(400, "plate must be 1 or more")
        payload = _project_file_payload(name, plate, use_ams, ams_slot, options)
        with self._cmd_lock:
            check_start(self._state(), self._connected)
            if self._mock:
                self._mock_print_payload = payload
                self._mock_state = None
                self._mock_file = name
                self._mock_started = time.time()
                self._update_mock()
                return
            printer = self._printer
            if printer is None:
                raise ControlError(503, "printer is not connected")
            try:
                reply = printer.upload_file(file, name)
            except Exception as error:
                raise ControlError(502, f"upload failed: {error}") from error
            # bambulabs_api logs FTP errors and returns None instead of raising.
            if not str(reply or "").startswith("2"):
                raise ControlError(502, "upload failed: the printer did not confirm the file")
            try:
                # Same publish path bambulabs_api uses for its own commands.
                ok = printer.mqtt_client._PrinterMQTTClient__publish_command(payload)
            except Exception as error:
                raise ControlError(502, f"start failed: {error}") from error
            if ok is False:
                raise ControlError(502, "printer rejected the print (is Developer Mode on?)")
            _LOGGER.info("started print %s plate %s (ams=%s)", name, plate, use_ams)

    # -------------------------------------------------------------- internals

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self._mock:
                    self._update_mock()
                else:
                    self._update_live()
            except Exception as error:  # noqa: BLE001 - never let the loop die
                self._connected = False
                self._last_error = f"{type(error).__name__}: {error}"
                _LOGGER.warning("status poll failed: %s", self._last_error)
            self._after_poll()
            self._stop.wait(self._poll_seconds)

    def _after_poll(self) -> None:
        """Feed the camera and timelapse recorder; never breaks the status loop."""
        try:
            with self._lock:
                job = dict(self._snapshot.get("job") or {})
            state = str(job.get("state") or "").upper()
            # Recorder first: the camera is still open on FINISH for the closing frame.
            # A dropped MQTT link is not the end of a print: keep the job open.
            if self._recorder is not None and self._connected:
                self._recorder.on_status(state, str(job.get("file") or ""), job.get("layer"), None)
                if time.time() - self._last_cleanup > 3600:
                    self._last_cleanup = time.time()
                    self._recorder.cleanup()
            if self._camera is not None:
                self._camera.set_printing(self._connected and state in _ACTIVE_STATES)
                self._camera.tick()
        except Exception as error:  # noqa: BLE001
            _LOGGER.warning("camera/timelapse update failed: %s", error)

    def _ensure_printer(self) -> bool:
        if self._printer is None:
            if bl is None:
                self._last_error = "bambulabs_api is not installed (pip install -r requirements.txt)"
                return False
            try:
                self._printer = bl.Printer(self._ip, self._access_code, self._serial)
                self._printer.mqtt_start()
                _LOGGER.info("opened MQTT connection to %s", self._ip)
            except Exception as error:  # noqa: BLE001
                self._printer = None
                self._last_error = f"connect failed: {error}"
                return False

        try:
            if self._printer.mqtt_client_connected():
                return True
            _LOGGER.info("MQTT disconnected, reconnecting to %s", self._ip)
            try:
                self._printer.mqtt_stop()
            except Exception as error:  # noqa: BLE001
                _LOGGER.debug("could not stop the previous MQTT connection: %s", error)
            self._printer.mqtt_start()
            return bool(self._printer.mqtt_client_connected())
        except Exception as error:  # noqa: BLE001
            self._last_error = f"connection check failed: {error}"
            return False

    def _update_live(self) -> None:
        if not self._ensure_printer():
            self._connected = False
            return

        dump = self._safe_dump()
        snapshot = self._normalize(dump)
        self._connected = True
        self._last_error = ""
        with self._lock:
            self._snapshot = snapshot

    def _safe_dump(self) -> dict[str, Any]:
        if self._printer is None:
            return {}
        try:
            raw = self._printer.mqtt_dump() or {}
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("mqtt_dump failed: %s", error)
            return {}
        if isinstance(raw, dict) and isinstance(raw.get("print"), dict):
            return raw["print"]
        return raw if isinstance(raw, dict) else {}

    def _normalize(self, dump: dict[str, Any]) -> dict[str, Any]:
        printer = self._printer
        data = dump or {}

        state_raw = str(data.get("gcode_state", "") or "").upper()
        state = _STATE_LABELS.get(state_raw, state_raw or "UNKNOWN")

        percentage = _as_int(data.get("mc_percent"))
        if percentage is None and printer is not None:
            percentage = _as_int(self._safe_call(printer.get_percentage))
        if percentage is not None:
            percentage = max(0, min(100, percentage))

        remaining = _as_int(data.get("mc_remaining_time"))
        if remaining is None and printer is not None:
            remaining = _as_int(self._safe_call(printer.get_time))

        layer = _as_int(data.get("layer_num"))
        total_layers = _as_int(data.get("total_layer_num"))

        nozzle = _as_number(data.get("nozzle_temper"))
        nozzle_target = _as_number(data.get("nozzle_target_temper"))
        bed = _as_number(data.get("bed_temper"))
        bed_target = _as_number(data.get("bed_target_temper"))
        chamber = _as_number(data.get("chamber_temper"))

        speed_level = _as_int(data.get("spd_lvl"))
        speed = _SPEED_LABELS.get(speed_level) if speed_level is not None else None

        filename = data.get("subtask_name") or data.get("gcode_file") or ""
        if not filename and printer is not None:
            filename = self._safe_call(printer.subtask_name) or ""

        error_code = _as_int(data.get("print_error")) or 0

        light = None
        for report in data.get("lights_report") or []:
            if isinstance(report, dict) and report.get("node") == "chamber_light":
                light = "on" if report.get("mode") == "on" else "off"

        ams_payload = data.get("ams")
        active_tray = None
        if isinstance(ams_payload, dict):
            active_tray = _as_int(ams_payload.get("tray_now"))
        if active_tray is None:
            active_tray = _as_int(data.get("tray_now"))

        return {
            "printer": {
                "name": data.get("printer_name") or "A1",
                "model": data.get("printer_type") or data.get("machine") or "A1",
                "online": True,
                "wifi": data.get("wifi_signal"),
            },
            "job": {
                "state": state,
                "file": str(filename),
                "progress": percentage,
                "remaining_min": remaining,
                "layer": layer,
                "total_layers": total_layers,
                "speed_level": speed_level,
                "speed": speed,
                "error_code": error_code,
            },
            "temperatures": {
                "nozzle": nozzle,
                "nozzle_target": nozzle_target,
                "bed": bed,
                "bed_target": bed_target,
                "chamber": chamber,
            },
            "filament": {
                "ams": self._ams(data),
                "active": active_tray,
            },
            "light": light,
            "raw": {},
        }

    def _ams(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        trays: list[dict[str, Any]] = []
        ams = data.get("ams")

        if isinstance(ams, dict):
            active_slot = _as_int(ams.get("tray_now"))

            for unit in ams.get("ams", []) or []:
                unit_id = unit.get("id")
                for tray in unit.get("tray", []) or []:
                    trays.append({
                        "unit": unit_id,
                        "slot": tray.get("id"),
                        "type": tray.get("tray_type") or "",
                        "color": _normalize_color(tray.get("tray_color")),
                        "active": active_slot is not None and _as_int(tray.get("id")) == active_slot,
                    })
            if not trays and ams.get("tray_now") not in (None, 255):
                trays.append({
                    "unit": 0,
                    "slot": ams.get("tray_now"),
                    "type": data.get("vt_tray", {}).get("tray_type", ""),
                    "color": _normalize_color(data.get("vt_tray", {}).get("tray_color")),
                    "active": True,
                })

        return trays

    def _safe_call(self, fn):
        try:
            return fn()
        except Exception:  # noqa: BLE001
            return None

    def _update_mock(self) -> None:
        elapsed = time.time() - self._mock_started
        progress = int((elapsed % 600) / 600 * 100)
        remaining = max(0, int((600 - (elapsed % 600)) / 60))

        self._connected = True
        self._last_error = ""
        with self._lock:
            self._snapshot = {
                "printer": {
                    "name": "A1 mini",
                    "model": "A1 mini",
                    "online": True,
                    "wifi": "-56dBm",
                },
                "job": {
                    "state": self._mock_state or "RUNNING",
                    "file": self._mock_file or "benchy_0.2mm_PLA_A1_18m.gcode.3mf",
                    "progress": progress,
                    "remaining_min": remaining,
                    "layer": progress * 2,
                    "total_layers": 200,
                    "speed_level": 2,
                    "speed": "Sport",
                    "error_code": 0,
                },
                "temperatures": {
                    "nozzle": 218.5,
                    "nozzle_target": 220.0,
                    "bed": 59.4,
                    "bed_target": 60.0,
                    "chamber": None,
                },
                "filament": {
                    "ams": [
                        {"unit": 0, "slot": 0, "type": "PLA", "color": "#e03030", "active": True},
                        {"unit": 0, "slot": 1, "type": "PETG", "color": "#3070e0", "active": False},
                    ],
                    "active": 0,
                },
                "light": self._mock_light,
                "raw": {},
            }

    def _disconnect(self) -> None:
        if self._printer is None:
            return
        try:
            self._printer.mqtt_stop()
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("could not stop the MQTT connection cleanly: %s", error)
        try:
            self._printer.disconnect()
        except Exception as error:  # noqa: BLE001
            _LOGGER.debug("could not disconnect the printer cleanly: %s", error)
        self._printer = None
        self._connected = False


def _empty_snapshot() -> dict[str, Any]:
    return {
        "printer": {"name": "Bambu Lab", "model": "", "online": False, "wifi": None},
        "job": {
            "state": "UNKNOWN",
            "file": "",
            "progress": None,
            "remaining_min": None,
            "layer": None,
            "total_layers": None,
            "speed_level": None,
            "speed": None,
            "error_code": 0,
        },
        "temperatures": {
            "nozzle": None,
            "nozzle_target": None,
            "bed": None,
            "bed_target": None,
            "chamber": None,
        },
        "filament": {"ams": [], "active": None},
        "light": None,
        "raw": {},
    }


def _normalize_color(value: Any) -> str:
    if not value:
        return ""
    text = str(value).strip().lstrip("#")
    if len(text) >= 6:
        return f"#{text[0:6]}"
    return text
