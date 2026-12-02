"""Seam control and the seam picture.

  --seam aligned|back|nearest|random   Orca key seam_position (values checked against Orca 2.x G-code)
  --looks                              seam back + scarf joint: seam_slope_type=external, seam_slope_conditional=1
  p3d seam JOB                         JPG of where each layer's outer wall starts (top view + two side views)
"""
import pathlib
import re
import sys

POSITIONS = ("aligned", "back", "nearest", "random")
SCARF = {"seam_slope_type": "external", "seam_slope_conditional": "1"}


def settings(seam=None, looks=False):
    """Orca process keys for --seam / --looks ({} when neither is given)."""
    if seam and seam not in POSITIONS:
        sys.exit(f"--seam is one of: {', '.join(POSITIONS)}")
    d = dict(SCARF) if looks else {}
    seam = seam or ("back" if looks else None)
    if seam:
        d["seam_position"] = seam
    return d


def verify(gcode, wanted):
    """Orca silently ignores values it does not know: compare the G-code's config block with what was asked. Returns problems."""
    if not wanted:
        return []
    got = {}
    for line in open(gcode, errors="replace"):
        m = re.match(r"; (seam_position|seam_slope_type|seam_slope_conditional) = (.*)", line)
        if m:
            got[m.group(1)] = m.group(2).strip()
    return [f"{k} = {v} was not applied (Orca wrote {got.get(k, 'nothing')})" for k, v in wanted.items() if got.get(k) != v]


def starts(gcode):
    """[(layer_z, x, y)] for every outer-wall loop: the travel end point right before `;TYPE:Outer wall`. Plus outline segments of one mid layer."""
    x = y = z = 0.0
    out, segs, in_outer, layer = [], {}, False, 0
    for line in open(gcode, errors="replace"):
        if line.startswith(";Z:"):
            z, layer = float(line[3:]), layer + 1
            in_outer = False
        elif line.startswith(";TYPE:"):
            in_outer = line.startswith(";TYPE:Outer wall") or line.startswith(";TYPE:External perimeter")
            if in_outer:
                out.append((z, x, y))
                segs.setdefault(layer, []).append([])
        elif line.startswith(("G0 ", "G1 ")):
            mx, my = re.search(r" X(-?[\d.]+)", line), re.search(r" Y(-?[\d.]+)", line)
            nx, ny = float(mx.group(1)) if mx else x, float(my.group(1)) if my else y
            e = re.search(r" E(-?[\d.]+)", line)
            if in_outer and e and float(e.group(1)) > 0 and segs.get(layer):   # extruding only: retract/wipe moves are not outline
                segs[layer][-1].append((nx, ny))
            x, y = nx, ny
    mid = segs.get(max(1, len(segs) // 2)) or next(iter(segs.values()), [])
    return out, mid


def _colour(t):
    return (int(60 + 190 * t), int(200 - 120 * t), int(255 - 200 * t))


def plot(gcode, out=None):
    """JPG: top view (outline + one dot per layer, colour = height) and the X-Z / Y-Z side views. Returns the path."""
    from PIL import Image, ImageDraw

    from .shot import _font, _out_dir
    pts, loops = starts(gcode)
    if not pts:
        sys.exit("no outer-wall moves found in that G-code (unsupported slicer comments?)")
    xs, ys, zs = [p[1] for p in pts], [p[2] for p in pts], [p[0] for p in pts]
    for lp in loops:
        xs += [q[0] for q in lp]
        ys += [q[1] for q in lp]
    x0, x1, y0, y1, z1 = min(xs), max(xs), min(ys), max(ys), max(zs) or 1.0
    W, H, pad = 340, 340, 24
    sheet = Image.new("RGB", (3 * W, H + 40), (24, 26, 30))
    d = ImageDraw.Draw(sheet)

    def box(i, ax0, ax1, ay0, ay1):
        k = min((W - 2 * pad) / max(ax1 - ax0, 1e-6), (H - 2 * pad) / max(ay1 - ay0, 1e-6))
        return lambda u, v: (i * W + pad + (u - ax0) * k, H - pad - (v - ay0) * k)
    top, side_x, side_y = box(0, x0, x1, y0, y1), box(1, x0, x1, 0, z1), box(2, y0, y1, 0, z1)
    for fn, (a0, a1) in ((side_x, (x0, x1)), (side_y, (y0, y1))):    # part silhouette box
        (px0, py0), (px1, py1) = fn(a0, 0), fn(a1, z1)
        d.rectangle([px0, py1, px1, py0], outline=(70, 70, 80))
    for lp in loops:
        for px, py in (top(*q) for q in lp):   # dots, not lines: a scarf ramp overlaps the loop start
            d.ellipse([px - 1, py - 1, px + 1, py + 1], fill=(120, 120, 135))
    for z, x, y in pts:
        c, r = _colour(z / z1), 3
        for (px, py) in (top(x, y), side_x(x, z), side_y(y, z)):
            d.ellipse([px - r, py - r, px + r, py + r], fill=c)
    for i, t in enumerate(("top (X-Y)", "side (X-Z)", "side (Y-Z)")):
        d.text((i * W + 8, 6), t, fill=(235, 235, 235), font=_font(15))
    d.text((8, H + 12), f"{len(pts)} seam starts, colour = height 0..{z1:g} mm; {pathlib.Path(gcode).parent.name}"[:90], fill=(160, 200, 255), font=_font(14))
    _out_dir().mkdir(parents=True, exist_ok=True)
    out = pathlib.Path(out) if out else _out_dir() / f"seam-{pathlib.Path(gcode).parent.name}.jpg"
    sheet.save(out, "JPEG", quality=80, optimize=True)
    return out


def find_gcode(job="last"):
    """Job id / name part / folder / gcode path / 'last' -> the job's G-code."""
    from . import config
    p = pathlib.Path(job).expanduser() if job and job != "last" else None
    if p and p.is_file():
        return p
    if p and p.is_dir():
        d = p
    else:
        jobs = config.get().jobs
        dirs = sorted((x for x in jobs.glob("*") if x.is_dir() and next(x.glob("*.gcode"), None)), key=lambda x: x.stat().st_mtime) if jobs.is_dir() else []
        d = (dirs[-1] if dirs else None) if not p else next((x for x in reversed(dirs) if job in x.name), None)
    g = next(d.glob("*.gcode"), None) if d else None
    if not g:
        sys.exit(f"no job {job}")
    return g


def cmd_seam(a):
    print("seam:", plot(find_gcode(a.job), a.out))
