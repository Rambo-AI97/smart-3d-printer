"""P3 bed-clear check and P4 failure watch on synthetic frames (src/p3d/vision/synth.py). No camera, no printer, temp dirs only."""
import json

import pytest

np = pytest.importorskip("numpy")

from p3d import camshots, config, gcode, pause, runner
from p3d.vision import ask, bedclear, geom, synth, watch

PART = ("rect", 90, 90, 130, 130, (35, 55, 140))
PARK = 220.0


@pytest.fixture(autouse=True)
def cam_store(tmp_path, monkeypatch):
    monkeypatch.setenv("P3D_CAMERA_DIR", str(tmp_path / "camera"))
    monkeypatch.delenv("P3D_NO_CAMERA", raising=False)
    config.get().raw["camera_model"] = ""      # no model unless a test asks


@pytest.fixture
def calibrated():
    empty = synth.render()
    bedclear.calibrate(empty, synth.CORNERS, empty=True, park=PARK)
    return empty


# ---- geometry ----

def test_homography_maps_corners_and_round_trips():
    cal = synth.calibration(PARK)
    for (px, py), (bx, by) in zip(synth.CORNERS, [(0, 0), (220, 0), (220, 220), (0, 220)]):
        x, y = geom.img_to_bed(cal, (1280, 720), px, py)
        assert (round(x, 3), round(y, 3)) == (bx, by)
    x, y = geom.bed_to_img(cal, (1280, 720), 100, 50, bed_y=PARK - 30)
    bx, by = geom.img_to_bed(cal, (1280, 720), x, y, bed_y=PARK - 30)
    assert abs(bx - 100) < 1e-6 and abs(by - 50) < 1e-6


def test_calibration_rejects_corners_outside_picture():
    with pytest.raises(ValueError):
        geom.make_calibration([(0, 0), (5000, 0), (5, 5), (1, 9)], (1280, 720))


# ---- P3 bed clear ----

def test_empty_bed_is_clear_even_with_other_light(calibrated):
    r = bedclear.check(synth.render(gain=0.8, offset=4, seed=9), use_model=False)
    assert r["clear"] is True and r["blobs"] == []


def test_object_blocks_with_position_and_area(calibrated):
    r = bedclear.check(synth.render([("rect", 60, 60, 90, 90, (200, 30, 30))], gain=0.85, seed=2), use_model=False)
    assert r["clear"] is False
    b = r["blobs"][0]
    assert abs(b["x_mm"] - 75) < 6 and abs(b["y_mm"] - 75) < 6 and 700 < b["area_mm2"] < 1500
    assert r["frame"] and open(r["frame"], "rb").read(2) == b"\xff\xd8"      # annotated photo saved


def test_tiny_mark_is_ignored(calibrated):
    r = bedclear.check(synth.render([("rect", 60, 60, 64, 64, (200, 30, 30))], seed=3), use_model=False)
    assert r["clear"] is True


def test_bed_not_at_park_is_compensated(calibrated):
    assert bedclear.check(synth.render(bed_y=170, seed=4), bed_y=170, use_model=False)["clear"] is True
    r = bedclear.check(synth.render([("rect", 150, 150, 180, 180, (30, 200, 30))], bed_y=170, seed=4), bed_y=170, use_model=False)
    assert r["clear"] is False and abs(r["blobs"][0]["x_mm"] - 165) < 6 and abs(r["blobs"][0]["y_mm"] - 165) < 6


def test_unknown_never_clear(tmp_path):
    assert bedclear.check(synth.render(), use_model=False)["clear"] is None          # not calibrated
    empty = synth.render()
    geom.save_calibration(synth.calibration(PARK))
    r = bedclear.check(empty, use_model=False)
    assert r["clear"] is None and "reference" in r["reason"]                            # no empty reference
    bedclear.save_empty(empty)
    r = bedclear.check(synth.render(gain=0.1), use_model=False)
    assert r["clear"] is None and "dark" in r["reason"]
    assert bedclear.check(b"not a jpeg", use_model=False)["clear"] is None


def test_unknown_without_numpy(calibrated, monkeypatch):
    monkeypatch.setattr(bedclear, "numpy_mod", lambda: None)
    assert bedclear.check(synth.render(), use_model=False)["clear"] is None


def test_model_only_upgrades_borderline_and_is_logged(calibrated, monkeypatch):
    config.get().raw["camera_model"] = "fake"
    monkeypatch.setattr(ask, "bed_objects", lambda j: {"objects": True, "model": "fake"})
    small = synth.render([("rect", 60, 60, 66, 66, (200, 30, 30))], seed=3)   # borderline: listed but below the 100 mm2 limit
    r = bedclear.check(small)
    assert r["clear"] is False and r["tiebreak"] == "model"
    assert (geom.store_dir() / "model_log.jsonl").exists()
    monkeypatch.setattr(ask, "bed_objects", lambda j: {"objects": False, "model": "fake"})   # a "no" never clears a real object
    assert bedclear.check(synth.render([("rect", 60, 60, 90, 90, (200, 30, 30))]))["clear"] is False


