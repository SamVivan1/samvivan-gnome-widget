import asyncio
import importlib
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import ClassVar

import httpx
import pytest
from control import (
    ControlError,
    check_action,
    check_power_off,
    check_start,
    sanitize_print_name,
)
from fastapi.testclient import TestClient
from power import HomeAssistantPower

AUTH = {"Authorization": "Bearer t"}


def three_mf() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "G28\n")
    return buffer.getvalue()


# ----------------------------------------------------------------- pure rules


@pytest.mark.parametrize(
    ("action", "state"),
    [("pause", "RUNNING"), ("pause", "PREPARE"), ("resume", "PAUSE"), ("stop", "PAUSE"), ("light_on", "IDLE"), ("light_off", "RUNNING")],
)
def test_allowed_actions(action, state):
    check_action(action, state, True)


@pytest.mark.parametrize(
    ("action", "state", "code"),
    [("pause", "IDLE", 409), ("resume", "RUNNING", 409), ("stop", "FINISH", 409), ("explode", "IDLE", 400)],
)
def test_refused_actions(action, state, code):
    with pytest.raises(ControlError) as error:
        check_action(action, state, True)
    assert error.value.status == code


def test_nothing_is_sent_while_disconnected():
    with pytest.raises(ControlError) as error:
        check_action("light_on", "IDLE", False)
    assert error.value.status == 503


def test_start_only_when_idle():
    check_start("IDLE", True)
    check_start("FINISH", True)
    for state in ("RUNNING", "UNKNOWN", "SLICING", ""):
        with pytest.raises(ControlError):
            check_start(state, True)


def test_power_off_only_in_a_known_ready_state():
    for state in ("IDLE", "FINISH", "FAILED"):
        check_power_off(state)
    for state in ("PREPARE", "RUNNING", "PAUSE", "UNKNOWN", ""):
        with pytest.raises(ControlError):
            check_power_off(state)


def test_sanitize_print_name():
    assert sanitize_print_name("../x/Bracket kiri (v2).gcode.3mf") == "Bracket kiri v2.gcode.3mf"
    assert sanitize_print_name("plate.3mf") == "plate.gcode.3mf"
    with pytest.raises(ControlError):
        sanitize_print_name("model.stl")
    with pytest.raises(ControlError):
        sanitize_print_name("().3mf")


# ------------------------------------------------------------- home assistant


class _FakeHA(BaseHTTPRequestHandler):
    state = "off"
    calls: ClassVar[list] = []

    def _reply(self, payload, code=200):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer ha":
            return self._reply({}, 401)
        self._reply({"state": _FakeHA.state})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        _FakeHA.calls.append((self.path, body))
        _FakeHA.state = "on" if self.path.endswith("turn_on") else "off"
        self._reply([])

    def log_message(self, *_args):
        pass


@pytest.fixture()
def fake_ha():
    server = HTTPServer(("127.0.0.1", 0), _FakeHA)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _FakeHA.state = "off"
    _FakeHA.calls = []
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_home_assistant_power(fake_ha):
    power = HomeAssistantPower(fake_ha, "ha", "switch.printer_plug")
    assert power.configured
    assert power.state() == "off"
    power.set(True)
    assert power.state() == "on"
    assert _FakeHA.calls[-1] == ("/api/services/switch/turn_on", {"entity_id": "switch.printer_plug"})


def test_home_assistant_unconfigured_or_unreachable():
    assert HomeAssistantPower("", "", "").state() is None
    with pytest.raises(ControlError) as error:
        HomeAssistantPower("", "", "").set(True)
    assert error.value.status == 404
    with pytest.raises(ControlError) as error:
        HomeAssistantPower("http://127.0.0.1:9", "ha", "switch.x", timeout=0.5).set(False)
    assert error.value.status == 502


# ------------------------------------------------------------------ endpoints


