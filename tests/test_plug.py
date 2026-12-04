"""Smart-plug push, samples, per-job energy (all in tmp dirs via conftest)."""
import json
import time

from p3d import config, plug, printlog
from tests.test_web_control import post, serve


def test_post_validation_and_allowlist(monkeypatch):
    h = serve(monkeypatch)
    code, r = post(h, "/api/plug", {"on": True, "power_w": 120.5, "energy_kwh": 3.2, "source": "ha"})
    assert code == 200 and plug.latest()["power_w"] == 120.5
    assert post(h, "/api/plug", {"power_w": 5000})[0] == 400
    assert post(h, "/api/plug", {"power_w": "x"})[0] == 400
    assert post(h, "/api/plug", {"on": "yes"})[0] == 400
    assert post(h, "/api/plug", {"power_w": None, "on": None})[0] == 200
    h.shutdown()
    h2 = serve(monkeypatch, remote=True)
    assert post(h2, "/api/plug", {"power_w": 1})[0] == 403
    h2.shutdown()


def test_samples_trim():
    now = 1_000_000_000.0
    plug.record({"power_w": 10, "energy_kwh": 1}, now=now - 49 * 3600)
    plug.record({"power_w": 20, "energy_kwh": 2}, now=now - 3600)
    plug.record({"power_w": 30, "energy_kwh": 3}, now=now)
    s = plug._read_samples()
    assert [x["p"] for x in s] == [20, 30]


def test_job_energy_and_cost(monkeypatch):
    config.get().raw["price_per_kwh"] = 0.5
    now = time.time()
    plug.record({"energy_kwh": 10.0}, now=now - 3600)
    plug.job_start(now - 3600, now=now - 3600)
    plug.record({"energy_kwh": 10.4}, now=now - 5)
    assert plug.job_end(now - 3600, now=now) == {"kwh": "0.400", "cost": "0.20"}
    assert plug.job_end(now - 3600, now=now)["kwh"]  # marker gone: falls back to samples, still answers


def test_fallback_from_samples_and_no_data():
    now = time.time()
    assert plug.job_end(now - 100, now=now) == {}
    plug.record({"energy_kwh": 5.0}, now=now - 1000)  # start reading missed (no job_start)
    plug.record({"energy_kwh": 5.3}, now=now - 10)
    assert plug.job_end(now - 1100, now=now)["kwh"] == "0.300"
    assert plug.kwh_between([{"t": 0, "p": 3600, "e": None}, {"t": 1000, "p": 3600, "e": None}], 0, 1000) == 1.0


def test_old_rows_load(tmp_path):
    f = printlog.log_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("date,name,status\n2026-01-01 10:00,old,done\n")
    printlog.migrate()
    rs = printlog.rows()
    assert rs[0]["name"] == "old" and rs[0]["kwh"] == ""
    printlog.append({"date": "2026-01-02", "name": "new", "status": "done", "kwh": "0.4", "cost": "0.20"})
    assert printlog.rows()[1]["kwh"] == "0.4"


def test_get_api_and_state(monkeypatch):
    import urllib.request
    h = serve(monkeypatch)
    post(h, "/api/plug", {"on": True, "power_w": 50, "today_kwh": 1.5})
    g = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{h.server_port}/api/plug").read())
    assert g["stale"] is False and g["power_w"] == 50 and g["samples"]
    st = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{h.server_port}/api/state").read())
    assert st["plug"]["power_w"] == 50 and st["plug"]["stale"] is False
    h.shutdown()


def test_power_on_and_wait(monkeypatch):
    monkeypatch.setattr(config, "notify", lambda *a, **k: None)
    off = "printer off"
    # no plug ever reported: nothing to switch, reason passes through
    assert plug.power_on_and_wait(lambda: off, sleep=lambda s: None) == off
    plug.record({"power_w": 0, "on": False})
    seen = []
    calls = iter([off, off, off, ""])
    def unplugged():
        seen.append(plug.power_requested())
        return next(calls)
    assert plug.power_on_and_wait(unplugged, sleep=lambda s: None) == ""
    assert seen[1] is True and not plug.power_requested()   # flag raised while waiting, cleared after
    assert plug.brief()["power_request"] is False
    assert plug.power_on_and_wait(lambda: "", sleep=lambda s: None) == ""   # already on: no request