def test_recalibration_drops_stale_reference(calibrated):
    assert bedclear.empty_file().exists()
    bedclear.calibrate(calibrated, synth.CORNERS, empty=False, park=PARK)
    assert not bedclear.empty_file().exists()
    assert bedclear.status()["calibrated"] and not bedclear.status()["empty"]


# ---- wire-in: queue next ----

@pytest.fixture
def queued(tmp_path, monkeypatch, calibrated):
    g = tmp_path / "job" / "a.gcode"
    g.parent.mkdir()
    g.write_text(";LAYER_CHANGE\n;Z:0.2\nG1 X1 Y1 E1\n")
    runner.q_save(runner.q_add([], g))
    started = []
    monkeypatch.setattr(runner, "start", lambda gc, **k: started.append(gc) or "started")
    monkeypatch.setattr(runner, "next_refusal", lambda q: "")
    return started


def test_queue_next_blocks_on_object_and_pings_with_photo(queued, monkeypatch):
    monkeypatch.setattr(camshots, "fetch_frame", lambda *a, **k: synth.render([("rect", 60, 60, 90, 90, (200, 30, 30))]))
    pings = []
    monkeypatch.setattr(config, "notify", lambda *a, **k: pings.append((a, k)))
    with pytest.raises(runner.BedNotClear) as e:
        runner.queue_next()
    assert not queued and len(runner.q_load()) == 1                    # stays queued
    assert "Bed not clear" in pings[0][0][0] and pings[0][1]["attach"] and "bed_ok=1" in pings[0][1]["actions"]
    assert e.value.result["blobs"]


def test_start_anyway_starts(queued, monkeypatch):
    monkeypatch.setattr(camshots, "fetch_frame", lambda *a, **k: synth.render([("rect", 60, 60, 90, 90, (200, 30, 30))]))
    out = runner.queue_next(bed_ok=True)
    assert queued and "started anyway" in out and not runner.q_load()


def test_clear_bed_starts_and_unknown_starts_with_note(queued, monkeypatch):
    monkeypatch.setattr(camshots, "fetch_frame", lambda *a, **k: synth.render(seed=7))
    assert "note" not in runner.queue_next()
    runner.q_save(runner.q_add([], queued[0]))
    monkeypatch.setattr(camshots, "fetch_frame", lambda *a, **k: synth.render(gain=0.05))
    assert "bed check unknown" in runner.queue_next()


def test_queue_next_without_calibration_is_unchanged(tmp_path, monkeypatch):
    g = tmp_path / "job" / "a.gcode"
    g.parent.mkdir()
    g.write_text("G1 X1\n")
    runner.q_save(runner.q_add([], g))
    monkeypatch.setattr(runner, "start", lambda gc, **k: "started")
    monkeypatch.setattr(runner, "next_refusal", lambda q: "")
    assert runner.queue_next() == "started"


# ---- P4 failure watch ----

LAYERS = 12
CMDS, LAYER_AT, LAYER_Z, _ = gcode.parse(synth.part_gcode(LAYERS))


def run_watch(make, tmp_path, ys=lambda L: PARK if L % 2 else 150.0):
    w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z)
    return [w.step(make(L, ys(L)), L, ys(L)) for L in range(1, LAYERS + 1)]


def test_good_print_stays_ok(calibrated, tmp_path):
    rows = run_watch(lambda L, y: synth.render([PART], bed_y=y, seed=L, gain=1 + 0.01 * L), tmp_path)
    assert {r["verdict"] for r in rows} == {"ok"} and all(r["geometry"] for r in rows)


def test_spaghetti_is_suspect_then_fail(calibrated, tmp_path):
    rows = run_watch(lambda L, y: synth.render([PART], bed_y=y, seed=L, lines=synth.spaghetti(min(max(L - 3, 0), 6) * 3, reach=60) if L >= 4 else []), tmp_path)
    assert all(r["verdict"] == "ok" for r in rows[:3])
    assert rows[5]["verdict"] in ("suspect", "fail") and "outside" in rows[5]["reasons"][0]
    assert rows[-1]["verdict"] == "fail"


