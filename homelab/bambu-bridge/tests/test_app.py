import importlib
import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

AUTH = {"Authorization": "Bearer t"}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("BAMBU_MOCK", "1")
    monkeypatch.setenv("API_TOKEN", "t")
    monkeypatch.setenv("TIMELAPSE_DIR", str(tmp_path / "timelapse"))
    import app as app_module

    app_module = importlib.reload(app_module)
    with TestClient(app_module.app) as test_client:
        yield test_client


def test_frame_requires_token(client):
    assert client.get("/camera/frame").status_code == 401


def test_frame_warms_then_returns_jpeg(client):
    deadline = time.time() + 3
    response = client.get("/camera/frame", headers=AUTH)
    while response.status_code == 202 and time.time() < deadline:
        time.sleep(0.2)
        response = client.get("/camera/frame", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert response.headers["cache-control"] == "no-store"
    assert float(response.headers["x-captured-at"]) > 0
    assert response.content.startswith(b"\xff\xd8")


def test_timelapse_list_and_bad_key(client):
    listing = client.get("/timelapse", headers=AUTH)
    assert listing.status_code == 200
    assert listing.json()["ok"] is True
    assert isinstance(listing.json()["jobs"], list)
    assert client.get("/timelapse/..%2F..%2Fetc/video", headers=AUTH).status_code == 404
    assert client.get("/timelapse/20261204T030509_none/video", headers=AUTH).status_code == 404
    assert client.get("/timelapse", ).status_code == 401


def test_status_has_camera_block(client):
    client.get("/camera/frame", headers=AUTH)
    camera = client.get("/status", headers=AUTH).json()["camera"]
    assert camera["active"] is True
    assert "last_frame_at" in camera


def test_health_rejects_missing_token(client):
    response = client.get("/health")
    assert response.status_code == 401
    assert response.json()["detail"] == "unauthorized"
    assert response.headers["www-authenticate"] == "Bearer"


def test_health_rejects_a_wrong_token(client):
    assert client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_health_accepts_the_configured_token(client):
    response = client.get("/health", headers=AUTH)
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert response.json()["mock"] is True


def test_status_returns_the_widget_contract(client):
    response = client.get("/status", headers=AUTH)
    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["connected"] is True
    assert payload["job"]["state"] in {"IDLE", "RUNNING", "PAUSE", "FINISH", "FAILED"}
    assert isinstance(payload["filament"]["ams"], list)
    assert isinstance(payload["temperatures"], dict)


def test_non_ascii_token_is_unauthorized_not_a_crash(client):
    assert client.get("/status", headers={"Authorization": "Bearer é".encode("latin-1")}).status_code == 401


def test_api_docs_are_not_public(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
