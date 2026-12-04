import os
import sys
import time
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from timelapse import TimelapseRecorder, ffmpeg_cmd, job_key, valid_key  # noqa: E402

UTC = timezone.utc


class FakeCamera:
    def __init__(self):
        self.n = 0

    def frame(self):
        self.n += 1
        return (b"jpg%d" % self.n, time.time())


class Renders:
    def __init__(self, ok=True):
        self.calls = []
        self.ok = ok

    def __call__(self, frames_dir, out):
        self.calls.append((frames_dir, out))
        if self.ok:
            out.write_bytes(b"mp4")
        return self.ok


def make(tmp_path, renders=None):
    renders = renders or Renders()
    clock = [datetime(2026, 12, 4, 3, 5, 9, tzinfo=UTC)]
    rec = TimelapseRecorder(tmp_path, FakeCamera(), renders, now=lambda: clock[0], background=False)
    return rec, renders


def jpgs(tmp_path):
    return sorted(p.name for p in tmp_path.rglob("*.jpg"))


def test_job_key_sanitizes():
    key = job_key(datetime(2026, 12, 4, 3, 5, 9, tzinfo=UTC), "Part A/../x?.3mf")
    assert key == "20261204T030509_Part_A_.._x_.3mf"
    long_key = job_key(datetime(2026, 12, 4, 3, 5, 9, tzinfo=UTC), "a" * 200)
    assert len(long_key.split("_", 1)[1]) == 80
    assert valid_key(key) and valid_key(long_key)
    assert valid_key("../etc") is False
    assert valid_key("20261204T030509_a/b") is False


def test_saves_one_frame_per_new_layer(tmp_path):
    rec, _ = make(tmp_path)
    for layer in (1, 1, 2, 3):
        rec.on_status("RUNNING", "part", layer, None)
    assert jpgs(tmp_path) == ["00001.jpg", "00002.jpg", "00003.jpg"]


def test_ignores_layer_zero_and_none(tmp_path):
    rec, _ = make(tmp_path)
    rec.on_status("PREPARE", "part", 0, None)
    rec.on_status("RUNNING", "part", None, None)
    assert jpgs(tmp_path) == []


def test_layer_going_back_does_not_overwrite(tmp_path):
    rec, _ = make(tmp_path)
    rec.on_status("RUNNING", "part", 2, None)
    rec.on_status("RUNNING", "part", 0, None)
    rec.on_status("RUNNING", "part", 1, None)
    assert jpgs(tmp_path) == ["00002.jpg"]


def test_finish_writes_final_frame_and_renders(tmp_path):
    rec, renders = make(tmp_path)
    for layer in (1, 2, 3):
        rec.on_status("RUNNING", "part", layer, None)
    rec.on_status("FINISH", "part", 3, None)
    key = "20261204T030509_part"
    assert len(renders.calls) == 1
    frames_dir, out = renders.calls[0]
    assert frames_dir == tmp_path / key
    assert out == tmp_path / f"{key}.mp4"
    assert not (tmp_path / key).exists()
    job = rec.list_jobs()[0]
    assert job["key"] == key
    assert job["file"] == "part"
    assert job["result"] == "finished"
    assert job["frames"] == 4
    assert job["video_ready"] is True
    assert rec.video_path(key) == tmp_path / f"{key}.mp4"


def test_final_frame_is_saved(tmp_path):
    rec, renders = make(tmp_path, Renders(ok=False))
    rec.on_status("RUNNING", "part", 1, None)
    rec.on_status("FINISH", "part", 1, None)
    assert jpgs(tmp_path) == ["00001.jpg", "99999.jpg"]
    assert rec.list_jobs()[0]["video_ready"] is False


def test_failed_also_renders(tmp_path):
    rec, renders = make(tmp_path)
    rec.on_status("RUNNING", "part", 1, None)
    rec.on_status("FAILED", "part", 1, None)
    assert rec.list_jobs()[0]["result"] == "failed"
    assert len(renders.calls) == 1


def test_idle_after_active_ends_job_as_failed(tmp_path):
    rec, renders = make(tmp_path)
    rec.on_status("RUNNING", "part", 1, None)
    rec.on_status("IDLE", "", None, None)
    assert rec.list_jobs()[0]["result"] == "failed"
    assert len(renders.calls) == 1


def test_restart_resumes_same_job(tmp_path):
    rec_a, _ = make(tmp_path)
    rec_a.on_status("RUNNING", "part", 1, None)
    rec_a.on_status("RUNNING", "part", 2, None)
    rec_b, _ = make(tmp_path)
    rec_b.on_status("RUNNING", "part", 3, None)
    folders = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert len(folders) == 1
    assert jpgs(tmp_path) == ["00001.jpg", "00002.jpg", "00003.jpg"]


def test_no_frames_when_idle(tmp_path):
    rec, renders = make(tmp_path)
    for _ in range(3):
        rec.on_status("IDLE", "", None, None)
    assert list(tmp_path.iterdir()) == []
    assert renders.calls == []


def test_cleanup_retention(tmp_path):
    rec, _ = make(tmp_path)
    now = time.time()
    old_video = tmp_path / "20261120T000000_old.mp4"
    new_video = tmp_path / "20261128T000000_new.mp4"
    stale_frames = tmp_path / "20261130T000000_stale"
    fresh_frames = tmp_path / "20261203T000000_fresh"
    for video in (old_video, new_video):
        video.write_bytes(b"mp4")
    for folder in (stale_frames, fresh_frames):
        folder.mkdir()
        (folder / "00001.jpg").write_bytes(b"jpg")
    os.utime(old_video, (now - 8 * 86400, now - 8 * 86400))
    os.utime(new_video, (now - 6 * 86400, now - 6 * 86400))
    os.utime(stale_frames, (now - 3 * 86400, now - 3 * 86400))
    rec.cleanup()
    assert not old_video.exists()
    assert new_video.exists()
    assert not stale_frames.exists()
    assert fresh_frames.exists()


def test_ffmpeg_cmd_values(tmp_path):
    cmd = ffmpeg_cmd(tmp_path / "k", tmp_path / "k.mp4")
    joined = " ".join(cmd)
    assert cmd[:3] == ["nice", "-n", "19"]
    assert "-threads 1" in joined
    assert "-crf 28" in joined
    assert "-framerate 30" in joined
    assert "+faststart" in joined
    assert "scale='min(1280,iw)':-2" in joined
