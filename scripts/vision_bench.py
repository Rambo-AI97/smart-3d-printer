#!/usr/bin/env python3
"""Run the bed-clear check, the failure watch and the local vision model over saved frames and print one table.
For tuning thresholds on real frames later (frames never leave the machine; nothing here touches a printer).

  vision_bench.py DIR [--model] [--gcode JOB.gcode] [--bed-y Y]
      DIR           folder of .jpg frames (e.g. <job>/cam). Needs a bed calibration + empty reference (p3d cam calib) for bed-clear.
      --model       also ask the local vision model (3 s per frame); its answers are shown next to the numbers, never trusted
      --gcode FILE  replay frames named NNNN_layerLLLL.jpg through the failure watch using this G-code's footprint
      --bed-y Y     nozzle Y the bed stood at in these frames (default: unknown -> watch uses the change score only)
  vision_bench.py --synthetic    self-test on generated frames (temp calibration, no files kept)
"""
import argparse
import os
import pathlib
import re
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "src"))


def bench(frames, gcode_path=None, model=False, bed_y=None):
    from p3d import gcode
    from p3d.vision import ask, bedclear, geom, watch
    if not model:
        from p3d import config
        config.get().raw["camera_model"] = ""
    cal = geom.load_calibration()
    w = None
    if gcode_path and cal:
        cmds, layer_at, layer_z, _ = gcode.load(gcode_path)
        w = watch.Watcher(tempfile.gettempdir(), cmds, layer_at, layer_z)
    print(f"{'frame':30} {'bed':9} {'score':>6} {'blobs':>5} {'biggest':>8} {'watch':8} {'points':>6}  {'model obj/spag/det':20} reasons")
    for f in frames:
        jpeg = pathlib.Path(f).read_bytes()
        r = bedclear.check(jpeg, bed_y=bed_y, use_model=False, save=False)
        bed = {True: "clear", False: "NOT CLEAR", None: "unknown"}[r["clear"]]
        big = f"{r['blobs'][0]['area_mm2']:.0f}" if r["blobs"] else "-"
        wv = pts = ""
        why = r["reason"] if r["clear"] is None else ""
        m = re.search(r"layer(\d+)", pathlib.Path(f).name)
        if w and m:
            row = w.step(jpeg, int(m.group(1)), bed_y)
            wv, pts, why = row["verdict"], row.get("points", ""), "; ".join(row["reasons"]) or why
        mo = ""
        if model:
            a, b = ask.bed_objects(jpeg), ask.failure(jpeg)
            mo = "/".join("-" if v is None else str(v)[0] for v in ((a or {}).get("objects"), (b or {}).get("spaghetti"), (b or {}).get("detached")))
        score = "-" if r["score"] is None else f"{r['score']:.4f}"
        print(f"{pathlib.Path(f).name[:30]:30} {bed:9} {score:>6} {len(r['blobs']):>5} {big:>8} {wv:8} {pts!s:>6}  {mo:20} {why}")


def synthetic():
    from p3d import gcode
    from p3d.vision import bedclear, synth
    d = pathlib.Path(tempfile.mkdtemp())
    os.environ["P3D_CAMERA_DIR"] = str(d / "camera")
    bedclear.calibrate(synth.render(), synth.CORNERS, empty=True, park=220.0)
    part = ("rect", 90, 90, 130, 130, (35, 55, 140))
    g = d / "part.gcode"
    g.write_text("\n".join(synth.part_gcode(10)))
    for n in range(1, 11):
        bad = n >= 6
        (d / f"{n:04d}_layer{n:04d}.jpg").write_bytes(synth.render([part], seed=n, lines=synth.spaghetti(3 * (n - 4), reach=60) if bad else []))
    (d / "empty.jpg").write_bytes(synth.render(seed=50))
    (d / "object.jpg").write_bytes(synth.render([("rect", 60, 60, 90, 90, (200, 30, 30))], seed=51))
    bench(sorted(d.glob("*.jpg")), g, bed_y=220.0)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", nargs="?")
    ap.add_argument("--model", action="store_true")
    ap.add_argument("--gcode")
    ap.add_argument("--bed-y", type=float)
    ap.add_argument("--synthetic", action="store_true")
    a = ap.parse_args()
    if a.synthetic:
        return synthetic()
    if not a.dir:
        ap.error("DIR or --synthetic")
    frames = sorted(pathlib.Path(a.dir).glob("*.jpg"))
    if not frames:
        sys.exit(f"no .jpg frames in {a.dir}")
    bench(frames, a.gcode, a.model, a.bed_y)


if __name__ == "__main__":
    main()
