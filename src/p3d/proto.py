"""Prototype versions: what changed, why, what it taught. <data_dir>/proto/<design>/{design.json, vNNN.json, src/vNNN.ext}.

`p3d make` / `p3d build` record a version after every good slice (same source, deps and parameters = same version, the job is added to it).
`p3d verdict` / `p3d rate` write the outcome back. Fit results live in fits.py, seam tools in seam.py.

  p3d proto new NAME --goal T --req T... --material petg     p3d proto list | show NAME
  p3d proto try NAME -D K=V... [--from vN] --note T          re-make from a version with overrides (never prints or queues)
  p3d proto learn NAME [vN] --learned T --lost T             p3d proto note NAME vN TEXT
  p3d proto diff NAME vA vB | restore NAME vN [--as FILE] | best NAME vN | fits NAME PARAM JOINT | import NAME FILE...
"""
import ast
import difflib
import hashlib
import json
import pathlib
import re
import shutil
import sys
import time

from . import config, fits

STATUS = ("draft", "printed", "pass", "fail", "best", "abandoned")
NAME_TAIL = re.compile(r"(_v\d+(_\w+)?|_rev\d+)$")


def root():
    return config.get().data / "proto"


def now():
    return time.strftime("%Y-%m-%d %H:%M")


def design_name(stem):
    """wallet_v14 / wallet_rev2 / wallet_v3_two_envelopes -> wallet."""
    return NAME_TAIL.sub("", stem) or stem


def sha256(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def _json(p, default=None):
    try:
        return json.loads(pathlib.Path(p).read_text())
    except (OSError, ValueError):
        return default


def _save(p, obj):
    p = pathlib.Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1, ensure_ascii=False) + "\n")


def fmt(v):
    return "-" if v is None else f"{v:g}" if isinstance(v, float) else str(v)


# ---------- designs and versions ----------

def load_design(name):
    d = _json(root() / name / "design.json")
    if d is None:
        sys.exit(f"no design {name}: p3d proto new {name}  (or p3d make/build NAME records one)")
    return d


def save_design(d):
    _save(root() / d["name"] / "design.json", d)


def ensure_design(name, material="", **kw):
    d = _json(root() / name / "design.json")
    if d is None:
        d = {"name": name, "goal": "", "requirements": [], "material": material or "", "fits": {}, "defaults": {}, "best": None,
             "created": now(), **kw}
        save_design(d)
    return d


def designs():
    return sorted(p.parent.name for p in root().glob("*/design.json")) if root().is_dir() else []


def versions(name):
    vs = [_json(p) for p in (root() / name).glob("v*.json")]
    return sorted((v for v in vs if v), key=lambda v: v["n"])


def vnum(tok):
    m = re.fullmatch(r"v?(\d+)", str(tok).strip().lower())
    if not m:
        sys.exit(f"version looks like v3, got {tok!r}")
    return int(m.group(1))


def get_version(name, tok):
    n = vnum(tok)
    v = _json(root() / name / f"v{n:03d}.json")
    if v is None:
        sys.exit(f"no version v{n} in {name} (p3d proto show {name})")
    return v


def save_version(v):
    _save(root() / v["design"] / f"v{v['n']:03d}.json", v)


# ---------- parameters ----------

def parse_val(s):
    s = str(s).strip()
    if re.fullmatch(r"[-+]?\d+", s):
        return int(s)
    try:
        return float(s)
    except ValueError:
        pass
    return s[1:-1] if len(s) > 1 and s[0] == s[-1] == '"' else s


