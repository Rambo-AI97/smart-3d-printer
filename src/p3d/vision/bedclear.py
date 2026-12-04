"""P3 bed-clear check: is the plate empty? Compare the bed (warped top-down by the 4-corner calibration) to a saved empty-bed frame.

Result: {clear: True|False|None, score, blobs: [{x_mm, y_mm, area_mm2, bbox_mm}], frame, model_opinion, ...}.
clear=None means "can't tell" (not calibrated, no numpy, too dark, no frame): callers treat it as unknown, never as clear.
An explicit "print" or Start anyway from the owner never goes through this check.
"""
from __future__ import annotations

import json
import os
import time

from .. import config
from . import ask, decode, encode, geom, imgmath, numpy_mod

BORDER_MM = 4.0       # plate rim: calibration error shows up here
MIN_DARK = 22.0       # mean grey level below which the picture is unusable
NOISE_MM2 = 30.0      # blobs below this are not even listed


def min_blob_mm2():
    return float(config.get().raw.get("camera_blob_min_mm2") or 100)


def disabled():
    return bool(os.environ.get("P3D_NO_CAMERA"))


def empty_file():
    return geom.store_dir() / "empty.jpg"


def last_file():
    return geom.store_dir() / "last_bedcheck.jpg"


def status():
    """Small dict for the dashboard: calibration, reference, last result."""
    cal = geom.load_calibration()
    last = {}
    try:
        last = json.loads((geom.store_dir() / "last_bedcheck.json").read_text())
    except Exception:
        pass
    return {"numpy": numpy_mod() is not None, "calibrated": bool(cal), "empty": empty_file().exists(), "park_y": cal["park_y"] if cal else geom.park_y(),
            "corners": cal["corners_px"] if cal else [], "size": cal["size"] if cal else [], "last": last}


# ---- calibration ----

def calibrate(jpeg, corners, empty=True, park=None):
    """Store the homography from 4 tapped corners on this frame. empty=True also keeps the frame as the empty-bed reference
    (otherwise an old reference is dropped: the view probably changed)."""
    im = decode(jpeg)
    if im is None:
        raise ValueError("no usable picture")
    cal = geom.make_calibration(corners, im.size, park)
    geom.save_calibration(cal)
    if empty:
        save_empty(jpeg, im)
    else:
        empty_file().unlink(missing_ok=True)
    return cal


def save_empty(jpeg, im=None):
    if not geom.load_calibration():
        raise ValueError("calibrate the 4 bed corners first")
    d = geom.store_dir()
    d.mkdir(parents=True, exist_ok=True)
    tmp = empty_file().with_suffix(".tmp")
    tmp.write_bytes(jpeg)
    os.replace(tmp, empty_file())
    return empty_file()


# ---- the check ----

def _unknown(why, **kw):
    return {"clear": None, "score": None, "blobs": [], "frame": None, "model_opinion": None, "reason": why, "note": why, **kw}


def analyse(ref_jpeg, cur_jpeg, cal, bed_y=None, ref_y=None, mm=geom.MM_PER_PX):
    """Pure numeric part: (blobs, score, info) or (None, None, {"reason": why}). No files, no network."""
    np = numpy_mod()
    if np is None:
        return None, None, {"reason": "numpy is not installed"}
    ref_im, cur_im = decode(ref_jpeg), decode(cur_jpeg)
    if ref_im is None or cur_im is None:
        return None, None, {"reason": "no usable picture"}
    a_ref = imgmath.arr(geom.warp(ref_im, cal, ref_y, mm))
    a_cur = imgmath.arr(geom.warp(cur_im, cal, bed_y, mm))
    valid = imgmath.border(a_cur.shape[:2], max(1, round(BORDER_MM / mm)))
    valid &= imgmath.coverage(cal, cur_im.size, bed_y, mm) & imgmath.coverage(cal, ref_im.size, ref_y, mm)
    if valid.sum() < 0.3 * valid.size:
        return None, None, {"reason": "the bed is mostly outside the picture: recalibrate"}
    lum = float(imgmath.luma(a_cur)[valid].mean())
    if lum < MIN_DARK:
        return None, None, {"reason": f"picture too dark (grey {lum:.0f}): turn the light on", "luma": round(lum, 1)}
    if float(imgmath.luma(a_cur)[valid].std()) < 2.0:
        return None, None, {"reason": "picture has no detail (lens covered?)", "luma": round(lum, 1)}
    pred, gains = imgmath.fit_gain(a_ref, a_cur, valid)
    res = np.abs(a_cur - pred).max(axis=2)
    sig = imgmath.mad_sigma(res[valid])
    thr = max(16.0, 4.5 * sig)
    # edges: an object of the same brightness as the plate still shows its outline
    gref, gcur = imgmath.grad_mag(imgmath.luma(pred)), imgmath.grad_mag(imgmath.luma(a_cur))
    eres = np.abs(gcur - gref)
    ethr = max(10.0, 5.0 * imgmath.mad_sigma(eres[valid]))
    mask = ((res > thr) | (eres > ethr)) & valid
    mask = imgmath.open_mask(mask, 3)
    blobs = imgmath.components(mask, mm, NOISE_MM2)
    score = round(float(mask.sum()) / float(valid.sum()), 4)
    return blobs, score, {"luma": round(lum, 1), "gain": gains, "thr": round(thr, 1), "sigma": round(sig, 2)}


