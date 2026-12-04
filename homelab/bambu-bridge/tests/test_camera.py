import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from camera import CameraManager  # noqa: E402


class FakeSource:
    def __init__(self, frame=b"\xff\xd8jpeg"):
        self.opened = 0
        self.closed = 0
        self.frame = frame
        self.is_open = False

    def open(self):
        self.opened += 1
        self.is_open = True

    def close(self):
        self.closed += 1
        self.is_open = False

    def latest(self):
        return self.frame if self.is_open else None


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(frame=b"\xff\xd8jpeg"):
    src, clock = FakeSource(frame), Clock()
    return src, clock, CameraManager(src, clock=clock, viewer_ttl=30.0)


def test_closed_when_no_reason():
    src, _, cam = make()
    cam.tick()
    assert cam.active is False
    assert src.opened == 0
    assert cam.frame() is None


def test_viewer_opens_and_expires():
    src, clock, cam = make()
    cam.touch_viewer()
    assert cam.active is True
    clock.t += 29
    cam.tick()
    assert cam.active is True
    clock.t += 2
    cam.tick()
    assert cam.active is False
    assert src.closed == 1
    assert cam.frame() is None


def test_printing_keeps_open_past_viewer_ttl():
    src, clock, cam = make()
    cam.set_printing(True)
    cam.touch_viewer()
    clock.t += 120
    cam.tick()
    assert cam.active is True
    cam.set_printing(False)
    cam.tick()
    assert cam.active is False


def test_frame_none_until_source_has_one():
    _, _, cam = make(frame=None)
    cam.touch_viewer()
    assert cam.frame() is None


def test_frame_returns_jpeg_and_capture_time():
    _, _, cam = make()
    cam.touch_viewer()
    jpeg, at = cam.frame()
    assert jpeg.startswith(b"\xff\xd8")
    assert at > 0
    assert cam.last_frame_at == at


def test_reopen_does_not_double_open():
    src, _, cam = make()
    cam.touch_viewer()
    cam.touch_viewer()
    assert src.opened == 1


def test_frame_is_bytes_when_source_gives_bytearray():
    # PrinterCamera stores frames as bytearray; HTTP responses need bytes.
    _, _, cam = make(frame=bytearray(b"\xff\xd8jpeg"))
    cam.touch_viewer()
    jpeg, _ = cam.frame()
    assert type(jpeg) is bytes
