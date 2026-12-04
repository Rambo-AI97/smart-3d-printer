"""Smart-plug readings pushed in by a home-automation system (POST /api/plug); p3d never polls the plug.

State (all under the p3d state dir): plug.json (latest reading + received time), plug_samples.jsonl (~48 h of
{t, p, e} samples), plug_job.json (energy reading taken when the running job started).
"""
import json, os, time

from . import config

FRESH_JOB_S = 300      # a reading older than this is not trusted as a job's start/end meter value
STALE_S = 180          # dashboard: "plug not reporting"
KEEP_S = 48 * 3600
MAX_W = 3000
NUMS = ("power_w", "voltage_v", "current_a", "energy_kwh", "today_kwh", "month_kwh", "price_per_kwh")
LIMITS = {"power_w": (0, MAX_W), "voltage_v": (0, 500), "current_a": (0, 30), "energy_kwh": (0, 1e7),
          "today_kwh": (0, 1e5), "month_kwh": (0, 1e6), "price_per_kwh": (0, 1000)}


def _file(name):
    return config.get().state_dir / name


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def validate(body):
    """Return (clean dict, error). Unknown keys are ignored; missing or null numbers become None."""
    if not isinstance(body, dict):
        return None, "JSON object expected"
    out = {}
    for k in ("on", "auto_off"):
        v = body.get(k)
        if v is not None and not isinstance(v, bool):
            return None, f"{k}: true/false/null"
        out[k] = v
    for k in NUMS:
        v = body.get(k)
        if v is None:
            out[k] = None
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
            return None, f"{k}: number or null"
        lo, hi = LIMITS[k]
        if not lo <= v <= hi:
            return None, f"{k}: out of range {lo}..{hi}"
        out[k] = float(v)
    s = body.get("source")
    if s is not None and not isinstance(s, str):
        return None, "source: string or null"
    out["source"] = (s or "")[:40]
    return out, None


def latest():
    try:
        return json.loads(_file("plug.json").read_text())
    except Exception:
        return None


def _read_samples():
    out = []
    try:
        for ln in _file("plug_samples.jsonl").read_text().splitlines():
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
    except OSError:
        pass
    return out


def record(body, now=None):
    """Validate and store a push. Returns (reading, error)."""
    clean, err = validate(body)
    if err:
        return None, err
    now = time.time() if now is None else now
    if clean["price_per_kwh"] is None:
        clean["price_per_kwh"] = float(config.get().raw.get("price_per_kwh") or 0) or None
    clean["received"] = now
    _write(_file("plug.json"), json.dumps(clean))
    if clean["power_w"] is not None or clean["energy_kwh"] is not None:
        line = json.dumps({"t": round(now, 1), "p": clean["power_w"], "e": clean["energy_kwh"]}, separators=(",", ":"))
        path = _file("plug_samples.jsonl")
        try:
            first = path.open().readline()
            old = bool(first) and json.loads(first)["t"] < now - KEEP_S
        except Exception:
            old = False
        if old:
            keep = [s for s in _read_samples() if s["t"] >= now - KEEP_S]
            _write(path, "".join(json.dumps(s, separators=(",", ":")) + "\n" for s in keep) + line + "\n")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as f:
                f.write(line + "\n")
    return clean, None


def fresh(r=None, now=None, within=FRESH_JOB_S):
    r = r or latest()
    now = time.time() if now is None else now
    return bool(r) and now - r.get("received", 0) <= within


def cost(kwh, price):
    return round(kwh * price, 2) if kwh is not None and price else None


def kwh_between(samples, t0, t1):
    """Energy used between two times from samples: meter deltas when present, else integrated power."""
    s = [x for x in samples if t0 <= x["t"] <= t1]
    es = [x for x in s if x.get("e") is not None]
    if len(es) >= 2:
        return round(sum(max(0.0, b["e"] - a["e"]) for a, b in zip(es, es[1:])), 4)
    ps = [x for x in s if x.get("p") is not None]
    if len(ps) >= 2:
        return round(sum((a["p"] + b["p"]) / 2 * (b["t"] - a["t"]) for a, b in zip(ps, ps[1:])) / 3.6e6, 4)
    return None


