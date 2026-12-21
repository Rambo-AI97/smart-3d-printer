"""Job photos: frames of the print saved next to the job, plus ntfy pings with a photo.

Only the dashboard process (p3d-web) opens the camera. This module fetches frames over HTTP from
the local dashboard (/api/cam.jpg wakes the camera on demand), so the print sender never touches
the device. Everything here fails quietly (one log line): a camera problem must never affect a print.

Layout: <job_dir>/cam/<NNNN>_<tag>.jpg   tags: start, layer0001.., first_layer, end, failed, paused
Keyframes (start, first_layer, end, failed) are kept forever; layer frames older than RETAIN_DAYS
are pruned when a new job starts, except for jobs in the failure library (cam/failure.json) and
the last layer frame of every job.
"""
from __future__ import annotations

import json
import os
import pathlib
import queue
import re
import sys
import threading
import time
import urllib.request

from . import config

RETAIN_DAYS = 14
KEYFRAMES = ("start", "first_layer", "end", "failed")
FILE_RE = re.compile(r"^(\d{4})_([a-z0-9_]+)\.jpg$")
TAG_RE = re.compile(r"[^a-z0-9_]+")
_lock = threading.Lock()
_warned = [False]


def _log(msg):
    """One line per process, then silence (a missing camera would otherwise log every layer)."""
    if not _warned[0]:
        _warned[0] = True
        print(f"[camshots] {msg}", file=sys.stderr)


def enabled():
    return bool(config.get().camera_photos) and not os.environ.get("P3D_NO_CAMERA")


def cam_dir(job_dir):
    return pathlib.Path(job_dir) / "cam"


def clean_tag(tag):
    return TAG_RE.sub("_", str(tag or "manual").lower()).strip("_")[:24] or "manual"


def fetch_frame(timeout=10.0):
    """One JPEG from the local dashboard, or None."""
    url = f"http://127.0.0.1:{int(config.get().web_port)}/api/cam.jpg"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            img = r.read()
    except Exception as e:
        _log(f"no frame ({type(e).__name__}: dashboard or camera unavailable)")
        return None
    if not img.startswith(b"\xff\xd8"):
        _log("dashboard answered with no picture")
        return None
    return img


def _next_index(d):
    n = 0
    for f in d.glob("*.jpg"):
        m = FILE_RE.match(f.name)
        if m:
            n = max(n, int(m.group(1)))
    return n + 1


def save(job_dir, tag, img, also=()):
    """Write img as <NNNN>_<tag>.jpg (and a copy for each tag in also). Returns the first path."""
    d = cam_dir(job_dir)
    with _lock:
        d.mkdir(parents=True, exist_ok=True)
        first = None
        for t in (tag, *also):
            p = d / f"{_next_index(d):04d}_{clean_tag(t)}.jpg"
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_bytes(img)
            tmp.replace(p)
            first = first or p
    return first


def snap(job_dir, tag, also=(), timeout=10.0):
    """Take one photo for the job. Returns its path or None. Never raises."""
    if not enabled() or not job_dir:
        return None
    try:
        img = fetch_frame(timeout)
        return save(job_dir, tag, img, also) if img else None
    except Exception as e:
        _log(f"snap failed: {e}")
        return None


# ---- background worker: layer photos never block G-code streaming ----

_q: queue.Queue = queue.Queue(maxsize=16)
_worker = [None]


def _run():
    while True:
        fn = _q.get()
        try:
            fn()
        except Exception as e:
            _log(f"job failed: {e}")
        finally:
            _q.task_done()


def submit(fn):
    """Run fn() on the photo thread. Dropped (False) when 16 are already waiting."""
    if not enabled():
        return False
    if _worker[0] is None or not _worker[0].is_alive():
        _worker[0] = threading.Thread(target=_run, name="p3d-camshots", daemon=True)
        _worker[0].start()
    try:
        _q.put_nowait(fn)
        return True
    except queue.Full:
        return False


def snap_async(job_dir, tag, also=(), then=None):
    """snap() on the photo thread; then(path) runs afterwards when a photo was taken."""
    def go():
        p = snap(job_dir, tag, also)
        if p and then:
            then(p)
    return submit(go)


def drain(timeout=20.0):
    """Wait (bounded) for queued photos, e.g. before the sender exits."""
    end = time.time() + timeout
    while _q.unfinished_tasks and time.time() < end:
        time.sleep(0.1)


# ---- reading ----

