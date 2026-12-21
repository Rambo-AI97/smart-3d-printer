"""P4 failure watch: one verdict (ok | suspect | fail | unknown) per layer-change frame. SHADOW MODE by default: verdicts go to
<job_dir>/cam/watch.jsonl and nothing else happens. camera_watch = shadow | alert | pause | off.

Checks (numbers lead; the model only gets a say on suspect/fail frames and is logged):
 1. outside the expected footprint: the G-code extents printed so far, projected through the bed calibration, are masked;
    change vs the first frame OUTSIDE that mask that keeps growing = spaghetti / detached candidate.
 2. part gone / moved: the printed area should look unlike the empty bed (presence) and like the previous frame (correlation).
 3. frame-to-frame change score (spikes).
Every frame is warped to a bed-Y-compensated top-down map first (the bed moves in Y). Without a Y position or a calibration only
check 3 runs, on the plain picture. Everything is swallowed: a vision error costs one log line, never the print.
"""
from __future__ import annotations

import csv
import json
import math
import pathlib
import sys
import time

from .. import config, gcode
from . import ask, decode, geom, imgmath, numpy_mod

MODES = ("shadow", "alert", "pause", "off")
MM = 1.0                  # bed-map resolution of the watch (thin strands need finer cells than the bed check)
SPECKLE_MM2 = 40.0        # outside blobs smaller than this are ignored
STRAY_MM2 = 400.0         # outside area that is worth a point
BIG_MM2 = 1500.0
DARK_RUN = 3              # this many dark frames in a row -> one "camera can't see" ping per job (alert/pause mode)
_warned = [False]


def _log(msg):
    if not _warned[0]:
        _warned[0] = True
        print(f"[watch] {msg}", file=sys.stderr)


def mode():
    v = str(config.get().raw.get("camera_watch") or "shadow").lower()
    return v if v in MODES else "shadow"


def watch_file(job_dir):
    return pathlib.Path(job_dir) / "cam" / "watch.jsonl"


def read_rows(job_dir):
    out = []
    try:
        for ln in watch_file(job_dir).read_text().splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    except OSError:
        pass
    return out


class Plan:
    """Expected footprint per layer, rasterised on the bed-map grid (mm_per_px cells, x right, y down = bed Y up)."""

    def __init__(self, cmds, layer_at, layer_z=None, mm=MM):
        np = numpy_mod()
        w, d = geom.bed_dims()
        self.shape = (int(d / mm), int(w / mm))
        self.mm, self.z = mm, dict(layer_z or {})
        self.layers = {}
        t = gcode.Tracker()
        for i, c in enumerate(cmds):
            px, py = t.x, t.y
            if not t.feed(c):
                continue
            layer = layer_at[i]
            if layer < 1 or t.x is None:
                continue
            m = self.layers.get(layer)
            if m is None:
                m = self.layers[layer] = np.zeros(self.shape, bool)
            x0, y0 = (t.x, t.y) if px is None or py is None else (px, py)
            n = int(max(abs(t.x - x0), abs(t.y - y0)) / (mm / 2)) + 1
            for k in range(n + 1):
                f = k / n
                ix, iy = int((x0 + (t.x - x0) * f) / mm), int((y0 + (t.y - y0) * f) / mm)
                if 0 <= iy < self.shape[0] and 0 <= ix < self.shape[1]:
                    m[iy, ix] = True
        self._cum = (0, np.zeros(self.shape, bool))

    def upto(self, layer):
        """Cells extruded in layers 1..layer."""
        np = numpy_mod()
        n, m = self._cum
        if layer < n:
            n, m = 0, np.zeros(self.shape, bool)
        m = m.copy()
        for l in range(n + 1, layer + 1):
            if l in self.layers:
                m |= self.layers[l]
        self._cum = (layer, m)
        return m

    def solid(self, layer):
        """The part so far as a filled area: the toolpath raster closed over infill gaps (6 mm)."""
        m = self.upto(layer)
        k = math.ceil(3.0 / self.mm)
        return ~imgmath.dilate(~imgmath.dilate(m, k), k)

    def expected(self, layer, margin_mm=6.0):
        """Mask of the part so far grown by a margin that rises with height (tall parts lean in the picture)."""
        z = self.z.get(layer) or 0.0
        return imgmath.dilate(self.upto(layer), math.ceil((margin_mm + 0.5 * z) / self.mm))