def annotate(jpeg, cal, blobs, bed_y=None):
    """The frame with the bed outline (white) and each blob box (red) drawn on it. Returns JPEG bytes."""
    from PIL import ImageDraw
    im = decode(jpeg)
    dr = ImageDraw.Draw(im)
    w, d = cal["bed_mm"]

    def poly(x0, y0, x1, y1, color, width):
        pts = [geom.bed_to_img(cal, im.size, x, y, bed_y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
        dr.line(pts + [pts[0]], fill=color, width=width)
    poly(0, 0, w, d, (255, 255, 255), 2)
    for b in blobs:
        poly(*b["bbox_mm"], (255, 40, 40), 3)
    return encode(im)


def check(jpeg=None, bed_y=None, use_model=True, save=True):
    """The bed-clear check. jpeg=None fetches a frame from the dashboard. bed_y = nozzle Y when the frame was taken,
    None = unknown (the bed is assumed to be at the calibration park position and the result says so)."""
    from .. import camshots
    cal = geom.load_calibration()
    if disabled():
        return _unknown("camera checks are off")
    if cal is None:
        return _unknown("bed not calibrated (p3d cam calib)", calibrated=False)
    if numpy_mod() is None:
        return _unknown("numpy is not installed (pip install numpy)")
    if not empty_file().exists():
        return _unknown("no empty-bed reference saved (p3d cam empty)", calibrated=True)
    jpeg = jpeg or camshots.fetch_frame()
    if not jpeg:
        return _unknown("no camera picture", calibrated=True)
    try:
        blobs, score, info = analyse(empty_file().read_bytes(), jpeg, cal, bed_y)
    except Exception as e:
        return _unknown(f"check failed ({type(e).__name__})", calibrated=True)
    if blobs is None:
        res = _unknown(info["reason"], calibrated=True)
    else:
        mn = min_blob_mm2()
        big = [b for b in blobs if b["area_mm2"] >= mn]
        res = {"clear": not big, "score": score, "blobs": blobs, "frame": None, "model_opinion": None, "reason": "", "calibrated": True, **info}
        if big:
            res["reason"] = f"{len(big)} object(s) on the bed, biggest {big[0]['area_mm2']:.0f} mm2"
        # tie-breaker: only small, borderline blobs can be upgraded to "not clear" by the model, never the other way round
        if use_model and blobs and ask.model_name():
            ans = ask.bed_objects(jpeg)
            res["model_opinion"] = ans
            if ans:
                if ans.get("objects") is True and not big:
                    res["clear"], res["reason"], res["tiebreak"] = False, "small mark on the bed and the model sees an object", "model"
                ask.log("bedclear", {"blobs": len(blobs), "biggest": blobs[0]["area_mm2"], "score": score}, ans, res["clear"])
        if res["clear"] is not False:
            res["note"] = "bed looks clear" + ("" if bed_y is not None else " (checked where the bed stood; assumed parked)")
        else:
            res["note"] = res["reason"]
    res["bed_y"] = bed_y
    res["bed_y_known"] = bed_y is not None
    res["time"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    if save and res.get("calibrated"):
        try:
            res["frame"] = str(last_file())
            last_file().write_bytes(annotate(jpeg, cal, res["blobs"], bed_y))
            (geom.store_dir() / "last_bedcheck.json").write_text(json.dumps({k: v for k, v in res.items() if k != "model_opinion"} | {"model": (res["model_opinion"] or {}).get("objects")}))
        except Exception:
            res["frame"] = None
    return res


def pre_start(bed_ok=False):
    """For queue next / autopilot / Start next. Returns (result|None, note). Raises BedNotClear only when the plate is not clear
    and bed_ok (Start anyway) is false. Not calibrated or off -> (None, "")."""
    from ..runner import BedNotClear
    if disabled() or not geom.load_calibration() or not empty_file().exists():
        return None, ""
    r = check()
    if r["clear"] is False and not bed_ok:
        raise BedNotClear("Bed not clear: " + r["reason"] + ". Look at the photo, or Start anyway.", r)
    if r["clear"] is None:
        return r, f"bed check unknown ({r['reason']}): started anyway"
    if r["clear"] is False:
        return r, "bed not clear, started anyway on request"
    return r, ""