def _scad_clean(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", text)


def scad_params(text):
    """Top-level `NAME = value;` assignments (module and function bodies skipped)."""
    out, depth, cur, q = {}, 0, [], None
    for ch in _scad_clean(text):
        if q or ch == '"':
            q = None if q and ch == q else '"'
            if depth == 0:
                cur.append(ch)
        elif ch == "{":
            cur, depth = ([] if depth == 0 else cur), depth + 1
        elif ch == "}":
            depth = max(depth - 1, 0)
            cur = [] if depth == 0 else cur
        elif depth == 0 and ch == ";":
            m = re.fullmatch(r"\s*(\$?[A-Za-z_]\w*)\s*=\s*(.+?)\s*", "".join(cur), re.S)
            if m:
                out[m.group(1)] = parse_val(re.sub(r"\s+", " ", m.group(2)))
            cur = []
        elif depth == 0:
            cur.append(ch)
    return out


def py_params(text):
    """UPPERCASE module-level constants of a build123d design (literals, or simple arithmetic on earlier constants)."""
    out = {}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return out
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            k = node.targets[0].id
            if k.isupper() and not k.startswith("_"):
                try:
                    out[k] = eval(compile(ast.Expression(node.value), "<const>", "eval"), {"__builtins__": {}}, dict(out))
                except Exception:
                    out[k] = ast.unparse(node.value)
    return out


def parse_params(path, defines=None):
    p = pathlib.Path(path)
    text = p.read_text(errors="replace")
    params = py_params(text) if p.suffix == ".py" else scad_params(text)
    for k, v in (defines or {}).items():
        params[k] = parse_val(v)
    return params


def parse_defines(items):
    """['K=V', ...] -> {K: 'V'}"""
    out = {}
    for it in items or []:
        k, sep, v = str(it).partition("=")
        if not sep or not k.strip():
            sys.exit(f"-D wants NAME=VALUE, got {it!r}")
        out[k.strip()] = v.strip()
    return out


def scad_deps(path):
    """{name as written: sha256} for use<> / include<> files that exist next to the source."""
    p = pathlib.Path(path)
    if p.suffix != ".scad":
        return {}
    out = {}
    for name in re.findall(r"^\s*(?:use|include)\s*<([^>]+)>", _scad_clean(p.read_text(errors="replace")), re.M):
        f = (p.parent / name)
        if f.is_file():
            out[name] = sha256(f)
    return out


def changes(old, new):
    return {k: [old.get(k), new.get(k)] for k in {**old, **new} if old.get(k) != new.get(k)}


def header_note(text, ext):
    """First comment lines of an old source file (scad // or /* */, py docstring or #)."""
    if ext == ".py":
        try:
            doc = ast.get_docstring(ast.parse(text))
            if doc:
                return doc.strip().splitlines()[0][:160]
        except SyntaxError:
            pass
    m = re.match(r"\s*/\*+(.*?)\*/", text, re.S)
    if m and ext != ".py":
        lines = [x.strip(" */") for x in m.group(1).splitlines()]
    else:
        lines = []
        for ln in text.splitlines():
            if ln.startswith(("//", "#")):
                lines.append(ln.lstrip("/# ").strip())
            elif ln.strip() or lines:
                break
    return " ".join(x for x in lines if x)[:160]


# ---------- recording ----------

def _source_label(src):
    src = pathlib.Path(src).resolve()
    try:
        return str(src.relative_to(config.get().models.resolve()))
    except ValueError:
        return str(src)


def record(src, defines=None, design=None, note="", job=None, settings=None, parent=None, label=None, created=None, dedupe=True):
    """Record `src` (+ -D defines) as a version of `design`. Returns (version, is_new). Same sha+deps+params as the latest = same version."""
    src = pathlib.Path(src)
    design = design or design_name(src.stem)
    settings = settings or {}
    ensure_design(design, settings.get("filament", ""))
    vs = versions(design)
    defines = dict(defines or {})
    params, deps, sh = parse_params(src, defines), scad_deps(src), sha256(src)
    last = vs[-1] if vs else None
    if dedupe and last and (last["sha256"], last["deps"], last["params"]) == (sh, deps, params):
        if job and job not in last["jobs"]:
            last["jobs"].append(job)
        if note and not last["note"]:
            last["note"] = note
        save_version(last)
        return last, False
    base = get_version(design, parent) if parent else last
    n = (last["n"] if last else 0) + 1
    ext = src.suffix
    v = {"id": f"v{n}", "design": design, "n": n, "parent": base["id"] if base else None, "created": created or now(),
         "source": label or _source_label(src), "snapshot": f"src/v{n:03d}{ext}", "sha256": sh, "deps": deps, "params": params,
         "defines": defines, "param_changes": changes(base["params"], params) if base else {}, "note": note or "", "jobs": [job] if job else [],
         "settings": settings, "verdict": "", "rating": None, "issues": [], "learned": [], "lost": [], "status": "draft"}
    snap = root() / design / v["snapshot"]
    snap.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, snap)
    save_version(v)
    return v, True


