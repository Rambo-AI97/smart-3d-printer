"""Small numpy/Pillow image helpers shared by bedclear and watch (no scipy, no OpenCV)."""
from __future__ import annotations

from collections import deque

from . import numpy_mod


def arr(im):
    """PIL RGB -> float32 array (h, w, 3)."""
    np = numpy_mod()
    return np.asarray(im, dtype=np.float32)


def luma(a):
    return a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114


def coverage(cal, size, bed_y, mm_per_px):
    """Bool map of bed-map pixels that really come from inside the frame (the warp fills the rest with black)."""
    from PIL import Image
    from . import geom
    np = numpy_mod()
    white = Image.new("L", tuple(size), 255)
    return np.asarray(geom.warp(white.convert("RGB"), cal, bed_y, mm_per_px))[..., 0] > 250


def border(shape, px):
    np = numpy_mod()
    m = np.zeros(shape, bool)
    m[px:-px, px:-px] = True
    return m


def fit_gain(ref, cur, valid, iters=3):
    """Per channel cur ~ a * ref + b over valid pixels (trimmed least squares, so objects do not bend the fit).
    Returns the predicted frame and the per-channel gain list. Illumination changes become (a, b), not blobs."""
    np = numpy_mod()
    out = np.empty_like(ref)
    gains = []
    for c in range(ref.shape[2]):
        r, x = ref[..., c][valid], cur[..., c][valid]
        keep = np.ones(r.shape, bool)
        a, b = 1.0, 0.0
        for _ in range(iters):
            if keep.sum() < 50:
                break
            rr, xx = r[keep], x[keep]
            vr = rr.var()
            a = float(((rr - rr.mean()) * (xx - xx.mean())).mean() / vr) if vr > 1e-3 else 1.0
            a = min(max(a, 0.3), 3.0)
            b = float(xx.mean() - a * rr.mean())
            res = x - (a * r + b)
            sd = 1.4826 * float(np.median(np.abs(res[keep] - np.median(res[keep])))) + 1e-3
            keep = np.abs(res) < 2.5 * max(sd, 2.0)
        out[..., c] = a * ref[..., c] + b
        gains.append(round(a, 3))
    return out, gains


def mad_sigma(x):
    np = numpy_mod()
    if x.size == 0:
        return 0.0
    return 1.4826 * float(np.median(np.abs(x - np.median(x))))


def grad_mag(l):
    np = numpy_mod()
    gy, gx = np.gradient(l)
    return np.hypot(gx, gy)


def open_mask(mask, size=3):
    """Binary opening (erode then dilate) with PIL rank filters: removes speckle thinner than `size` px."""
    from PIL import Image, ImageFilter
    np = numpy_mod()
    im = Image.fromarray((mask * 255).astype("uint8"))
    im = im.filter(ImageFilter.MinFilter(size)).filter(ImageFilter.MaxFilter(size))
    return np.asarray(im) > 127


def dilate(mask, px):
    from PIL import Image, ImageFilter
    np = numpy_mod()
    if px < 1:
        return mask
    im = Image.fromarray((mask * 255).astype("uint8"))
    k = 2 * int(px) + 1
    return np.asarray(im.filter(ImageFilter.MaxFilter(k if k % 2 else k + 1))) > 127


def components(mask, mm_per_px, min_mm2=0.0):
    """Connected blobs (4-neighbour) of a bool map -> [{x_mm, y_mm, area_mm2, bbox_mm: [x0,y0,x1,y1]}] biggest first."""
    np = numpy_mod()
    h, w = mask.shape
    seen = np.zeros_like(mask, bool)
    out = []
    ys, xs = np.nonzero(mask)
    for y0, x0 in zip(ys.tolist(), xs.tolist()):
        if seen[y0, x0]:
            continue
        q = deque([(y0, x0)])
        seen[y0, x0] = True
        n = sx = sy = 0
        bx0 = bx1 = x0
        by0 = by1 = y0
        while q:
            y, x = q.popleft()
            n += 1; sx += x; sy += y
            bx0, bx1, by0, by1 = min(bx0, x), max(bx1, x), min(by0, y), max(by1, y)
            for ny, nx in ((y - 1, x), (y + 1, x), (y, x - 1), (y, x + 1)):
                if 0 <= ny < h and 0 <= nx < w and mask[ny, nx] and not seen[ny, nx]:
                    seen[ny, nx] = True
                    q.append((ny, nx))
        area = n * mm_per_px * mm_per_px
        if area >= min_mm2:
            s = mm_per_px
            out.append({"x_mm": round((sx / n + .5) * s, 1), "y_mm": round((sy / n + .5) * s, 1), "area_mm2": round(area, 1),
                        "bbox_mm": [round(bx0 * s, 1), round(by0 * s, 1), round((bx1 + 1) * s, 1), round((by1 + 1) * s, 1)]})
    out.sort(key=lambda b: -b["area_mm2"])
    return out
