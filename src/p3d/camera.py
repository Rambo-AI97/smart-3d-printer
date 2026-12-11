"""USB webcam for the dashboard: pure-Python V4L2 MJPEG capture on Linux, OpenCV (DirectShow) on Windows.

The camera only runs while someone watches: the first viewer starts it, and it
stops IDLE_STOP seconds after the last frame was asked for (frees USB, no CPU).
Linux: frames come straight from the camera's own JPEG encoder, so serving costs ~0 CPU.
Windows: `pip install opencv-python-headless`; camera_device must be set to the camera's
DirectShow number ("1", "cam:1"). Never guessed: index 0 is often the laptop's own webcam.
"""
from __future__ import annotations

import sys

try:
    import fcntl          # Linux only (V4L2 ioctl)
except ImportError:
    fcntl = None
import glob
import mmap
import os
import select
import struct
import threading
import time

WINDOWS = sys.platform == "win32"


def _win_index(configured: str):
    """'1' / 'cam:1' -> 1; anything else (empty, a /dev path) -> None."""
    s = str(configured or "").strip().lower().removeprefix("cam:")
    return int(s) if s.isdigit() else None


def _cv2():
    try:
        import cv2
        return cv2
    except ImportError:
        return None

IDLE_STOP = 20.0          # seconds without a viewer before the camera turns off
WARMUP_FRAMES = 8         # first frames after start are dark (auto exposure settles)

_BUF_T = 1                # V4L2_BUF_TYPE_VIDEO_CAPTURE
_MEM_MMAP = 1
_FMT_MJPG = struct.unpack("<I", b"MJPG")[0]


def _ioc(d, nr, size):
    return (d << 30) | (size << 16) | (ord("V") << 8) | nr


_S_FMT = _ioc(3, 5, 208)
_REQBUFS = _ioc(3, 8, 20)
_QUERYBUF = _ioc(3, 9, 88)
_QBUF = _ioc(3, 15, 88)
_DQBUF = _ioc(3, 17, 88)
_STREAMON = _ioc(1, 18, 4)
_STREAMOFF = _ioc(1, 19, 4)
_S_PARM = _ioc(3, 22, 204)

# Standard JPEG Huffman tables (ITU T.81 K.3). UVC cameras often leave the DHT
# segment out of MJPEG frames; some decoders then refuse the picture.
_DHT = bytes.fromhex(
    "ffc401a2"
    "0000010501010101010100000000000000000102030405060708090a0b"
    "0100030101010101010101010000000000000102030405060708090a0b"
    "100002010303020403050504040000017d"
    "01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282"
    "090a161718191a25262728292a3435363738393a434445464748494a535455565758595a"
    "636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5"
    "a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5"
    "e6e7e8e9eaf1f2f3f4f5f6f7f8f9fa"
    "1100020102040403040705040400010277"
    "000102031104052131061241510761711322328108144291a1b1c109233352f0156272d10a"
    "162434e125f11718191a262728292a35363738393a434445464748494a535455565758595a"
    "636465666768696a737475767778797a82838485868788898a92939495969798999aa2a3a4"
    "a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae2e3e4e5"
    "e6e7e8e9eaf2f3f4f5f6f7f8f9fa"
)


def _fix_jpeg(data: bytes) -> bytes:
    """Insert the standard Huffman tables when the camera left them out."""
    head = data[:2048]
    if b"\xff\xc4" in head:
        return data
    i = head.find(b"\xff\xc0")
    if i < 0:
        return data
    return data[:i] + _DHT + data[i:]


def find_device(configured: str = "") -> str:
    """Configured path, else the first USB webcam's capture node, else /dev/video0.
    Windows: 'cam:N' only when camera_device names a number and OpenCV is installed."""
    if WINDOWS:
        i = _win_index(configured)
        return f"cam:{i}" if i is not None and _cv2() else ""
    if fcntl is None:
        return ""
    if configured:
        return configured
    nodes = sorted(glob.glob("/dev/v4l/by-id/*-video-index0"))
    if nodes:
        return nodes[0]
    return "/dev/video0" if os.path.exists("/dev/video0") else ""


