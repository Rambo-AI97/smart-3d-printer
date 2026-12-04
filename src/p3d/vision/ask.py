"""Local vision model (Ollama) yes/no questions. A tie-breaker only: answers are logged, code decides.

Measured on a first real frame: qwen3.5:9b answered objects=no, spaghetti=yes, both wrong. Never trust it alone.
"""
from __future__ import annotations

import base64
import json
import time
import urllib.request

from .. import config
from . import decode, encode, geom

OLLAMA = "http://127.0.0.1:11434"


def model_name():
    return str(config.get().raw.get("camera_model") or "")


def ask(jpeg, question, keys, timeout=60.0):
    """Ask the model about one frame. Returns {key: bool|None, "raw": text, "model": name, "secs": n} or None when off/unreachable.
    The answer is requested as JSON with the given boolean keys."""
    name = model_name()
    if not name or not jpeg:
        return None
    im = decode(jpeg)
    if im is None:
        return None
    if im.width > 768:
        im = im.resize((768, round(im.height * 768 / im.width)))
    prompt = f'{question}\nAnswer ONLY with JSON like {{{", ".join(chr(34) + k + chr(34) + ": true|false" for k in keys)}}}.'
    body = {"model": name, "prompt": prompt, "images": [base64.b64encode(encode(im)).decode()], "stream": False, "think": False,
            "format": "json", "options": {"temperature": 0}}
    t0 = time.time()
    try:
        req = urllib.request.Request(OLLAMA + "/api/generate", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = str(json.loads(r.read()).get("response", ""))
    except Exception:
        return None
    out = {"raw": txt[:300], "model": name, "secs": round(time.time() - t0, 1)}
    try:
        j = json.loads(txt)
    except Exception:
        j = {}
    for k in keys:
        v = j.get(k)
        out[k] = v if isinstance(v, bool) else None
    return out


def log(kind, ctx, answer, verdict):
    """Append one benchmark row (model answer next to what the code decided)."""
    try:
        d = geom.store_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "model_log.jsonl", "a") as f:
            f.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), "kind": kind, "ctx": ctx, "model": answer, "code": verdict}) + "\n")
    except Exception:
        pass


def bed_objects(jpeg):
    return ask(jpeg, "This is a camera picture of a 3D printer bed. Is there any object, print, tool or debris lying on the bed plate?", ["objects"])


def failure(jpeg):
    return ask(jpeg, "This is a camera picture of a 3D print in progress. Is there tangled loose filament (spaghetti) or has the printed part come off its place on the bed?",
               ["spaghetti", "detached"])
