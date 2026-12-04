"""Synthetic printer-bed frames for tests and `scripts/vision_bench.py --synthetic`: a textured plate seen in perspective,
objects, spaghetti, a part that moves. Everything lives in bed mm, so the bed's Y position (the bed moves in Y) is exact."""
from __future__ import annotations

import math
import random

from . import encode, geom, numpy_mod

W, H = 1280, 720
CORNERS = [(330, 600), (950, 612), (900, 150), (380, 140)]   # image px of bed X0Y0, XmaxY0, XmaxYmax, X0Ymax
BED = (220.0, 220.0)


def calibration(park=220.0):
    return geom.make_calibration(CORNERS, (W, H), park)


def render(objects=(), bed_y=220.0, park=220.0, gain=1.0, offset=0.0, seed=0, noise=2.0, lines=(), size=(W, H), bed=BED):
    """JPEG bytes. objects: [(kind, x0, y0, x1, y1, (r, g, b))] kind rect|ellipse in bed mm; lines: [(x0, y0, x1, y1, width_mm, rgb)]."""
    np = numpy_mod()
    from PIL import Image
    h = geom.homography(CORNERS, [(0, 0), (bed[0], 0), (bed[0], bed[1]), (0, bed[1])])
    ys, xs = np.mgrid[0:size[1], 0:size[0]].astype("float64")
    xs, ys = xs * W / size[0], ys * H / size[1]
    den = h[2][0] * xs + h[2][1] * ys + 1.0
    bx = (h[0][0] * xs + h[0][1] * ys + h[0][2]) / den
    by = (h[1][0] * xs + h[1][1] * ys + h[1][2]) / den + (bed_y - park)    # the bed moved: same pixel, other bed point
    on = (bx >= 0) & (bx <= bed[0]) & (by >= 0) & (by <= bed[1])
    tex = 140 + 10 * np.sin(bx / 11.0) * np.sin(by / 8.0) + 6 * np.sin((bx + 2 * by) / 5.0)
    cell = np.floor(bx / 4) * 12.9898 + np.floor(by / 4) * 78.233
    tex += 9 * (np.modf(np.sin(cell) * 43758.5453)[0] - 0.5)
    img = np.empty(ys.shape + (3,), "float64")
    img[...] = tex[..., None] * np.array([1.0, 0.98, 0.93])           # warm plate
    wall = 55 + 8 * np.sin(xs / 37.0)
    img[~on] = wall[~on][:, None] * np.array([0.9, 0.95, 1.0])
    for kind, x0, y0, x1, y1, rgb in objects:
        if kind == "ellipse":
            m = ((bx - (x0 + x1) / 2) / ((x1 - x0) / 2)) ** 2 + ((by - (y0 + y1) / 2) / ((y1 - y0) / 2)) ** 2 <= 1
        else:
            m = (bx >= x0) & (bx <= x1) & (by >= y0) & (by <= y1)
        shade = 1 + 0.08 * np.sin(bx / 3.0)
        img[m & on] = (np.array(rgb, "float64") * shade[m & on][:, None])
    for x0, y0, x1, y1, wmm, rgb in lines:
        dx, dy = x1 - x0, y1 - y0
        ln = max(math.hypot(dx, dy), 1e-6)
        t = np.clip(((bx - x0) * dx + (by - y0) * dy) / ln ** 2, 0, 1)
        d = np.hypot(bx - (x0 + t * dx), by - (y0 + t * dy))
        img[(d <= wmm / 2) & on] = rgb
    rng = np.random.default_rng(seed)
    img = img * gain + offset + rng.normal(0, noise, img.shape)
    return encode(Image.fromarray(np.clip(img, 0, 255).astype("uint8")), 92)


def spaghetti(n, seed=1, centre=(110, 110), reach=70, rgb=(40, 60, 150)):
    """n random thin strands around the part, in bed mm."""
    r = random.Random(seed)
    out = []
    for _ in range(n):
        a = r.uniform(0, 2 * math.pi)
        x0, y0 = centre[0] + r.uniform(-20, 20), centre[1] + r.uniform(-20, 20)
        out.append((x0, y0, x0 + math.cos(a) * r.uniform(30, reach), y0 + math.sin(a) * r.uniform(30, reach), 3.0, rgb))
    return out


def part_gcode(layers, box=(90, 90, 130, 130), z0=0.2, dz=0.2):
    """Raw G-code lines of a square part (perimeter + a few infill passes per layer) with Orca-style layer markers."""
    x0, y0, x1, y1 = box
    lines = ["G90", "M83", "G1 X5 Y5 F3000", "G1 X5 Y10 E3 F1500"]   # prime line (layer 0)
    for n in range(1, layers + 1):
        lines += [";LAYER_CHANGE", f";Z:{z0 + dz * (n - 1):.2f}", f"G1 Z{z0 + dz * (n - 1):.2f} F600", f"G1 X{x0} Y{y0} F6000",
                  f"G1 X{x1} Y{y0} E2 F1800", f"G1 X{x1} Y{y1} E2", f"G1 X{x0} Y{y1} E2", f"G1 X{x0} Y{y0} E2"]
        for k in range(1, 8):
            yy = y0 + (y1 - y0) * k / 8
            lines += [f"G1 X{x0} Y{yy} F6000", f"G1 X{x1} Y{yy} E1 F1800"]
    return lines