def make_app(tmp_path, monkeypatch, control: bool, ha_url: str = ""):
    monkeypatch.setenv("BAMBU_MOCK", "1")
    monkeypatch.setenv("API_TOKEN", "t")
    monkeypatch.setenv("TIMELAPSE_DIR", str(tmp_path / "timelapse"))
    monkeypatch.setenv("BAMBU_CONTROL", "1" if control else "0")
    monkeypatch.setenv("HA_URL", ha_url)
    monkeypatch.setenv("HA_TOKEN", "ha" if ha_url else "")
    monkeypatch.setenv("HA_PRINTER_SWITCH", "switch.printer_plug" if ha_url else "")
    import app as app_module

    return importlib.reload(app_module)


def wait_state(client, state):
    import time

    deadline = time.time() + 3
    while time.time() < deadline:
        if client.get("/status", headers=AUTH).json()["job"]["state"] == state:
            return True
        time.sleep(0.05)
    return False


def test_control_is_off_by_default(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=False)
    with TestClient(module.app) as client:
        assert client.get("/status", headers=AUTH).json()["controls"]["enabled"] is False
        assert client.post("/control/pause", headers=AUTH).status_code == 403
        assert client.post("/print?filename=a.gcode.3mf", headers=AUTH, content=three_mf()).status_code == 403
        assert client.post("/power/on", headers=AUTH).status_code == 403


def test_control_requires_token(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=True)
    with TestClient(module.app) as client:
        assert client.post("/control/pause").status_code == 401
        assert client.post("/print?filename=a.gcode.3mf", content=three_mf()).status_code == 401


def test_pause_resume_stop_and_light(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=True)
    with TestClient(module.app) as client:
        assert wait_state(client, "RUNNING")
        assert client.post("/control/resume", headers=AUTH).status_code == 409
        assert client.post("/control/pause", headers=AUTH).json() == {"ok": True, "action": "pause"}
        assert client.get("/status", headers=AUTH).json()["job"]["state"] == "PAUSE"
        assert client.post("/control/resume", headers=AUTH).status_code == 200
        assert client.post("/control/light_off", headers=AUTH).status_code == 200
        assert client.get("/status", headers=AUTH).json()["light"] == "off"
        assert client.post("/control/stop", headers=AUTH).status_code == 200
        assert client.get("/status", headers=AUTH).json()["job"]["state"] == "IDLE"
        assert client.post("/control/stop", headers=AUTH).status_code == 409


def test_print_upload(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=True)
    with TestClient(module.app) as client:
        assert wait_state(client, "RUNNING")
        busy = client.post("/print?filename=Bracket.gcode.3mf", headers=AUTH, content=three_mf())
        assert busy.status_code == 409
        client.post("/control/stop", headers=AUTH)
        assert client.post("/print?filename=model.stl", headers=AUTH, content=three_mf()).status_code == 400
        assert client.post("/print?filename=a.gcode.3mf", headers=AUTH, content=b"not a zip").status_code == 400
        started = client.post("/print?filename=Bracket kiri.gcode.3mf&plate=2", headers=AUTH, content=three_mf())
        assert started.status_code == 200, started.text
        assert started.json() == {"ok": True, "file": "Bracket kiri.gcode.3mf", "plate": 2}
        job = client.get("/status", headers=AUTH).json()["job"]
        assert job["state"] == "RUNNING"
        assert job["file"] == "Bracket kiri.gcode.3mf"


def test_print_defaults_only_bed_leveling(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=True)
    with TestClient(module.app) as client:
        assert wait_state(client, "RUNNING")
        client.post("/control/stop", headers=AUTH)
        started = client.post("/print?filename=Bracket kiri.gcode.3mf&plate=2", headers=AUTH, content=three_mf())
        assert started.status_code == 200, started.text
        payload = module.client.last_print_payload
        assert payload["print"] == {
            "command": "project_file",
            "param": "Metadata/plate_2.gcode",
            "file": "Bracket kiri.gcode.3mf",
            "url": "ftp:///Bracket kiri.gcode.3mf",
            "subtask_name": "Bracket kiri",
            "bed_leveling": True,
            "bed_type": "textured_plate",
            "flow_cali": False,
            "vibration_cali": False,
            "timelapse": False,
            "layer_inspect": False,
            "sequence_id": "10000000",
            "use_ams": False,
            "ams_mapping": [-1],
            "skip_objects": None,
        }


