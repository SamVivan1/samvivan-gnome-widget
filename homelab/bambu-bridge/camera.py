"""Printer camera, opened only while printing or while an admin is watching.

The printer sits in a bedroom, so the camera connection must not stay open
without a reason. Two reasons exist:

* printing  - set from the MQTT state every poll (per-layer photos need it);
* watching  - each ``/camera/frame`` request keeps it alive for ``viewer_ttl``.

When neither holds, the connection is closed and the last frame is dropped.
A frame source only has to ``open``, ``close`` and return the ``latest`` JPEG,
so an external camera can replace the built-in one later.
"""

from __future__ import annotations

import io
import threading
import time
from collections.abc import Callable
from typing import Protocol


class FrameSource(Protocol):
    def open(self) -> None: ...
    def close(self) -> None: ...
    def latest(self) -> bytes | None: ...


class BambuCameraSource:
    """Built-in camera of A1 / P1 printers (TLS JPEG stream on port 6000)."""

    def __init__(self, ip: str, access_code: str) -> None:
        self._ip = ip
        self._access_code = access_code
        self._camera = None

    def open(self) -> None:
        from bambulabs_api.camera_client import PrinterCamera

        self._camera = PrinterCamera(self._ip, self._access_code)
        self._camera.start()

    def close(self) -> None:
        camera, self._camera = self._camera, None
        if camera is not None:
            # stop() joins a thread that may sit in a blocking read; flagging
            # it lets the thread exit on its own after the next chunk.
            camera.alive = False
            camera.last_frame = None

    def latest(self) -> bytes | None:
        camera = self._camera
        return None if camera is None else camera.last_frame


class MockCameraSource:
    """Generated frames for BAMBU_MOCK=1 and tests."""

    def __init__(self) -> None:
        self._open = False

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def latest(self) -> bytes | None:
        if not self._open:
            return None
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (320, 180), (30, 30, 30))
        ImageDraw.Draw(image).text((10, 80), time.strftime("%H:%M:%S"), fill=(240, 240, 240))
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG")
        return buffer.getvalue()


class CameraManager:
    def __init__(self, source: FrameSource, clock: Callable[[], float] = time.monotonic,
                 viewer_ttl: float = 30.0) -> None:
        self._source = source
        self._clock = clock
        self._viewer_ttl = viewer_ttl
        self._lock = threading.Lock()
        self._open = False
        self._printing = False
        self._viewer_until = 0.0
        self._last_raw: bytes | bytearray | None = None
        self._last_jpeg: bytes | None = None
        self._last_at: float | None = None

    @property
    def active(self) -> bool:
        return self._open

    @property
    def last_frame_at(self) -> float | None:
        return self._last_at

    def set_printing(self, printing: bool) -> None:
        with self._lock:
            self._printing = printing
            self._apply()

    def touch_viewer(self) -> None:
        with self._lock:
            self._viewer_until = self._clock() + self._viewer_ttl
            self._apply()

    def tick(self) -> None:
        with self._lock:
            self._apply()

    def frame(self) -> tuple[bytes, float] | None:
        with self._lock:
            if not self._open:
                return None
            raw = self._source.latest()
            if raw is None:
                return None
            if raw is not self._last_raw:
                self._last_raw = raw
                self._last_jpeg = bytes(raw)  # PrinterCamera hands out bytearray
                self._last_at = time.time()
            return self._last_jpeg, self._last_at

    def _apply(self) -> None:
        wanted = self._printing or self._clock() < self._viewer_until
        if wanted and not self._open:
            self._source.open()
            self._open = True
        elif not wanted and self._open:
            self._source.close()
            self._open = False
            self._last_raw = None
            self._last_jpeg = None
            self._last_at = None
