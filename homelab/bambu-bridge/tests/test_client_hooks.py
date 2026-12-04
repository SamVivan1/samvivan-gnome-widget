import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bambu_client import BambuClient  # noqa: E402
from camera import CameraManager, MockCameraSource  # noqa: E402
from timelapse import TimelapseRecorder  # noqa: E402


def test_closing_frame_saved_with_real_camera_manager(tmp_path):
    # The camera must still be open when the recorder handles FINISH.
    camera = CameraManager(MockCameraSource())
    recorder = TimelapseRecorder(tmp_path, camera, lambda frames, out: False, background=False)
    client = BambuClient("", "", "", camera=camera, recorder=recorder)
    client._connected = True
    # First RUNNING poll opens the camera; the frame is taken on the next one.
    for state, layer in (("RUNNING", 1), ("RUNNING", 1), ("FINISH", 1)):
        client._snapshot["job"] = {"state": state, "file": "part", "layer": layer}
        client._after_poll()
    names = sorted(p.name for p in tmp_path.rglob("*.jpg"))
    assert names == ["00001.jpg", "99999.jpg"]
    assert camera.active is False
