"""Job photos: saving, retention, failure library, web API, ntfy attach, sender hooks. Fake frames and temp dirs only."""
import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from p3d import camshots, config, runner, sender
from p3d.web import server
from test_queue_edit import call, serve

JPG = b"\xff\xd8\xff\xe0" + b"fakeframe" * 20 + b"\xff\xd9"


@pytest.fixture
def cam_on(monkeypatch):
    monkeypatch.delenv("P3D_NO_CAMERA", raising=False)


@pytest.fixture
def fake_dash(cam_on):
    """A stand-in dashboard answering /api/cam.jpg with a fixed frame; config points the web port at it."""
    class Hd(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(JPG)))
            self.end_headers()
            self.wfile.write(JPG)

        def log_message(self, *a):
            pass
    h = ThreadingHTTPServer(("127.0.0.1", 0), Hd)
    threading.Thread(target=h.serve_forever, daemon=True).start()
    config.get().raw["web_port"] = h.server_port
    yield h
    h.shutdown()


def test_snap_numbers_files_and_copies(fake_dash, tmp_path):
    p = camshots.snap(tmp_path, "start")
    assert p.name == "0001_start.jpg" and p.read_bytes() == JPG
    p2 = camshots.snap(tmp_path, "layer0001", also=("first_layer",))
    assert p2.name == "0002_layer0001.jpg"
    fr = camshots.frames(tmp_path)
    assert [(f["tag"], f["layer"]) for f in fr] == [("start", None), ("layer0001", 1), ("first_layer", None)]
    assert camshots.count(tmp_path) == 3
    assert [f["tag"] for f in camshots.keyframes(tmp_path)] == ["start", "first_layer"]


def test_snap_fails_quietly_without_dashboard_or_when_off(cam_on, tmp_path):
    config.get().raw["web_port"] = 1   # nothing listens
    assert camshots.snap(tmp_path, "start") is None
    assert not (tmp_path / "cam").exists()
    config.get().raw["camera_photos"] = False
    assert camshots.snap(tmp_path, "start") is None


def test_snap_rejects_non_jpeg(fake_dash, tmp_path, monkeypatch):
    monkeypatch.setattr(camshots, "JPG_OK", None, raising=False)
    monkeypatch.setattr(camshots.urllib.request, "urlopen", lambda *a, **k: __import__("io").BytesIO(b"no picture"))
    assert camshots.snap(tmp_path, "start") is None


def test_async_worker_runs_then_and_drains(fake_dash, tmp_path):
    got = []
    assert camshots.snap_async(tmp_path, "layer0003", then=got.append)
    camshots.drain(5)
    assert len(got) == 1 and got[0].name.endswith("_layer0003.jpg")


def test_prune_keeps_keyframes_last_layer_and_failure_jobs(tmp_path):
    jobs = tmp_path / "jobs"
    old = time.time() - 20 * 86400
    for name in ("a", "b"):
        d = jobs / name / "cam"
        d.mkdir(parents=True)
        for i, tag in enumerate(["start", "layer0001", "first_layer", "layer0002", "layer0003", "end"], 1):
            f = d / f"{i:04d}_{tag}.jpg"
            f.write_bytes(JPG)
            os.utime(f, (old, old))
    (jobs / "b/cam/failure.json").write_text("{}")
    assert camshots.prune(jobs) == 2           # a: layer0001 + layer0002; layer0003 is the last layer frame
    left = sorted(f.name for f in (jobs / "a/cam").glob("*.jpg"))
    assert left == ["0001_start.jpg", "0003_first_layer.jpg", "0005_layer0003.jpg", "0006_end.jpg"]
    assert len(list((jobs / "b/cam").glob("*.jpg"))) == 6
    young = jobs / "a/cam/0005_layer0003.jpg"
    assert young.exists()