def _ncc(a, b):
    np = numpy_mod()
    a, b = a - a.mean(), b - b.mean()
    den = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum() / den) if den > 1e-6 else 1.0


class Watcher:
    def __init__(self, job_dir, cmds, layer_at, layer_z=None, name="", job_id=""):
        self.job_dir, self.name, self.job_id = str(job_dir), name, job_id
        self._src = (cmds, layer_at, layer_z)
        self.plan = None
        self.base = self.prev = None
        self.out_hist, self.changes = [], []
        self.peak_presence = 0.0
        self.grow_run = self.gone_run = 0
        self.alerted = False
        self.dark_run, self.dark_pinged = 0, False
        self.empty = None
        self.cal = geom.load_calibration() if not self.gantry() else None

    @staticmethod
    def gantry():
        return str(config.get().raw.get("camera_mount") or "frame").lower() == "gantry"

    def _plan(self):
        if self.plan is None:
            self.plan = Plan(*self._src)
        return self.plan

    def _empty_map(self):
        if self.empty is None:
            from . import bedclear
            f = bedclear.empty_file()
            im = decode(f.read_bytes()) if f.exists() else None
            self.empty = imgmath.arr(geom.warp(im, self.cal, None, MM)) if im is not None else False
        return self.empty

    # ---- the numbers ----

    def step(self, jpeg, layer, bed_y):
        """One frame -> verdict row. Pure given its history (no files written, no model, no pings)."""
        np = numpy_mod()
        row = {"layer": layer, "bed_y": bed_y, "verdict": "unknown", "reasons": [], "scores": {}, "geometry": False}
        im = decode(jpeg) if np is not None else None
        if im is None:
            row["reasons"] = ["no numpy or no usable picture"]
            return row
        geo = bool(self.cal) and bed_y is not None
        row["geometry"] = geo
        if geo:
            cur = imgmath.arr(geom.warp(im, self.cal, bed_y, MM))
            valid = imgmath.border(cur.shape[:2], 4) & imgmath.coverage(self.cal, im.size, bed_y, MM)
        else:
            cur = imgmath.arr(im.resize((160, 90)))
            valid = np.ones(cur.shape[:2], bool)
        lum = imgmath.luma(cur)
        if valid.sum() < 100 or float(lum[valid].mean()) < 20:
            row["reasons"] = ["picture too dark or bed outside the picture"]
            return row
        points, reasons, sc = 0, [], row["scores"]
        # 3. frame-to-frame change
        if self.prev is not None and self.prev[0].shape == cur.shape and (geo == self.prev[2]):
            pred, _ = imgmath.fit_gain(self.prev[0], cur, valid & self.prev[1])
            ch = float(np.abs(cur - pred).mean(axis=2)[valid & self.prev[1]].mean())
            sc["change"] = round(ch, 2)
            med = float(np.median(self.changes[-5:])) if self.changes else 0.0
            if len(self.changes) >= 3 and ch > max(6.0, 3.0 * med):
                points += 1
                reasons.append(f"change spike ({ch:.1f} vs usual {med:.1f})")
            self.changes.append(ch)
        if geo:
            points += self._geometry(cur, valid, layer, sc, reasons)
            if self.base is None:
                self.base = (cur, valid)
        prev_geo = (cur, valid, geo)
        row["verdict"] = "fail" if points >= 3 else "suspect" if points >= 1 else "ok"
        row["reasons"] = reasons
        row["points"] = points
        self.prev = prev_geo
        return row

    def _geometry(self, cur, valid, layer, sc, reasons):
        np = numpy_mod()
        pts = 0
        if self.base is None:
            return 0
        base, bvalid = self.base
        v = valid & bvalid
        pred, _ = imgmath.fit_gain(base, cur, v)
        res = np.abs(cur - pred).max(axis=2)
        thr = max(16.0, 4.5 * imgmath.mad_sigma(res[v]))
        diff = imgmath.dilate((res > thr) & v, 1)
        plan = self._plan()
        outside = diff & ~plan.expected(layer)
        blobs = [b for b in imgmath.components(outside, MM, SPECKLE_MM2)]
        area = round(sum(b["area_mm2"] for b in blobs), 1)
        sc["outside_mm2"] = area
        sc["outside_blobs"] = len(blobs)
        self.out_hist.append(area)
        h = self.out_hist
        grow = (len(h) >= 3 and h[-1] > h[-2] > h[-3] and h[-1] >= STRAY_MM2 or area >= BIG_MM2 and len(h) >= 2 and h[-1] > h[-2]) and layer >= 3
        if grow or (self.grow_run and area >= STRAY_MM2 and area >= 0.9 * h[-2]):   # a plateau after growth is still growth
            self.grow_run += 1
            pts += 2 + (1 if self.grow_run >= 3 else 0)
            reasons.append(f"new material outside the part, growing ({area:.0f} mm2)")
        else:
            self.grow_run = 0
            if area >= STRAY_MM2 and layer >= 3:
                pts += 1
                reasons.append(f"something outside the part ({area:.0f} mm2)")
        solid = plan.solid(layer)
        core = ~imgmath.dilate(~solid, math.ceil(2.0 / MM)) & valid   # erosion = dilate of the complement
        if layer >= 3 and core.sum() * MM * MM >= 150:
            e = self._empty_map()
            if e is not False:
                p2, _ = imgmath.fit_gain(e, cur, valid)
                pres = float((np.abs(cur - p2).max(axis=2)[core] > thr).mean())
                sc["presence"] = round(pres, 2)
                if pres >= 0.5:
                    self.peak_presence = max(self.peak_presence, pres)
                    self.gone_run = 0
                elif layer >= 4 and self.peak_presence >= 0.5 and pres < 0.25:
                    self.gone_run += 1
                    pts += 2 + (1 if self.gone_run >= 2 else 0)
                    reasons.append(f"the part looks gone (presence {pres:.2f}, was {self.peak_presence:.2f})")
            if self.prev is not None and self.prev[2] and self.prev[0].shape == cur.shape:
                # drift: the part's outline band should look like the last frame (the bed was Y-compensated)
                band = imgmath.dilate(solid, math.ceil(4.0 / MM)) & ~core & valid & self.prev[1]
                if band.sum() * MM * MM >= 150:
                    pp, _ = imgmath.fit_gain(self.prev[0], cur, valid & self.prev[1])
                    dr = float((np.abs(cur - pp).max(axis=2)[band] > thr).mean())
                    sc["drift"] = round(dr, 2)
                    if dr >= 0.5:
                        pts += 2
                        reasons.append(f"the part's outline changed a lot since the last frame ({dr:.0%})")
                    elif dr >= 0.25:
                        pts += 1
                        reasons.append(f"the part's outline moved a little ({dr:.0%})")
        return pts

    # ---- a frame from the sender ----

    def on_frame(self, path, layer, bed_y):
        """Called on the camshots thread after a layer photo was saved. Writes watch.jsonl; in alert/pause mode may ping or pause."""
        m = mode()
        if m == "off":
            return None
        try:
            jpeg = pathlib.Path(path).read_bytes()
            row = self.step(jpeg, layer, bed_y)
            row.update(frame=pathlib.Path(path).name, time=time.strftime("%Y-%m-%dT%H:%M:%S"), mode=m)
            if row["verdict"] in ("suspect", "fail") and ask.model_name():
                ans = ask.failure(jpeg)
                row["model"] = ans
                ask.log("watch", {"job": self.job_id, "layer": layer, "points": row.get("points")}, ans, row["verdict"])
            with open(watch_file(self.job_dir), "a") as f:
                f.write(json.dumps(row) + "\n")
            dark = any("too dark" in r for r in row["reasons"])
            self.dark_run = self.dark_run + 1 if dark else 0
            if m in ("alert", "pause") and self.dark_run >= DARK_RUN and not self.dark_pinged:
                # 2026-12-14 hook v3: every frame was black in a dark room, so the watch could not see the failure
                self.dark_pinged = True
                from .. import camshots
                camshots.dark_ping(path, self.name, layer)
            if m in ("alert", "pause") and row["verdict"] == "fail" and not self.alerted:
                self.alerted = True
                self._act(m, path, row)
            return row
        except Exception as e:
            _log(f"{type(e).__name__}: {e}")
            return None

    def _act(self, m, path, row):
        from .. import camshots, pause
        why = "; ".join(row["reasons"]) or "failure suspected"
        camshots.watch_ping(path, self.name, row["layer"], why, pausing=(m == "pause"))
        if m == "pause":
            pause.request_pause()


