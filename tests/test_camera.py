"""Webcam helper: JPEG repair and device choice (no camera needed)."""
from p3d import camera


def test_fix_jpeg_adds_huffman_tables_only_when_missing():
    sof = b"\xff\xd8\xff\xc0\x00\x11" + b"\x00" * 15 + b"\xff\xda"
    fixed = camera._fix_jpeg(sof)
    assert b"\xff\xc4" in fixed and fixed.index(b"\xff\xc4") < fixed.index(b"\xff\xc0")
    assert camera._fix_jpeg(fixed) == fixed


def test_configured_device_wins(monkeypatch):
    monkeypatch.setattr(camera, "WINDOWS", False)
    monkeypatch.setattr(camera, "fcntl", object())
    assert camera.find_device("/dev/video7") == "/dev/video7"


def test_windows_needs_a_camera_number(monkeypatch):
    monkeypatch.setattr(camera, "WINDOWS", True)
    monkeypatch.setattr(camera, "_cv2", lambda: object())
    assert camera.find_device("") == ""            # never guess: index 0 may be the laptop's own webcam
    assert camera.find_device("/dev/video0") == ""
    assert camera.find_device("1") == "cam:1"
    assert camera.find_device("cam:2") == "cam:2"
    monkeypatch.setattr(camera, "_cv2", lambda: None)
    assert camera.find_device("1") == ""           # OpenCV missing -> camera reports unavailable