def record_make(a, src, final):
    """Hook for make/build after a good slice. Never raises: recording must not break a slice. Returns the version or None."""
    try:
        job_dir = pathlib.Path(final).parent
        jf = job_dir / "job.json"
        meta = _json(jf, {})
        v, new = record(src, parse_defines(getattr(a, "D", None)), getattr(a, "design", None), getattr(a, "note", None) or "", job_dir.name,
                        meta.get("settings", {}), getattr(a, "proto_from", None), getattr(a, "proto_src", None))
        meta["proto"] = f"{v['design']}/{v['id']}"
        _save(jf, meta)
        print(f"proto: {meta['proto']} ({'new version' if new else 'same as the latest, job added'})" + ("" if v["note"] else "  no note: --note TEXT"))
        d = load_design(v["design"])
        for w in fits.check(d, v["params"], meta.get("settings", {}).get("filament", "")):
            print(w)
        return v
    except (Exception, SystemExit) as e:
        print(f"proto: not recorded ({e})", file=sys.stderr)
        return None


# ---------- outcome hooks (verdict / rate / log) ----------

def find_by_job(job_id):
    for name in designs():
        for v in versions(name):
            if job_id in v["jobs"]:
                return v
    return None


def _update(job_id, fn):
    try:
        v = find_by_job(job_id)
        if v:
            fn(v)
            save_version(v)
    except Exception:
        pass


def on_printed(job_id):
    _update(job_id, lambda v: v.update(status="printed") if v["status"] == "draft" else None)


def on_verdict(job_id, verdict, tags=None, note=""):
    def f(v):
        v["verdict"] = verdict
        v["status"] = v["status"] if v["status"] in ("best", "abandoned") and verdict == "pass" else verdict
        v["issues"] = sorted(set(v["issues"]) | set(tags or []))
    _update(job_id, f)


def on_rated(job_id, rating, issues):
    def f(v):
        if rating is not None:
            v["rating"] = int(rating)
        if issues:
            v["issues"] = sorted(set(v["issues"]) | set(issues))
    _update(job_id, f)


# ---------- try ----------

def _abs_source(v):
    p = pathlib.Path(v["source"])
    return p if p.is_absolute() else config.get().models / p


def _materialize(design, base, defines, n):
    """Write the snapshot of `base` next to its original source (so use<> still resolves) as DESIGN_tryN.EXT. Returns (path, defines to pass)."""
    snap = root() / design / base["snapshot"]
    text = snap.read_text()
    orig = _abs_source(base)
    work = (orig.parent if orig.parent.is_dir() else root() / design / "work") / f"{design}_try{n}{snap.suffix}"
    work.parent.mkdir(parents=True, exist_ok=True)
    if snap.suffix == ".py":     # build123d designs: overrides rewrite the UPPERCASE constants
        for k, val in defines.items():
            text, n = re.subn(rf"^({re.escape(k)}\s*=\s*)[^\n]*$", lambda m: f"{m.group(1)}{val}", text, count=1, flags=re.M)
            if not n:
                sys.exit(f"{k} is not a module-level constant in {base['id']}")
        defines = {}
    work.write_text(text)
    return work, defines