def test_prune_leaves_recent_layers(tmp_path):
    d = tmp_path / "j/cam"
    d.mkdir(parents=True)
    for i in range(1, 4):
        (d / f"{i:04d}_layer{i:04d}.jpg").write_bytes(JPG)
    assert camshots.prune(tmp_path) == 0


def test_find_aliases_and_no_traversal(tmp_path):
    d = tmp_path / "cam"
    d.mkdir()
    (d / "0001_start.jpg").write_bytes(JPG)
    (d / "0002_failed.jpg").write_bytes(JPG)
    assert camshots.find(tmp_path, "result").name == "0002_failed.jpg"
    assert camshots.find(tmp_path, "start").name == "0001_start.jpg"
    assert camshots.find(tmp_path, "latest").name == "0002_failed.jpg"
    assert camshots.find(tmp_path, "0001_start.jpg").name == "0001_start.jpg"
    for bad in ("../secret", "..%2f..%2fx", "0001_start.jpg/../../x", "failure.json", "/etc/passwd", ""):
        assert camshots.find(tmp_path, bad) is None


def test_mark_failure_sidecar(tmp_path):
    d = tmp_path / "cam"
    d.mkdir()
    for i, t in enumerate(["start", "layer0001", "layer0002", "failed"], 1):
        (d / f"{i:04d}_{t}.jpg").write_bytes(JPG)
    f = camshots.mark_failure(tmp_path, "failed", "thermal runaway")
    j = json.loads(f.read_text())
    assert j["reason"] == "thermal runaway" and j["last_layer"] == "cam/0003_layer0002.jpg"
    assert j["photos"] == ["cam/0001_start.jpg", "cam/0004_failed.jpg"]
    camshots.mark_failure(tmp_path, "failed", tags=["spaghetti"])
    assert json.loads(f.read_text())["tags"] == ["spaghetti"]
    assert camshots.mark_failure(tmp_path / "nocam") is None


def test_web_api_lists_and_serves_frames(tmp_path, monkeypatch):
    monkeypatch.setenv("P3D_JOBS", str(tmp_path / "jobs"))
    config.reset()
    d = tmp_path / "jobs/j1"
    (d / "cam").mkdir(parents=True)
    (d / "cam/0001_start.jpg").write_bytes(JPG)
    (d / "cam/0002_end.jpg").write_bytes(JPG)
    (tmp_path / "secret.txt").write_text("x")
    h = serve(monkeypatch)
    st, body = call(h, "/api/job/j1/cam", method="GET")
    j = json.loads(body)
    assert st == 200 and [f["tag"] for f in j["frames"]] == ["start", "end"]
    st, body = call(h, "/api/job/j1/cam/0001_start.jpg", method="GET")
    assert st == 200 and body == JPG
    assert call(h, "/api/job/j1/cam/result.jpg", method="GET")[0] == 200
    assert call(h, "/api/job/j1/cam/failed", method="GET")[0] == 404
    assert call(h, "/api/job/nope/cam", method="GET")[0] == 404
    for bad in ("/api/job/j1/cam/..%2f..%2fsecret.txt", "/api/job/..%2f/cam", "/api/job/j1/cam/failure.json", "/api/job/%2e%2e/cam"):
        assert call(h, bad, method="GET")[0] == 404, bad


def test_history_cards_count_photos_and_proto_photo(tmp_path, monkeypatch):
    monkeypatch.setenv("P3D_JOBS", str(tmp_path / "jobs"))
    config.reset()
    d = tmp_path / "jobs/j1"
    (d / "cam").mkdir(parents=True)
    (d / "cam/0001_end.jpg").write_bytes(JPG)
    (d / "preview.png").write_bytes(b"\x89PNG")
    assert server.photo_job(str(d / "x.gcode")) == ("j1", 1)
    assert server.photo_job("/elsewhere/x.gcode") == ("", 0)
    assert server.real_photo(["j1", {"id": "missing"}]) == ("j1", "j1")
    assert server.real_photo([]) == ("", "")


