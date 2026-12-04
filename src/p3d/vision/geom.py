"""Bed geometry: 4 clicked corners -> homography (image px -> bed mm), calibration store, bed-map warp.

The bed of a bed-slinger moves in Y. Calibration is done with the bed at a known park Y (p0). A frame taken with
the bed at Y=p sees the same bed point where the calibration image saw the point (x, y - (p - p0)), so one
homography plus a Y shift covers every bed position (flat plate, top surface; tall parts shift by parallax).
Corner order (bed coordinates, not screen): 1 = X0 Y0 (the corner where G-code 0,0 is), 2 = X max Y0, 3 = X max Y max, 4 = X0 Y max.
"""
from __future__ import annotations

import json
import os
import pathlib
import time

from .. import config

MM_PER_PX = 2.0   # resolution of the bed map


def store_dir():
    """Where calibration and reference frames live (never the hub data folder): P3D_CAMERA_DIR or ~/.local/share/p3d/camera."""
    d = pathlib.Path(os.environ["P3D_CAMERA_DIR"]) if os.environ.get("P3D_CAMERA_DIR") else config.XDG_DATA / "p3d/camera"
    return d


def _solve(a, b):
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            raise ValueError("corners are degenerate (three on a line?)")
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c:
                f = m[r][c] / m[c][c]
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    return [m[i][n] / m[i][i] for i in range(n)]


def homography(src, dst):
    """3x3 matrix mapping the 4 src points onto the 4 dst points."""
    a, b = [], []
    for (x, y), (u, v) in zip(src, dst):
        a.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); b.append(u)
        a.append([0, 0, 0, x, y, 1, -v * x, -v * y]); b.append(v)
    h = _solve(a, b)
    return [h[0:3], h[3:6], [h[6], h[7], 1.0]]


def inv3(m):
    (a, b, c), (d, e, f), (g, h, i) = m
    det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)
    if abs(det) < 1e-18:
        raise ValueError("singular matrix")
    r = [[e * i - f * h, c * h - b * i, b * f - c * e],
         [f * g - d * i, a * i - c * g, c * d - a * f],
         [d * h - e * g, b * g - a * h, a * e - b * d]]
    return [[v / det for v in row] for row in r]


def mul3(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def apply(m, x, y):
    w = m[2][0] * x + m[2][1] * y + m[2][2]
    return ((m[0][0] * x + m[0][1] * y + m[0][2]) / w, (m[1][0] * x + m[1][1] * y + m[1][2]) / w)


def bed_dims():
    b = config.get().bed
    return float(b[0]), float(b[1])


def park_y():
    c = config.get()
    v = float(c.raw.get("camera_bed_park_y") or 0)
    return v if v > 0 else float(c.park_y)


# ---- calibration store ----

def cal_file():
    return store_dir() / "calib.json"


def make_calibration(corners, size, park=None):
    """corners: 4 [x, y] pixel points in the order given in the module doc; size: (w, h) of the frame they were tapped on."""
    pts = [[float(x), float(y)] for x, y in corners]
    if len(pts) != 4 or any(not (0 <= x <= size[0] and 0 <= y <= size[1]) for x, y in pts):
        raise ValueError("need 4 corner points inside the picture")
    w, d = bed_dims()
    h = homography(pts, [(0, 0), (w, 0), (w, d), (0, d)])
    return {"corners_px": pts, "size": [int(size[0]), int(size[1])], "bed_mm": [w, d], "park_y": float(park if park else park_y()),
            "H": h, "created": time.strftime("%Y-%m-%dT%H:%M:%S")}


def save_calibration(cal):
    d = store_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = cal_file().with_suffix(".tmp")
    tmp.write_text(json.dumps(cal, indent=1))
    os.replace(tmp, cal_file())
    return cal_file()


def load_calibration():
    try:
        c = json.loads(cal_file().read_text())
        return c if c.get("H") and c.get("size") else None
    except Exception:
        return None


def _scaled(cal, size):
    """H adjusted when the frame has another resolution than the calibration frame."""
    if tuple(size) == tuple(cal["size"]):
        return cal["H"]
    sx, sy = cal["size"][0] / size[0], cal["size"][1] / size[1]
    return mul3(cal["H"], [[sx, 0, 0], [0, sy, 0], [0, 0, 1]])


def img_to_bed(cal, size, x, y, bed_y=None):
    """Pixel of a frame taken with the nozzle at bed_y -> bed mm (x, y)."""
    bx, by = apply(_scaled(cal, size), x, y)
    return bx, by + ((bed_y if bed_y is not None else cal["park_y"]) - cal["park_y"])


def bed_to_img(cal, size, bx, by, bed_y=None):
    """Bed mm -> pixel of a frame taken with the nozzle at bed_y."""
    shift = (bed_y if bed_y is not None else cal["park_y"]) - cal["park_y"]
    return apply(inv3(_scaled(cal, size)), bx, by - shift)


def warp(im, cal, bed_y=None, mm_per_px=MM_PER_PX):
    """Top-down bed map: PIL image of the bed area, mm_per_px per pixel (x right, y down = bed Y up), bed-Y compensated."""
    from PIL import Image
    shift = (bed_y if bed_y is not None else cal["park_y"]) - cal["park_y"]
    w, d = cal["bed_mm"]
    s = mm_per_px
    m = mul3(inv3(_scaled(cal, im.size)), [[s, 0, 0], [0, s, -shift], [0, 0, 1]])
    c = [v / m[2][2] for row in m for v in row]
    return im.transform((int(w / s), int(d / s)), Image.PERSPECTIVE, c[:8], Image.BILINEAR)