def job_start(t0=None, now=None):
    """Call when a print starts: remember the meter value (None when there is no fresh reading)."""
    now = time.time() if now is None else now
    r = latest()
    e = r.get("energy_kwh") if fresh(r, now) else None
    try:
        _write(_file("plug_job.json"), json.dumps({"t0": t0 or now, "kwh": e}))
    except Exception:
        pass


def _job():
    try:
        return json.loads(_file("plug_job.json").read_text())
    except Exception:
        return None


def job_energy(t0=None, now=None):
    """kWh used by the current job so far (None = unknown). Meter delta, else sample fallback."""
    now = time.time() if now is None else now
    j = _job() or {}
    t0 = t0 or j.get("t0")
    r = latest()
    if j.get("kwh") is not None and fresh(r, now) and r.get("energy_kwh") is not None and r["energy_kwh"] >= j["kwh"]:
        return round(r["energy_kwh"] - j["kwh"], 4)
    return kwh_between(_read_samples(), t0, now) if t0 else None


def job_end(t0=None, now=None):
    """Log columns {kwh, cost} for a finished job ({} when no plug data). Clears the start marker."""
    now = time.time() if now is None else now
    try:
        k = job_energy(t0, now)
        r = latest() or {}
        price = r.get("price_per_kwh") or float(config.get().raw.get("price_per_kwh") or 0)
        try:
            _file("plug_job.json").unlink()
        except OSError:
            pass
        if k is None:
            return {}
        c = cost(k, price)
        return {"kwh": f"{k:.3f}", "cost": "" if c is None else f"{c:.2f}"}
    except Exception:
        return {}


def downsample(samples, n=300):
    if len(samples) <= n:
        return samples
    step = len(samples) / n
    return [samples[int(i * step)] for i in range(n)]


def api(printing=False, now=None):
    """GET /api/plug payload."""
    now = time.time() if now is None else now
    r = latest()
    out = {"reading": r, "stale": not fresh(r, now, STALE_S), "this_print_kwh": None, "this_print_cost": None}
    if r:
        out.update(r)
        out["stale"] = not fresh(r, now, STALE_S)
    if printing and r:
        k = job_energy(None, now)
        out["this_print_kwh"] = k
        out["this_print_cost"] = cost(k, r.get("price_per_kwh"))
    out["samples"] = [[x["t"], x.get("p")] for x in downsample([x for x in _read_samples() if x["t"] >= now - 6 * 3600])]
    return out


def brief(printing=False, now=None):
    """Small block for /api/state."""
    a = api(printing, now)
    return {"on": a.get("on"), "power_w": a.get("power_w"), "this_print_kwh": a["this_print_kwh"], "stale": a["stale"],
            "power_request": power_requested(now)}


# ---- power-on request: p3d can't switch the plug itself (no HA token here). It raises a flag in /api/state
# ("plug": {"power_request": true}); Home Assistant polls /api/state every 15 s and turns the plug on. ----
REQUEST_S = 180        # a request older than this is dropped (HA never answered)
BOOT_S = 8             # Marlin boot after the USB port appears


def request_power(now=None):
    _write(_file("power_request.json"), json.dumps({"t": now or time.time()}))


def clear_power_request():
    try:
        _file("power_request.json").unlink()
    except OSError:
        pass


def power_requested(now=None):
    try:
        t = json.loads(_file("power_request.json").read_text())["t"]
    except Exception:
        return False
    return (now or time.time()) - t < REQUEST_S


def known():
    """True when a plug has ever reported (else there is nothing to switch on)."""
    return latest() is not None


def power_on_and_wait(unplugged, timeout=120, poll=2.0, sleep=time.sleep):
    """Printer off: ask HA to switch the plug on, wait until unplugged() returns '' (USB port back), then let Marlin boot.
    Returns '' when the printer is up, else the reason. unplugged = runner.printer_unplugged."""
    why = unplugged()
    if not why or not known():
        return why
    request_power()
    config.notify("Turning the printer on", "Smart plug on, the print starts in about a minute.", "printer")
    t0 = time.time()
    try:
        while time.time() - t0 < timeout:
            sleep(poll)
            if not unplugged():
                sleep(BOOT_S)
                return ""
        return "the smart plug did not turn the printer on within 2 min (is Home Assistant up?). The job stays in the queue."
    finally:
        clear_power_request()