def test_print_options_override(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=True)
    with TestClient(module.app) as client:
        assert wait_state(client, "RUNNING")
        client.post("/control/stop", headers=AUTH)
        query = "filename=a.gcode.3mf&bed_leveling=false&flow_cali=true&vibration_cali=true&timelapse=true&use_ams=true&ams_slot=2"
        started = client.post(f"/print?{query}", headers=AUTH, content=three_mf())
        assert started.status_code == 200, started.text
        command = module.client.last_print_payload["print"]
        assert command["bed_leveling"] is False
        assert command["flow_cali"] is True
        assert command["vibration_cali"] is True
        assert command["timelapse"] is True
        assert command["use_ams"] is True
        assert command["ams_mapping"] == [2]


class _FakePrinter:
    def __init__(self, reply):
        self.reply = reply
        self.uploaded = b""
        self.published = []
        self.mqtt_client = self

    def upload_file(self, file, _name):
        self.uploaded = file.read()
        return self.reply

    def _PrinterMQTTClient__publish_command(self, payload):
        self.published.append(payload)
        return True


@pytest.mark.parametrize(("reply", "status", "commands"), [("226 Transfer complete", 200, 1), (None, 502, 0)])
def test_print_starts_only_after_a_confirmed_upload(tmp_path, monkeypatch, reply, status, commands):
    module = make_app(tmp_path, monkeypatch, control=True)
    printer = _FakePrinter(reply)
    # No lifespan here, so the mock poll loop does not overwrite the state.
    module.client._mock = False
    module.client._connected = True
    module.client._snapshot["job"]["state"] = "IDLE"
    module.client._printer = printer
    body = three_mf()
    response = TestClient(module.app).post("/print?filename=a.gcode.3mf", headers=AUTH, content=body)
    assert response.status_code == status
    assert printer.uploaded == body
    assert len(printer.published) == commands


def test_upload_does_not_block_other_requests(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=True)
    release = threading.Event()
    started = threading.Event()

    def slow_upload(*_args, **_kwargs):
        started.set()
        assert release.wait(5), "the event loop was blocked by the upload"

    monkeypatch.setattr(module.client, "start_print_file", slow_upload)

    async def scenario():
        transport = httpx.ASGITransport(app=module.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t", headers=AUTH) as client:
            upload = asyncio.create_task(client.post("/print?filename=a.3mf", content=three_mf()))
            while not started.is_set():
                await asyncio.sleep(0.01)
            assert (await client.get("/status")).status_code == 200
            release.set()
            assert (await upload).status_code == 200

    asyncio.run(scenario())


def test_power_endpoints(tmp_path, monkeypatch, fake_ha):
    module = make_app(tmp_path, monkeypatch, control=True, ha_url=fake_ha)
    with TestClient(module.app) as client:
        assert client.get("/status", headers=AUTH).json()["controls"]["power"] is True
        assert client.get("/power", headers=AUTH).json()["state"] == "off"
        assert client.post("/power/on", headers=AUTH).json() == {"ok": True, "state": "on"}
        assert wait_state(client, "RUNNING")
        # Mock printer is printing: switching it off must be refused.
        assert client.post("/power/off", headers=AUTH).status_code == 409
        client.post("/control/stop", headers=AUTH)
        assert client.post("/power/off", headers=AUTH).status_code == 200
        assert client.post("/power/maybe", headers=AUTH).status_code == 400


def test_power_unconfigured(tmp_path, monkeypatch):
    module = make_app(tmp_path, monkeypatch, control=True)
    with TestClient(module.app) as client:
        assert client.get("/status", headers=AUTH).json()["controls"]["power"] is False
        assert client.post("/power/on", headers=AUTH).status_code == 404