def try_version(design, defines=None, note="", from_v=None, opts=None):
    """Make a new version from an old one with -D overrides: same slice settings as its last job unless `opts` override. Never prints or queues."""
    import argparse

    from . import cli, printlog, shapecmds
    d = load_design(design)
    vs = versions(design)
    if not vs:
        sys.exit(f"{design} has no versions yet: p3d make/build NAME --design {design}, or p3d proto import {design} FILE...")
    base = get_version(design, from_v) if from_v else vs[-1]
    st = dict(base.get("settings") or {})
    o = {k: v for k, v in (opts or {}).items() if v not in (None, False)}
    merged = {**base.get("defines", {}), **{k: str(v) for k, v in (defines or {}).items()}}
    work, merged = _materialize(design, base, merged, vs[-1]["n"] + 1)
    is_scad = work.suffix == ".scad"
    a = argparse.Namespace(
        name=str(work), D=[f"{k}={v}" for k, v in merged.items()] if is_scad else None, multi=False, force=False, auto_orient=False,
        quality=o.get("quality", st.get("quality", "standard")), filament=o.get("filament", st.get("filament") or cli.default_filament()),
        supports=o.get("supports", st.get("supports", False)), brim=o.get("brim", st.get("brim", False)), walls=o.get("walls", st.get("walls")),
        infill=o.get("infill", st.get("infill")), orient=o.get("orient", not st.get("keep_orient", True)),
        seam=o.get("seam", st.get("seam")), looks=o.get("looks", st.get("looks", False)),
        design=design, note=note, proto_from=base["id"], proto_src=base["source"])
    try:
        final, shot = (cli.cmd_make if is_scad else shapecmds.cmd_build)(a)
    finally:
        work.unlink(missing_ok=True)
    job_dir = pathlib.Path(final).parent
    ref = (_json(job_dir / "job.json", {})).get("proto", "")
    v = get_version(design, ref.split("/")[-1]) if ref else None
    info = printlog.gcode_info(final)
    from .shot import _warning
    return {"version": ref, "job": job_dir.name, "minutes": info.get("est_min"), "grams": info.get("grams"),
            "warnings": [w for w in [_warning(job_dir)] if w],
            "fit_warnings": fits.check(d, v["params"], a.filament) if v else [], "shot": str(shot)}


# ---------- commands ----------

def vline(v):
    par = f" <- {v['parent']}" if v["parent"] else ""
    ch = ", ".join(f"{k} {fmt(o)}->{fmt(n)}" for k, (o, n) in list(v["param_changes"].items())[:6])
    st = v["status"] + (f" {v['rating']}" if v.get("rating") else "")
    return f"{v['id'] + par:11} {v['created'][5:10]}  {st:8} {ch}  " + (f"\"{v['note']}\"" if v["note"] else "(no note)")


def summary(name):
    d, vs = load_design(name), versions(name)
    return {**d, "versions": [vline(v) for v in vs], "no_note": [v["id"] for v in vs if not v["note"]]}


def cmd_show(name):
    s = summary(name)
    print(f"{s['name']}: {s['goal'] or '(no goal)'}  [{s['material'] or 'any material'}]" + (f"  best {s['best']}" if s["best"] else ""))
    for r in s["requirements"]:
        print(f"  req: {r}")
    if s["fits"]:
        print("  fits: " + ", ".join(f"{p}={j}" for p, j in s["fits"].items()))
    for v, line in zip(versions(name), s["versions"], strict=True):
        print(("* " if v["id"] == s["best"] else "  ") + line)
        for t in v["learned"]:
            print(f"      + {t}")
        for t in v["lost"]:
            print(f"      - {t}")
    if s["no_note"]:
        print(f"no note on {', '.join(s['no_note'])}: p3d proto note {name} vN TEXT")


def cmd_diff(name, a, b):
    va, vb = get_version(name, a), get_version(name, b)
    print(f"{va['id']} -> {vb['id']}")
    ch = changes(va["params"], vb["params"])
    for k, (o, n) in ch.items():
        print(f"  {k:16} {fmt(o):>10} -> {fmt(n)}")
    print(f"  ({len(vb['params']) - len(ch)} params unchanged)" if ch or vb["params"] else "  (no params)")
    ta = (root() / name / va["snapshot"]).read_text().splitlines()
    tb = (root() / name / vb["snapshot"]).read_text().splitlines()
    print("\n".join(difflib.unified_diff(ta, tb, va["id"], vb["id"], lineterm="", n=2)) or "source identical (only parameters differ)")