def test_part_gone_is_fail(calibrated, tmp_path):
    rows = run_watch(lambda L, y: synth.render([PART] if L < 6 else [], bed_y=y, seed=L), tmp_path)
    assert rows[4]["verdict"] == "ok" and rows[-1]["verdict"] == "fail"
    assert any("gone" in x for x in rows[-1]["reasons"])


def test_part_moved_is_flagged(calibrated, tmp_path):
    rows = run_watch(lambda L, y: synth.render([PART] if L < 6 else [("rect", 130, 130, 170, 170, (35, 55, 140))], bed_y=y, seed=L), tmp_path)
    assert rows[4]["verdict"] == "ok" and rows[6]["verdict"] == "fail"


def test_without_bed_y_only_change_score(calibrated, tmp_path):
    w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z)
    rows = [w.step(synth.render([PART], seed=L), L, None) for L in range(1, 6)]
    assert all(r["verdict"] == "ok" and not r["geometry"] and "outside_mm2" not in r["scores"] for r in rows)
    assert w.step(synth.render([PART], seed=8, gain=2.0, offset=30), 6, None)["verdict"] == "ok"       # a light change is normalised away
    spike = w.step(synth.render([PART, ("rect", 20, 20, 200, 200, (250, 250, 250))], seed=9), 7, None)   # someone holds a sheet over the bed
    assert spike["verdict"] == "suspect" and "spike" in spike["reasons"][0]


def test_without_calibration_still_works(tmp_path):
    w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z)
    assert w.step(synth.render([PART]), 1, 220.0)["verdict"] == "ok"


def test_dark_frame_is_unknown(calibrated, tmp_path):
    w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z)
    assert w.step(synth.render([PART], gain=0.05), 1, PARK)["verdict"] == "unknown"


def test_plan_footprint_matches_gcode():
    plan = watch.Plan(CMDS, LAYER_AT, LAYER_Z)
    m = plan.solid(3)
    ys, xs = np.nonzero(m)
    assert 88 <= xs.min() <= 94 and 126 <= xs.max() <= 132 and 88 <= ys.min() <= 94      # the part box, prime line (layer 0) excluded
    assert not plan.upto(1)[5:12, 3:8].any()


def jpeg_to(tmp_path, L, **kw):
    p = tmp_path / f"f{L}.jpg"
    p.write_bytes(synth.render([] if kw.get("gone") else [PART], seed=L, **{k: v for k, v in kw.items() if k != "gone"}))
    return p


def test_shadow_mode_logs_and_never_pings_or_pauses(calibrated, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "notify", lambda *a, **k: pytest.fail("shadow mode must not ping"))
    monkeypatch.setattr(pause, "request_pause", lambda *a, **k: pytest.fail("shadow mode must not pause"))
    (tmp_path / "cam").mkdir()
    w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z, "x", "job1")
    for L in range(1, 9):
        w.on_frame(jpeg_to(tmp_path, L, gone=L >= 6), L, PARK)
    rows = watch.read_rows(tmp_path)
    assert len(rows) == 8 and rows[-1]["verdict"] == "fail" and rows[-1]["mode"] == "shadow" and rows[0]["frame"] == "f1.jpg"


def test_alert_pings_once_with_pause_button_and_pause_mode_pauses(calibrated, tmp_path, monkeypatch):
    sent, paused = [], []
    monkeypatch.setattr(config, "notify", lambda *a, **k: sent.append((a, k)))
    monkeypatch.setattr(pause, "request_pause", lambda *a, **k: paused.append(1))
    for mode, n_pause in (("alert", 0), ("pause", 1)):
        sent.clear(); paused.clear()
        config.get().raw["camera_watch"] = mode
        (tmp_path / "cam").mkdir(exist_ok=True)
        w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z, "x", "job1")
        for L in range(1, 9):
            w.on_frame(jpeg_to(tmp_path, L, gone=L >= 6), L, PARK)
        assert len(sent) == 1 and "Pause" in sent[0][1]["actions"] and sent[0][1]["attach"] and len(paused) == n_pause


def test_dark_room_pings_once_in_alert_mode_only(calibrated, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(config, "notify", lambda *a, **k: sent.append(a))
    (tmp_path / "cam").mkdir()
    for mode, n in (("shadow", 0), ("alert", 1)):
        sent.clear()
        config.get().raw["camera_watch"] = mode
        w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z, "hook", "job1")
        for L in range(1, 7):
            w.on_frame(jpeg_to(tmp_path, L, gain=0.05), L, PARK)
        assert len(sent) == n and (not n or "too dark" in sent[0][1])
    config.get().raw["camera_watch"] = "shadow"


def test_off_writes_nothing_and_errors_are_swallowed(calibrated, tmp_path):
    config.get().raw["camera_watch"] = "off"
    w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z)
    assert w.on_frame(tmp_path / "none.jpg", 1, PARK) is None
    config.get().raw["camera_watch"] = "shadow"
    assert w.on_frame(tmp_path / "none.jpg", 1, PARK) is None      # unreadable frame: one log line, no raise