def frames(job_dir):
    """[{file, tag, layer, time}] in shooting order."""
    out = []
    d = cam_dir(job_dir)
    for f in sorted(d.glob("*.jpg")) if d.is_dir() else []:
        m = FILE_RE.match(f.name)
        if not m:
            continue
        tag = m.group(2)
        lm = re.fullmatch(r"layer(\d+)", tag)
        out.append({"file": f.name, "tag": tag, "layer": int(lm.group(1)) if lm else None,
                    "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(f.stat().st_mtime))})
    return out


def count(job_dir):
    d = cam_dir(job_dir)
    return sum(1 for f in d.glob("*.jpg") if FILE_RE.match(f.name)) if d.is_dir() else 0


def find(job_dir, name):
    """Path for a frame file name, or for an alias: a tag (end, failed, start, first_layer), 'result' (end, else failed)
    or 'latest'. Only names matching the frame pattern or an alias resolve, so no path can escape cam/."""
    d = cam_dir(job_dir)
    name = re.sub(r"\.jpg$", "", name or "")
    if FILE_RE.match(name + ".jpg"):
        p = d / (name + ".jpg")
        return p if p.is_file() else None
    fr = frames(job_dir)
    if name == "latest":
        pick = fr[-1:] if fr else []
    else:
        want = ("end", "failed") if name == "result" else (name,)
        pick = [f for t in want for f in fr if f["tag"] == t][:1]
    return d / pick[0]["file"] if pick else None


def keyframes(job_dir):
    return [f for f in frames(job_dir) if f["tag"] in KEYFRAMES]


# ---- retention + failure library ----

def failure_file(job_dir):
    return cam_dir(job_dir) / "failure.json"


def mark_failure(job_dir, status="failed", reason="", tags=()):
    """Put the job in the failure library: all its frames stay, plus a sidecar naming the key photos."""
    try:
        d = cam_dir(job_dir)
        if not d.is_dir():
            return None
        f = failure_file(job_dir)
        try:
            cur = json.loads(f.read_text())
        except Exception:
            cur = {}
        cur.update(status=status or cur.get("status", ""), updated=time.strftime("%Y-%m-%dT%H:%M:%S"))
        if reason:
            cur["reason"] = str(reason)[:300]
        if tags:
            cur["tags"] = sorted(set(cur.get("tags", [])) | set(tags))
        fr = frames(job_dir)
        cur["photos"] = [f"cam/{x['file']}" for x in fr if x["tag"] in KEYFRAMES]
        lay = [x for x in fr if x["layer"] is not None]
        if lay:
            cur["last_layer"] = f"cam/{lay[-1]['file']}"
        f.write_text(json.dumps(cur, indent=1))
        return f
    except Exception as e:
        _log(f"mark_failure: {e}")
        return None


def prune(jobs_dir=None, days=RETAIN_DAYS, now=None):
    """Delete layer frames older than `days`. Keyframes, failure-library jobs and each job's last layer frame stay."""
    jobs = pathlib.Path(jobs_dir) if jobs_dir else config.get().jobs
    cutoff = (now or time.time()) - days * 86400
    n = 0
    try:
        dirs = [d for d in jobs.glob("*/cam") if d.is_dir()]
    except OSError:
        return 0
    for d in dirs:
        if (d / "failure.json").exists():
            continue
        lay = sorted(f for f in d.glob("*.jpg") if (m := FILE_RE.match(f.name)) and re.fullmatch(r"layer\d+", m.group(2)))
        for f in lay[:-1]:
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
                    n += 1
            except OSError:
                pass
    return n


# ---- pings with a photo ----

def _base():
    return config.web_base()


def ping_first_layer(photo, name, job_id):
    c = config.get()
    if not c.camera_ping_first_layer:
        return False
    return config.notify("Hephaestus: First layer done - looks right?", f"{name}: layer 1 is down. Pause if it does not look right.",
                         "camera", actions=f"http, Pause, {_base()}/api/pause, method=POST", attach=photo)


def done_ping(photo, name, job_id, mins):
    """Plate-ready ping. Returns True when sent (the caller then skips the plain 'Print done' message)."""
    if not photo or not config.get().camera_ping_done:
        return False
    return config.notify("Hephaestus: Plate ready to clear", f"{name}: {mins} min. Rate it when you have looked.",
                         "white_check_mark", actions=f"view, Rate, {_base()}/?tab=ph&job={job_id}", urgent=True,
                         quip_event="print_done", attach=photo)


def failed_ping(photo, name, reason):
    if not photo or not config.get().camera_ping_done:
        return False
    return config.notify("Hephaestus: Print FAILED", f"{name}: {reason}", "warning", urgent=True,
                         quip_event="print_failed", attach=photo)


def watch_ping(photo, name, layer, why, pausing=False):
    """Failure-watch alert (camera_watch = alert | pause only; shadow mode never pings)."""
    msg = f"{name}: layer {layer}. {why}." + (" The print pauses at the next layer change." if pausing else " Look at the photo.")
    return config.notify("Hephaestus: Possible print failure", msg, "warning", urgent=True, attach=photo,
                         actions=f"http, Pause, {_base()}/api/pause, method=POST; http, Cancel, {_base()}/api/cancel, method=POST")


def dark_ping(photo, name, layer):
    """The failure watch cannot see the bed (dark room). Once per job, camera_watch = alert | pause only."""
    return config.notify("Hephaestus: Camera can't see the print", f"{name}: layer {layer}. The camera picture is too dark "
                         "for the failure watch. Turn a light on near the printer.", "camera", attach=photo)