# ---- report: verdicts vs how the print really went ----

def _log_rows():
    try:
        return list(csv.DictReader(open(config.get().data / "print_log.csv", newline="")))
    except OSError:
        return []


def outcome(row):
    """('bad'|'good'|'unrated', why) from a print_log row."""
    if not row:
        return "unrated", "no log row"
    rating = int(row["rating"]) if str(row.get("rating") or "").isdigit() else None
    issues = (row.get("issues") or "").strip()
    if row.get("status") in ("failed", "cancelled") or row.get("verdict") == "fail" or issues or (rating is not None and rating <= 2):
        return "bad", issues or row.get("status") or f"rating {rating}"
    if rating is not None and rating >= 3 or row.get("verdict") == "pass":
        return "good", f"rating {rating}" if rating else "pass"
    return "unrated", ""


def report(jobs=None):
    """Rows: {job, name, counts, worst, outcome, why, call}. call = hit | miss | false alarm | ok | unrated (watch vs real outcome)."""
    by_job = {pathlib.Path(r.get("file", "")).parent.name: r for r in _log_rows() if r.get("file")}
    if jobs is None:
        jobs = sorted(p.parent.parent.name for p in config.get().jobs.glob("*/cam/watch.jsonl"))
    out = []
    for j in jobs:
        d = config.get().jobs / j
        rows = read_rows(d)
        if not rows:
            continue
        counts = {k: sum(1 for r in rows if r.get("verdict") == k) for k in ("ok", "suspect", "fail", "unknown")}
        worst = "fail" if counts["fail"] else "suspect" if counts["suspect"] else "ok"
        lr = by_job.get(j)
        oc, why = outcome(lr)
        flagged = worst in ("suspect", "fail")
        call = "unrated" if oc == "unrated" else ("hit" if flagged and oc == "bad" else "miss" if oc == "bad" else "false alarm" if flagged else "ok")
        out.append({"job": j, "name": (lr or {}).get("name", ""), "counts": counts, "worst": worst, "outcome": oc, "why": why, "call": call})
    return out


def format_report(rows):
    if not rows:
        return "no watch.jsonl yet (shadow mode writes it during prints with a calibrated camera)"
    lines = [f"{'job':34} {'ok':>3} {'sus':>3} {'fail':>4} {'?':>2}  {'real outcome':22} call"]
    for r in rows:
        c = r["counts"]
        lines.append(f"{r['job'][:34]:34} {c['ok']:>3} {c['suspect']:>3} {c['fail']:>4} {c['unknown']:>2}  {(r['outcome'] + ' ' + r['why'])[:22]:22} {r['call']}")
    n = {k: sum(1 for r in rows if r["call"] == k) for k in ("hit", "miss", "false alarm", "ok", "unrated")}
    lines.append("")
    lines.append(f"hits {n['hit']}  misses {n['miss']}  false alarms {n['false alarm']}  correct ok {n['ok']}  unrated {n['unrated']}   (alerts are worth enabling when false alarms ~0 and misses stay low over ~10 rated prints)")
    return "\n".join(lines)
