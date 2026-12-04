"""FastAPI bridge exposing a Bambu Lab printer status as JSON.

Designed to run on a homelab host next to the printer (local MQTT),
and be exposed publicly through a Cloudflare Tunnel:

    printer --MQTT(LAN)--> bambu-bridge --HTTPS+token--> cloudflared --> widget

Environment:
    BAMBU_IP            printer LAN IP (required unless BAMBU_MOCK=1)
    BAMBU_SERIAL        printer serial number (required unless BAMBU_MOCK=1)
    BAMBU_ACCESS_CODE   LAN access code, 8 digits (required unless BAMBU_MOCK=1)
    API_TOKEN           shared secret; leave empty or ``auto`` to generate one
    API_TOKEN_FILE      where a generated token is stored (default ./data/api_token)
    PORT                listen port (default 8080)
    BAMBU_POLL          snapshot refresh seconds (default 1.0)
    BAMBU_MOCK          set to 1 to serve simulated data (no printer needed)
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, status
from fastapi.responses import FileResponse, JSONResponse, Response

from bambu_client import BambuClient
from camera import BambuCameraSource, CameraManager, MockCameraSource
from timelapse import TimelapseRecorder

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
_LOGGER = logging.getLogger("bambu_bridge")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_flag(name: str) -> bool:
    return _env(name).lower() in {"1", "true", "yes", "on"}


def _resolve_token() -> tuple[str, str]:
    """Return (token, source). Generates and persists one when unset."""
    configured = _env("API_TOKEN")

    if configured and configured.lower() != "auto":
        return configured, "API_TOKEN environment variable"

    token_file = _env("API_TOKEN_FILE", os.path.join(os.getcwd(), "data", "api_token"))

    try:
        with open(token_file, encoding="utf-8") as handle:
            existing = handle.read().strip()
        if existing:
            return existing, f"generated token file {token_file}"
    except OSError:
        pass

    token = secrets.token_hex(32)

    try:
        os.makedirs(os.path.dirname(token_file) or ".", exist_ok=True)
        with open(token_file, "w", encoding="utf-8") as handle:
            handle.write(token)
        os.chmod(token_file, 0o600)
        return token, f"newly generated token saved to {token_file}"
    except OSError as error:
        _LOGGER.warning("could not persist generated token to %s: %s", token_file, error)
        return token, "newly generated token (not persisted)"


MOCK = _env_flag("BAMBU_MOCK")
API_TOKEN, API_TOKEN_SOURCE = _resolve_token()

camera = CameraManager(
    MockCameraSource() if MOCK else BambuCameraSource(_env("BAMBU_IP"), _env("BAMBU_ACCESS_CODE"))
)
recorder = TimelapseRecorder(
    Path(_env("TIMELAPSE_DIR") or os.path.join(os.getcwd(), "data", "timelapse")), camera
)

client = BambuClient(
    printer_ip=_env("BAMBU_IP"),
    access_code=_env("BAMBU_ACCESS_CODE"),
    serial=_env("BAMBU_SERIAL"),
    poll_seconds=float(_env("BAMBU_POLL", "1.0") or "1.0"),
    mock=MOCK,
    camera=camera,
    recorder=recorder,
)


def _validate_config() -> None:
    if MOCK:
        return
    missing = [name for name in ("BAMBU_IP", "BAMBU_SERIAL", "BAMBU_ACCESS_CODE") if not _env(name)]
    if missing:
        raise SystemExit(f"missing required environment variables: {', '.join(missing)}")


def require_token(authorization: str = Header(default="")) -> None:
    expected = f"Bearer {API_TOKEN}"
    if not API_TOKEN or not hmac.compare_digest(authorization, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )


def _print_token_banner() -> None:
    if not API_TOKEN_SOURCE.startswith("newly"):
        # Token was provided via env or loaded from file — do not log it.
        _LOGGER.info("Bambu Bridge API token loaded (%s)", API_TOKEN_SOURCE)
        return

    line = "=" * 72
    _LOGGER.info(line)
    _LOGGER.info("Bambu Bridge API token (%s)", API_TOKEN_SOURCE)
    _LOGGER.info("")
    _LOGGER.info("    %s", API_TOKEN)
    _LOGGER.info("")
    _LOGGER.info("Paste it into: Preferences -> Bambu Lab -> Bearer token")
    _LOGGER.info(line)


def _startup() -> None:
    _validate_config()
    _LOGGER.info("starting bambu bridge (mock=%s)", MOCK)
    _print_token_banner()
    client.start()


def _shutdown() -> None:
    client.stop()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _startup()
    try:
        yield
    finally:
        _shutdown()


app = FastAPI(title="Bambu Bridge", version="1.0.0", lifespan=lifespan)


@app.get("/")
def root() -> dict:
    return {
        "service": "bambu-bridge",
        "ok": True,
        "mock": MOCK,
        "endpoints": ["/health", "/status", "/camera/frame", "/timelapse"],
    }


@app.get("/health")
def health(_: None = Depends(require_token)) -> dict:
    return {
        "ok": True,
        "connected": client.connected,
        "error": client.last_error,
        "mock": MOCK,
    }


@app.get("/status")
def status_endpoint(_: None = Depends(require_token)) -> dict:
    payload = client.status()
    payload["ok"] = True
    payload["camera"] = {"active": camera.active, "last_frame_at": camera.last_frame_at}
    return payload


_NO_STORE = {"Cache-Control": "no-store"}


@app.get("/camera/frame")
def camera_frame(_: None = Depends(require_token)) -> Response:
    """Latest JPEG. Each call keeps the camera open for 30 s more."""
    camera.touch_viewer()
    frame = camera.frame()
    if frame is None:
        return JSONResponse({"ok": True, "warming": True}, status_code=202, headers=_NO_STORE)
    jpeg, captured_at = frame
    return Response(jpeg, media_type="image/jpeg",
                    headers={**_NO_STORE, "X-Captured-At": f"{captured_at:.3f}"})


@app.get("/timelapse")
def timelapse_list(_: None = Depends(require_token)) -> dict:
    return {"ok": True, "jobs": recorder.list_jobs()}


@app.get("/timelapse/{key}/video")
def timelapse_video(key: str, _: None = Depends(require_token)) -> FileResponse:
    path = recorder.video_path(key)
    if path is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not found")
    return FileResponse(path, media_type="video/mp4", filename=f"{key}.mp4")


if __name__ == "__main__":  # pragma: no cover
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(_env("PORT", "8080") or "8080"))