class Camera:
    def __init__(self, device: str = "", width: int = 1280, height: int = 720, fps: int = 10):
        self.device, self.width, self.height, self.fps = device, width, height, fps
        self.frame: bytes | None = None
        self.seq = 0
        self.error = ""
        self.last_wanted = 0.0
        self._cond = threading.Condition()
        self._thread: threading.Thread | None = None

    # ---- public -------------------------------------------------------
    def available(self) -> bool:
        return bool(find_device(self.device))

    def status(self) -> dict:
        dev = find_device(self.device)
        return {"available": bool(dev), "device": os.path.basename(dev) if dev else "",
                "running": bool(self._thread and self._thread.is_alive()), "error": self.error,
                "width": self.width, "height": self.height, "fps": self.fps}

    def wait_frame(self, after_seq: int = 0, timeout: float = 5.0):
        """Next frame newer than after_seq -> (seq, jpeg) or (after_seq, None) on timeout."""
        self._want()
        end = time.monotonic() + timeout
        with self._cond:
            while self.seq <= after_seq or self.frame is None:
                left = end - time.monotonic()
                if left <= 0:
                    return after_seq, None
                self._cond.wait(left)
                self._want()
            return self.seq, self.frame

    def snapshot(self, timeout: float = 8.0) -> bytes | None:
        """One fresh, exposure-settled frame."""
        cold = not (self._thread and self._thread.is_alive())
        seq, img = self.wait_frame(self.seq + (WARMUP_FRAMES if cold else 0), timeout)
        return img

    # ---- internals ----------------------------------------------------
    def _want(self):
        self.last_wanted = time.monotonic()
        with self._cond:
            if not (self._thread and self._thread.is_alive()):
                self._thread = threading.Thread(target=self._run, name="p3d-camera", daemon=True)
                self._thread.start()

    def _run(self):
        dev = find_device(self.device)
        if not dev:
            self.error = "no camera found" + (" (set camera_device to the camera number)" if WINDOWS else "")
            return
        if WINDOWS:
            return self._run_win(int(dev.split(":")[1]))
        try:
            fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
        except OSError as e:
            self.error = f"cannot open {dev}: {e.strerror}"
            return
        maps = []
        try:
            fmt = bytearray(208)
            struct.pack_into("<I", fmt, 0, _BUF_T)
            struct.pack_into("<IIII", fmt, 8, self.width, self.height, _FMT_MJPG, 1)  # field none
            fcntl.ioctl(fd, _S_FMT, fmt)
            self.width, self.height, pixfmt = struct.unpack_from("<III", fmt, 8)
            if pixfmt != _FMT_MJPG:
                raise OSError(0, "camera has no MJPEG mode")
            parm = bytearray(204)
            struct.pack_into("<I", parm, 0, _BUF_T)
            struct.pack_into("<II", parm, 12, 1, self.fps)  # timeperframe 1/fps
            try:
                fcntl.ioctl(fd, _S_PARM, parm)
            except OSError:
                pass
            req = bytearray(20)
            struct.pack_into("<III", req, 0, 4, _BUF_T, _MEM_MMAP)
            fcntl.ioctl(fd, _REQBUFS, req)
            for i in range(struct.unpack_from("<I", req, 0)[0]):
                b = self._buf(i)
                fcntl.ioctl(fd, _QUERYBUF, b)
                off, length = struct.unpack_from("<I", b, 64)[0], struct.unpack_from("<I", b, 72)[0]
                maps.append(mmap.mmap(fd, length, mmap.MAP_SHARED, mmap.PROT_READ, offset=off))
                fcntl.ioctl(fd, _QBUF, b)
            fcntl.ioctl(fd, _STREAMON, struct.pack("<I", _BUF_T))
            self.error = ""
            while time.monotonic() - self.last_wanted < IDLE_STOP:
                r, _, _ = select.select([fd], [], [], 2.0)
                if not r:
                    self.error = "camera sent no picture"
                    continue
                b = self._buf(0)
                try:
                    fcntl.ioctl(fd, _DQBUF, b)
                except BlockingIOError:
                    continue
                i, used = struct.unpack_from("<II", b, 0)[0], struct.unpack_from("<I", b, 8)[0]
                data = maps[i][:used]
                fcntl.ioctl(fd, _QBUF, b)
                if used < 1000 or not data.startswith(b"\xff\xd8"):
                    continue  # damaged frame
                with self._cond:
                    self.frame = _fix_jpeg(data)
                    self.seq += 1
                    self._cond.notify_all()
            try:
                fcntl.ioctl(fd, _STREAMOFF, struct.pack("<I", _BUF_T))
            except OSError:
                pass
        except OSError as e:
            self.error = f"camera error: {e.strerror or e}"
        finally:
            for m in maps:
                m.close()
            os.close(fd)

    def _run_win(self, index):
        """DirectShow capture through OpenCV, re-encoded to JPEG (decoded frames, so a little CPU while watched)."""
        cv2 = _cv2()
        cap = cv2.VideoCapture(index, cv2.CAP_DSHOW)
        try:
            if not cap.isOpened():
                self.error = f"cannot open camera {index}"
                return
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            cap.set(cv2.CAP_PROP_FPS, self.fps)
            self.error = ""
            fails = 0
            while time.monotonic() - self.last_wanted < IDLE_STOP:
                ok, img = cap.read()
                if not ok or img is None:
                    fails += 1
                    self.error = "camera sent no picture"
                    if fails > 50:
                        return
                    time.sleep(0.2)
                    continue
                fails = 0
                ok, jpg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 80])
                if not ok:
                    continue
                self.height, self.width = img.shape[:2]
                with self._cond:
                    self.frame = jpg.tobytes()
                    self.seq += 1
                    self._cond.notify_all()
        except Exception as e:
            self.error = f"camera error: {e}"
        finally:
            cap.release()

    @staticmethod
    def _buf(index):
        b = bytearray(88)
        struct.pack_into("<II", b, 0, index, _BUF_T)
        struct.pack_into("<I", b, 60, _MEM_MMAP)
        return b


_cam: Camera | None = None
_cam_lock = threading.Lock()


def get(device: str = "", width: int = 1280, height: int = 720, fps: int = 10) -> Camera:
    global _cam
    with _cam_lock:
        if _cam is None:
            _cam = Camera(device, width, height, fps)
        return _cam


if __name__ == "__main__":  # quick test: python -m p3d.camera out.jpg
    import sys
    cam = get()
    print(cam.status())
    img = cam.snapshot()
    print(cam.status(), len(img or b""))
    if img and len(sys.argv) > 1:
        open(sys.argv[1], "wb").write(img)
