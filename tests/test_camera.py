"""Webcam helper: JPEG repair and device choice (no camera needed)."""
from p3d import camera


def test_fix_jpeg_adds_huffman_tables_only_when_missing():
    sof = b"\xff\xd8\xff\xc0\x00\x11" + b"\x00" * 15 + b"\xff\xda"
    fixed = camera._fix_jpeg(sof)
    assert b"\xff\xc4" in fixed and fixed.index(b"\xff\xc4") < fixed.index(b"\xff\xc0")
    assert camera._fix_jpeg(fixed) == fixed


def test_configured_device_wins():
    assert camera.find_device("/dev/video7") == "/dev/video7"