def test_ntfy_photo_is_put_with_headers(tmp_path, monkeypatch):
    monkeypatch.delenv("P3D_NO_NOTIFY", raising=False)
    config.get().raw.update(ntfy_url="http://ntfy.invalid/t", dashboard_url="http://dash.invalid:1/")
    img = tmp_path / "0003_end.jpg"
    img.write_bytes(JPG)
    seen = []
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=0: seen.append(req) or __import__("io").BytesIO(b""))
    monkeypatch.setattr(config, "story", lambda *a, **k: None)
    assert camshots.done_ping(img, "cube", "jobx", 42)
    r = seen[0]
    h = {k.lower(): v for k, v in r.header_items()}
    assert r.get_method() == "PUT" and r.data == JPG
    assert h["title"] == "Hephaestus: Plate ready to clear" and h["filename"] == "0003_end.jpg"
    assert h["actions"] == "view, Rate, http://dash.invalid:1/?tab=ph&job=jobx"
    seen.clear()
    config.get().raw["camera_ping_first_layer"] = True
    assert camshots.ping_first_layer(img, "cube", "jobx")
    h = {k.lower(): v for k, v in seen[0].header_items()}
    assert h["actions"] == "http, Pause, http://dash.invalid:1/api/pause, method=POST"
    assert h["title"].startswith("Hephaestus: First layer done")
    seen.clear()
    config.get().raw["camera_ping_done"] = False
    assert not camshots.done_ping(img, "cube", "jobx", 1) and not seen
    config.get().raw["camera_ping_first_layer"] = False
    assert not camshots.ping_first_layer(img, "cube", "jobx")


SHOTS = """; total layer number: 3
; estimated printing time (normal mode) = 1m 0s
; total filament used [g] = 1.5
; filament_type = PETG
G28
;LAYER_CHANGE
;Z:0.2
G1 Z0.2 F600
G1 X10 Y10 E1
;LAYER_CHANGE
;Z:0.4
G1 Z0.4
G1 X20 Y20 E2
;LAYER_CHANGE
;Z:0.6
G1 Z0.6
G1 X30 Y30 E3
"""


def _record(monkeypatch, tmp_path):
    """Replace the camera with a recorder that 'takes' photos instantly and runs callbacks inline."""
    monkeypatch.setattr(camshots, "enabled", lambda: True)
    shots = []

    def snap(job_dir, tag, also=(), timeout=0):
        shots.append((tag, tuple(also)))
        p = tmp_path / f"{len(shots)}_{tag}.jpg"
        p.write_bytes(JPG)
        return p
    monkeypatch.setattr(camshots, "snap", snap)
    def snap_async(jd, tag, also=(), then=None):
        p = snap(jd, tag, also)
        if then:
            then(p)
        return True
    monkeypatch.setattr(camshots, "snap_async", snap_async)
    monkeypatch.setattr(camshots, "submit", lambda fn: fn() or True)
    pings = []
    monkeypatch.setattr(camshots, "ping_first_layer", lambda p, n, j: pings.append("first"))
    monkeypatch.setattr(camshots, "done_ping", lambda p, n, j, m: pings.append("done") or True)
    monkeypatch.setattr(camshots, "failed_ping", lambda p, n, r: pings.append("failed") or True)
    monkeypatch.setattr(camshots, "prune", lambda *a, **k: 0)
    return shots, pings


def make_job(tmp_path, timelapse=False):
    d = tmp_path / "data/jobs/20260101-1200-cube"
    d.mkdir(parents=True)
    g = d / "cube.gcode"
    g.write_text(SHOTS)
    if timelapse:
        (d / "job.json").write_text(json.dumps({"timelapse_park": True}))
    return g