def cmd_restore(name, tok, as_file=None, force=False):
    v = get_version(name, tok)
    snap = root() / name / v["snapshot"]
    sub = "py" if snap.suffix == ".py" else "scad"
    target = pathlib.Path(as_file).expanduser() if as_file else pathlib.Path(f"{name}_{v['id']}{snap.suffix}")
    target = target if target.suffix else target.with_suffix(snap.suffix)
    if not target.is_absolute() and target.parent == pathlib.Path("."):
        target = config.get().models / sub / target
    if target.exists() and not force:
        sys.exit(f"{target} exists: pick another name with --as, or --force to overwrite")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snap, target)
    print(f"restored {name} {v['id']} -> {target}" + (f"  (built with -D {' -D '.join(f'{k}={x}' for k, x in v['defines'].items())})" if v.get("defines") else ""))


def set_best(name, tok):
    d, v = load_design(name), get_version(name, tok)
    for o in versions(name):
        if o["status"] == "best" and o["id"] != v["id"]:
            o["status"] = "pass"
            save_version(o)
    v["status"], d["best"] = "best", v["id"]
    save_version(v)
    save_design(d)
    return v


def learn(name, tok, learned=(), lost=()):
    v = get_version(name, tok) if tok else (versions(name) or [None])[-1]
    if not v:
        sys.exit(f"{name} has no versions yet")
    v["learned"] += [t for t in learned if t not in v["learned"]]
    v["lost"] += [t for t in lost if t not in v["lost"]]
    save_version(v)
    return v


def set_note(name, tok, text):
    v = get_version(name, tok)
    v["note"] = text
    save_version(v)
    return v


def new_design(name, goal="", reqs=(), material=""):
    if (root() / name / "design.json").exists():
        d = load_design(name)
        d.update({k: x for k, x in (("goal", goal), ("material", material)) if x})
        d["requirements"] += [r for r in reqs if r not in d["requirements"]]
        save_design(d)
        return d
    return ensure_design(name, material.lower(), goal=goal, requirements=list(reqs))


def map_fit(name, param, joint):
    d = load_design(name)
    d["fits"][param] = joint
    save_design(d)
    return d


def import_files(name, files):
    """Backfill versions v1..vN from old source files, in the order given (no jobs). Note = the file's header comment."""
    out, prev = [], None
    for f in files:
        p = pathlib.Path(f).expanduser()
        if not p.is_file():
            sys.exit(f"no such file: {p}")
        text = p.read_text(errors="replace")
        v, _ = record(p, design=name, note=header_note(text, p.suffix), created=time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime)),
                      dedupe=False, parent=prev)
        prev = v["id"]
        out.append(v)
    return out


