"""Per-layer timelapse: one JPEG per new layer, rendered to MP4 after the job.

Layout under ``root``::

    <key>/00001.jpg ...  frames of a job (deleted once the MP4 is rendered)
    <key>/99999.jpg      closing frame (the finished part)
    <key>.json           job metadata
    <key>.mp4            rendered video
    current.json         the running job, so a bridge restart resumes it

The printer's own timelapse is not used: it parks the head for every photo,
which costs print time and quality.
"""

from __future__ import annotations

import json
import logging
import queue
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

_LOGGER = logging.getLogger("bambu_bridge")

ACTIVE_STATES = {"PREPARE", "RUNNING", "PAUSE"}
END_STATES = {"FINISH": "finished", "FAILED": "failed"}
VIDEO_TTL = 7 * 86400
FRAMES_TTL = 2 * 86400
_KEY_RE = re.compile(r"^[0-9]{8}T[0-9]{6}_[A-Za-z0-9._-]{1,80}$")


def job_key(started_utc: datetime, file: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]", "_", file)[:80] or "job"
    return f"{started_utc.astimezone(timezone.utc):%Y%m%dT%H%M%S}_{name}"


def valid_key(key: str) -> bool:
    return bool(_KEY_RE.match(key))


def ffmpeg_cmd(frames_dir: Path, out: Path) -> list[str]:
    return [
        "nice", "-n", "19", "ffmpeg", "-y", "-loglevel", "error", "-threads", "1",
        "-framerate", "30", "-pattern_type", "glob", "-i", str(frames_dir / "*.jpg"),
        "-vf", "scale='min(1280,iw)':-2",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "28", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", "-f", "mp4", str(out),
    ]


def render_ffmpeg(frames_dir: Path, out: Path) -> bool:
    partial = out.with_suffix(".part")
    try:
        subprocess.run(ffmpeg_cmd(frames_dir, partial), check=True, timeout=1800,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        partial.replace(out)
        return True
    except (subprocess.SubprocessError, OSError) as error:
        _LOGGER.warning("timelapse render failed for %s: %s", frames_dir.name, error)
        partial.unlink(missing_ok=True)
        return False


def _parse_started(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        if str(value).isdigit():
            return datetime.fromtimestamp(int(value), timezone.utc)
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, OSError):
        return None


class TimelapseRecorder:
    def __init__(self, root: Path, camera, render: Callable[[Path, Path], bool] = render_ffmpeg,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 background: bool = True) -> None:
        self._root = Path(root)
        self._root.mkdir(parents=True, exist_ok=True)
        self._camera = camera
        self._render = render
        self._now = now
        self._lock = threading.Lock()
        self._current: dict | None = self._read(self._root / "current.json")
        self._queue: queue.Queue[str] | None = None
        if background:
            self._queue = queue.Queue()
            threading.Thread(target=self._render_worker, name="timelapse-render", daemon=True).start()

    # ------------------------------------------------------------------ API

    def on_status(self, state: str, file: str, layer: int | None, started_at: str | None) -> None:
        state = (state or "").upper()
        with self._lock:
            current = self._current
            if state in ACTIVE_STATES and file:
                if current is not None and current["file"] != file:
                    self._end("failed")
                    current = None
                if current is None:
                    self._start(file, started_at)
                if layer and layer > self._current["last_layer"]:
                    if self._save_frame(f"{layer:05d}.jpg"):
                        self._current["last_layer"] = layer
                        self._write(self._root / "current.json", self._current)
            elif current is not None and (state in END_STATES or state == "IDLE"):
                self._end(END_STATES.get(state, "failed"))

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            running = self._current["key"] if self._current else None
            for video in self._root.glob("*.mp4"):
                if now - video.stat().st_mtime > VIDEO_TTL:
                    video.unlink(missing_ok=True)
                    (self._root / f"{video.stem}.json").unlink(missing_ok=True)
            for folder in self._root.iterdir():
                if not folder.is_dir() or folder.name == running:
                    continue
                if not (self._root / f"{folder.name}.mp4").exists() and now - folder.stat().st_mtime > FRAMES_TTL:
                    shutil.rmtree(folder, ignore_errors=True)
                    (self._root / f"{folder.name}.json").unlink(missing_ok=True)

    def list_jobs(self) -> list[dict]:
        jobs = []
        for meta_path in sorted(self._root.glob("*.json"), reverse=True):
            if meta_path.name == "current.json" or not valid_key(meta_path.stem):
                continue
            meta = self._read(meta_path)
            if meta is None:
                continue
            meta["video_ready"] = (self._root / f"{meta_path.stem}.mp4").exists()
            jobs.append(meta)
        return jobs

    def video_path(self, key: str) -> Path | None:
        if not valid_key(key):
            return None
        path = self._root / f"{key}.mp4"
        return path if path.exists() else None

    # -------------------------------------------------------------- internals

    def _start(self, file: str, started_at: str | None) -> None:
        started = _parse_started(started_at) or self._now()
        key = job_key(started, file)
        (self._root / key).mkdir(exist_ok=True)
        self._current = {"key": key, "file": file, "started_at": started.isoformat(), "last_layer": 0}
        self._write(self._root / "current.json", self._current)
        self._write(self._root / f"{key}.json", self._meta(self._current, None, None, 0))

    def _end(self, result: str) -> None:
        current, self._current = self._current, None
        (self._root / "current.json").unlink(missing_ok=True)
        if current is None:
            return
        key = current["key"]
        self._current = current
        self._save_frame("99999.jpg")
        self._current = None
        frames = len(list((self._root / key).glob("*.jpg")))
        self._write(self._root / f"{key}.json",
                    self._meta(current, self._now().isoformat(), result, frames))
        if frames == 0:
            shutil.rmtree(self._root / key, ignore_errors=True)
            return
        if self._queue is not None:
            self._queue.put(key)
        else:
            self._render_one(key)

    def _save_frame(self, name: str) -> bool:
        frame = self._camera.frame()
        if frame is None or self._current is None:
            return False
        (self._root / self._current["key"] / name).write_bytes(frame[0])
        return True

    def _render_worker(self) -> None:
        while True:
            self._render_one(self._queue.get())

    def _render_one(self, key: str) -> None:
        folder = self._root / key
        if self._render(folder, self._root / f"{key}.mp4"):
            shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def _meta(current: dict, ended_at: str | None, result: str | None, frames: int) -> dict:
        return {"key": current["key"], "file": current["file"], "started_at": current["started_at"],
                "ended_at": ended_at, "result": result, "frames": frames}

    @staticmethod
    def _read(path: Path) -> dict | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    @staticmethod
    def _write(path: Path, data: dict) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