def test_sender_takes_photos_at_start_layers_first_layer_and_end(fake_printer, tmp_path, monkeypatch):
    shots, pings = _record(monkeypatch, tmp_path)
    fake_printer()
    sender.main(str(make_job(tmp_path)))
    tags = [t for t, _ in shots]
    assert tags[0] == "start" and tags[-1] == "end"
    assert "layer0001" in tags and "layer0002" in tags and ("layer0001", ("first_layer",)) in shots
    assert pings == ["first", "done"]


def test_sender_failed_job_photo_and_failure_library(fake_printer, tmp_path, monkeypatch):
    shots, pings = _record(monkeypatch, tmp_path)
    marks = []
    monkeypatch.setattr(camshots, "mark_failure", lambda jd, st, why, *a: marks.append((st, why)))
    fake_printer(error_at=7)
    with pytest.raises(RuntimeError):
        sender.main(str(make_job(tmp_path)))
    assert shots[-1][0] == "failed" and pings[-1] == "failed" and marks and marks[0][0] == "failed"


def test_sender_survives_camera_errors(fake_printer, tmp_path, monkeypatch):
    _record(monkeypatch, tmp_path)
    fake_printer()
    monkeypatch.setattr(camshots, "snap", lambda *a, **k: None)   # camera unavailable: no photo, no ping, print still completes
    monkeypatch.setattr(camshots, "snap_async", lambda *a, **k: False)
    sender.main(str(make_job(tmp_path)))
    assert json.loads(config.get().state.read_text())["status"] == "done"


def test_timelapse_park_moves_head_photographs_and_returns(fake_printer, tmp_path, monkeypatch):
    shots, _ = _record(monkeypatch, tmp_path)
    pr = fake_printer()
    sent = []
    orig = pr._line
    pr._line = lambda raw: (sent.append(raw.split(" ", 1)[1].rsplit("*", 1)[0]) if raw.startswith("N") else None, orig(raw))[1]
    sender.main(str(make_job(tmp_path, timelapse=True)))
    parks = [i for i, c in enumerate(sent) if c.startswith("G1 X") and "F9000" in c]
    assert len(parks) == 4                          # layers 2 and 3: out to the corner and back
    assert any(c.startswith("G1 Z") for c in sent[parks[0] - 3:parks[0]])   # small hop first
    assert [t for t, _ in shots if t.startswith("layer")] == ["layer0001", "layer0002"]
    st = json.loads(config.get().state.read_text())
    assert st["timelapse_park"] is True and st["timelapse_extra_min"] >= 0
    assert st["status"] == "done"


def test_no_park_without_flag(fake_printer, tmp_path, monkeypatch):
    _record(monkeypatch, tmp_path)
    pr = fake_printer()
    sender.main(str(make_job(tmp_path)))
    assert not any("F9000" in c for c in pr.got.values()) and json.loads(config.get().state.read_text())["status"] == "done"


def test_set_timelapse_park_writes_job_json_and_estimates(tmp_path):
    g = make_job(tmp_path)
    assert runner.set_timelapse_park(g) == round(3 * sender.PARK_SECONDS / 60, 1)
    assert json.loads((g.parent / "job.json").read_text())["timelapse_park"] is True
    runner.set_timelapse_park(g, False)
    assert json.loads((g.parent / "job.json").read_text())["timelapse_park"] is False


def test_cli_cam_frames_lists(tmp_path, monkeypatch, capsys):
    from p3d import cli
    monkeypatch.setenv("P3D_JOBS", str(tmp_path / "jobs"))
    config.reset()
    (tmp_path / "jobs/j1/cam").mkdir(parents=True)
    (tmp_path / "jobs/j1/cam/0001_start.jpg").write_bytes(JPG)
    cli.main(["cam", "frames", "j1"])
    out = capsys.readouterr().out
    assert "0001_start.jpg" in out and "1 photo(s)" in out
    with pytest.raises(SystemExit):
        cli.main(["cam", "frames", "nope"])
    with pytest.raises(SystemExit):   # camera off under test: snap says why instead of crashing
        cli.main(["cam", "snap"])