def cmd_proto(a):
    act, args = a.action, list(a.args)
    need = {"new": 1, "show": 1, "try": 1, "learn": 1, "diff": 3, "restore": 2, "best": 2, "fits": 3, "note": 3, "import": 2}
    if len(args) < need.get(act, 0):
        sys.exit(f"p3d proto {act}: " + {"new": "NAME", "show": "NAME", "try": "NAME", "learn": "NAME [vN]", "diff": "NAME vA vB", "restore": "NAME vN",
                                          "best": "NAME vN", "fits": "NAME PARAM JOINT", "note": "NAME vN TEXT", "import": "NAME FILE..."}[act])
    if act == "list":
        for n in designs():
            d, vs = load_design(n), versions(n)
            print(f"{n:20} {len(vs):3} versions  best {d['best'] or '-':5} last {vs[-1]['status'] if vs else '-':8} {d['goal'][:60]}")
        if not designs():
            print("no designs yet: p3d proto new NAME, or p3d make/build NAME records one")
    elif act == "new":
        d = new_design(args[0], a.goal or "", a.req or [], a.material or "")
        print(f"design {d['name']}: {d['goal'] or '(no goal)'}, {len(d['requirements'])} requirements")
    elif act == "show":
        cmd_show(args[0])
    elif act == "try":
        opts = {k: getattr(a, k, None) for k in ("quality", "filament", "supports", "brim", "walls", "infill", "orient", "seam", "looks")}
        if not a.note:
            print("tip: add --note TEXT (what changed and why)", file=sys.stderr)
        r = try_version(args[0], parse_defines(a.D), a.note or "", a.from_v, opts)
        print(f"try: {r['version']}  {r['minutes']} min, {r['grams']} g  job {r['job']}  shot {r['shot']}")
    elif act == "learn":
        if not (a.learned or a.lost):
            sys.exit("p3d proto learn NAME [vN] --learned TEXT --lost TEXT")
        v = learn(args[0], args[1] if len(args) > 1 else None, a.learned or [], a.lost or [])
        print(f"{v['id']}: {len(v['learned'])} learned, {len(v['lost'])} lost")
    elif act == "diff":
        cmd_diff(*args[:3])
    elif act == "restore":
        cmd_restore(args[0], args[1], a.as_file, a.force)
    elif act == "best":
        print(f"{args[0]}: best is {set_best(args[0], args[1])['id']}")
    elif act == "fits":
        d = map_fit(*args[:3])
        print(f"{d['name']}: " + ", ".join(f"{p}={j}" for p, j in d["fits"].items()))
    elif act == "note":
        v = set_note(args[0], args[1], " ".join(args[2:]))
        print(f"{v['id']}: {v['note']}")
    elif act == "import":
        for v in import_files(args[0], args[1:]):
            print(vline(v))


def commands(A):
    from . import seam
    quality = A("-q", "--quality", choices=["draft", "standard", "fine"])
    return [
        ("proto", cmd_proto, "prototype versions: new | list | show | try | learn | note | diff | restore | best | fits | import (p3d proto -h)",
         [A("action", choices=["new", "list", "show", "try", "learn", "note", "diff", "restore", "best", "fits", "import"], nargs="?", default="list"),
          A("args", nargs="*", help="new/show/try NAME | learn NAME [vN] | diff NAME vA vB | restore/best NAME vN | fits NAME PARAM JOINT | note NAME vN TEXT | import NAME FILE..."),
          A("--goal"), A("--req", action="append", help="requirement; repeat"), A("--material"),
          A("-D", action="append", metavar="K=V", help="try: parameter override; repeat"), A("--from", dest="from_v", metavar="vN", help="try: start from this version"),
          A("--note", help="try: what changed and why"), A("--learned", action="append"), A("--lost", action="append"),
          A("--as", dest="as_file", help="restore: new file name"), A("--force", action="store_true", help="restore: overwrite"),
          quality, A("-f", "--filament", choices=["pla", "petg", "tpu"]), A("--supports", action="store_true"),
          A("--brim", nargs="?", const=True, type=float, default=None, metavar="MM"), A("--walls", type=int), A("--infill", type=int),
          A("--orient", action="store_true", help="try: let the slicer auto-rotate"),
          A("--seam", choices=list(seam.POSITIONS)), A("--looks", action="store_true", help="seam back + scarf joint")]),
        ("fit", fits.cmd_fit, "fit memory: add JOINT VALUE tight|good|loose|fail | lookup [JOINT] [--material petg]",
         [A("action", choices=["add", "lookup"], nargs="?", default="lookup"), A("args", nargs="*"), A("--material"), A("--design"), A("--version"), A("--note")]),
        ("seam", seam.cmd_seam, "JPG of where each layer's outer wall starts (top + 2 side views)",
         [A("job", nargs="?", default="last", help="job id, part of its name, folder or G-code (default: the newest)"), A("-o", "--out")]),
        ("mcp", cmd_mcp, "run the MCP server (stdio) so an AI assistant can use proto/fit/seam as tools; needs p3d[mcp]", []),
    ]


def cmd_mcp(_):
    from . import mcpserver
    mcpserver.serve()