def test_model_second_opinion_only_on_suspect_or_fail(calibrated, tmp_path, monkeypatch):
    calls = []
    config.get().raw["camera_model"] = "fake"
    monkeypatch.setattr(ask, "failure", lambda j: calls.append(1) or {"spaghetti": True, "detached": False})
    (tmp_path / "cam").mkdir()
    w = watch.Watcher(tmp_path, CMDS, LAYER_AT, LAYER_Z)
    for L in range(1, 5):
        w.on_frame(jpeg_to(tmp_path, L), L, PARK)
    assert not calls
    for L in range(5, 8):
        w.on_frame(jpeg_to(tmp_path, L, gone=True), L, PARK)
    assert calls and watch.read_rows(tmp_path)[-1]["model"]["spaghetti"] is True


# ---- report ----

def test_report_compares_verdicts_with_ratings(tmp_path, monkeypatch):
    jobs = tmp_path / "jobs"
    monkeypatch.setenv("P3D_JOBS", str(jobs))
    data = config.get().data
    data.mkdir(parents=True, exist_ok=True)
    cases = {"j_ok": ("ok", "5", ""), "j_false": ("suspect", "5", ""), "j_hit": ("fail", "1", "spaghetti"), "j_miss": ("ok", "2", "stringing"), "j_new": ("ok", "", "")}
    rows = ["name,status,file,rating,issues,verdict"]
    for j, (v, rating, issues) in cases.items():
        (jobs / j / "cam").mkdir(parents=True)
        (jobs / j / "cam" / "watch.jsonl").write_text("\n".join(json.dumps({"layer": i, "verdict": v}) for i in range(3)) + "\n")
        rows.append(f"{j},done,{jobs / j / 'x.gcode'},{rating},{issues},")
    (data / "print_log.csv").write_text("\n".join(rows) + "\n")
    got = {r["job"]: r["call"] for r in watch.report()}
    assert got == {"j_ok": "ok", "j_false": "false alarm", "j_hit": "hit", "j_miss": "miss", "j_new": "unrated"}
    txt = watch.format_report(watch.report())
    assert "false alarms 1" in txt and "misses 1" in txt


def test_cli_cam_bedcheck_and_report(calibrated, monkeypatch, capsys, tmp_path):
    from p3d import cli
    monkeypatch.setattr(camshots, "fetch_frame", lambda *a, **k: synth.render([("rect", 60, 60, 90, 90, (200, 30, 30))]))
    cli.main(["cam", "bedcheck"])
    out = capsys.readouterr().out
    assert "NOT CLEAR" in out and "object at" in out
    monkeypatch.setenv("P3D_JOBS", str(tmp_path / "jobs"))
    cli.main(["cam", "watch-report", "--all"])
    assert "no watch.jsonl" in capsys.readouterr().out


# ---- web ----

def test_web_calibrate_check_and_start_next_block(tmp_path, monkeypatch):
    from test_queue_edit import call, serve
    from p3d.web import server
    frame = {"jpg": synth.render()}
    monkeypatch.setattr(server, "cam", lambda: type("C", (), {"snapshot": lambda s: frame["jpg"]})())
    h = serve(monkeypatch)

    def api(path, body=None, method="POST"):
        code, raw = call(h, path, body, method)
        return code, json.loads(raw)
    st = api("/api/bed", method="GET")[1]
    assert st["calibrated"] is False and st["watch"]["verdict"] == "idle"
    code, r = api("/api/bed/calib", {"corners": synth.CORNERS})
    assert code == 200 and r["bed"]["calibrated"] and r["bed"]["empty"]
    frame["jpg"] = synth.render([("rect", 60, 60, 90, 90, (200, 30, 30))])
    code, r = api("/api/bed/check", {})
    assert code == 200 and r["result"]["clear"] is False
    g = tmp_path / "job" / "a.gcode"
    g.parent.mkdir()
    g.write_text("G1 X1\n")
    runner.q_save(runner.q_add([], g))
    monkeypatch.setattr(camshots, "fetch_frame", lambda *a, **k: frame["jpg"])
    monkeypatch.setattr(runner, "start", lambda gc, **k: "started")
    monkeypatch.setattr(runner, "next_refusal", lambda q: "")
    code, r = api("/api/queue/next", {})
    assert code == 409 and r["bed"]["photo"] == "/api/bed/last.jpg" and r["bed"]["blobs"]
    code, r = api("/api/queue/next?bed_ok=1", {})
    assert code == 200
