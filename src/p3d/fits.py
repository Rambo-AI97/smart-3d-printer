"""Fit memory: what clearance worked for which joint and material. <data_dir>/proto/fits.jsonl, one row per tested fit.

  p3d fit add JOINT VALUE RESULT [--material petg --design D --version vN --note T]    result: tight|good|loose|fail
  p3d fit lookup [JOINT] [--material petg]                                              rows + a one-line recommendation

Joint types are free text; suggested: card_gap, snap_catch, thread_radial, pin_hole, press_fit, slide_fit, cap_fit, pocket.
Designs map a parameter to a joint (p3d proto fits DESIGN PARAM JOINT); make/build/try then warn when the value sits at or
beyond a known tight/fail value. Smaller = tighter is assumed unless good/loose rows show the other way round.
"""
import json
import sys
import time

from . import config

RESULTS = ("tight", "good", "loose", "fail")
JOINTS = ("card_gap", "snap_catch", "thread_radial", "pin_hole", "press_fit", "slide_fit", "cap_fit", "pocket")


def path():
    return config.get().data / "proto" / "fits.jsonl"


def rows():
    p = path()
    out = []
    for line in p.read_text().splitlines() if p.exists() else []:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def add(joint, value, result, material="", design="", version="", note=""):
    if result not in RESULTS:
        sys.exit(f"result is one of: {', '.join(RESULTS)}")
    v = num(value)
    if v is None:
        sys.exit(f"VALUE must be a number (mm), got {value!r}")
    row = {"date": time.strftime("%Y-%m-%d"), "material": (material or "").lower(), "joint": joint, "value": v, "result": result,
           "design": design or "", "version": version or "", "note": note or ""}
    path().parent.mkdir(parents=True, exist_ok=True)
    with open(path(), "a") as f:
        f.write(json.dumps(row) + "\n")
    return row


def select(joint=None, material=None):
    m = (material or "").lower()
    return [r for r in rows() if (not joint or r["joint"] == joint) and (not m or r.get("material") in (m, ""))]


def _g(x):
    return f"{x:g}"


def recommend(rs, joint=""):
    """One line: good range, known tight/fail and loose values."""
    if not rs:
        return "no fit data yet: p3d fit add JOINT VALUE tight|good|loose|fail"
    by = {k: sorted(r["value"] for r in rs if r["result"] == k) for k in RESULTS}
    parts = []
    if by["good"]:
        lo, hi = by["good"][0], by["good"][-1]
        parts.append(f"good {_g(lo)}" + (f"-{_g(hi)}" if hi != lo else "") + f" ({len(by['good'])} rows)")
    for k in ("tight", "fail", "loose"):
        if by[k]:
            parts.append(f"{k} at " + ", ".join(_g(x) for x in by[k]))
    return (joint + ": " if joint else "") + "; ".join(parts)


def risks(rs, v):
    """Messages for known tight/fail rows that value v is at or beyond (and outside the good range)."""
    good = [r["value"] for r in rs if r["result"] == "good"]
    loose = [r["value"] for r in rs if r["result"] == "loose"]
    if good and min(good) <= v <= max(good):
        return []
    out = []
    for r in rs:
        if r["result"] not in ("tight", "fail"):
            continue
        b = r["value"]
        if good and min(good) <= b <= max(good):
            continue
        ref = good or loose
        low = b < min(ref) if good else b <= min(ref) if ref else True   # which side of the sweet spot the bad value sits on
        if (low and v <= b) or (not low and v >= b):
            out.append(f"{r['result']} at {_g(b)}" + (f" ({r['design']} {r.get('version', '')})".replace(" )", ")") if r.get("design") else ""))
    return out


def check(design, params, material=""):
    """Warnings for a design dict ({'fits': {param: joint}}) and a params dict. Never raises."""
    out = []
    try:
        for p, joint in (design.get("fits") or {}).items():
            v = num(params.get(p))
            if v is None:
                continue
            rs = select(joint, material or design.get("material"))
            hit = risks(rs, v)
            good = [r["value"] for r in rs if r["result"] == "good"]
            if hit:
                out.append(f"FIT: {p}={_g(v)} ({joint}, {material or design.get('material') or 'any material'}) is {'; '.join(hit)}"
                           + (f"; known good {_g(min(good))}-{_g(max(good))}" if good else ""))
    except Exception:
        pass
    return out


def cmd_fit(a):
    if a.action == "add":
        if len(a.args) != 3:
            sys.exit("p3d fit add JOINT VALUE tight|good|loose|fail [--material petg --design D --version vN --note T]")
        r = add(*a.args, material=a.material or "", design=a.design or "", version=a.version or "", note=a.note or "")
        print(f"fit: {r['joint']} {_g(r['value'])} {r['result']} ({r['material'] or 'any material'})")
        return
    joint = a.args[0] if a.args else None
    rs = select(joint, a.material)
    for r in rs[-15:]:
        print(f"{r['date']}  {r['joint']:14} {_g(r['value']):>6}  {r['result']:6} {r.get('material') or '-':5} {r.get('design', '')} {r.get('version', '')} {r.get('note', '')}".rstrip())
    if joint:
        print(recommend(rs, joint))
    else:
        for j in sorted({r["joint"] for r in rs}):
            print(recommend([r for r in rs if r["joint"] == j], j))
        if not rs:
            print(recommend(rs))
