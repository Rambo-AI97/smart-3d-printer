"""Prototype versions, fit memory, seam keys and the MCP tool functions. Fake slicer and fake OpenSCAD: no real tools needed."""
import json
import stat
import sys

import pytest

from p3d import cli, config, fits, mcpserver, proto, seam, tracker

FAKE_ORCA = f"""#!{sys.executable}
import json, os, sys
a = sys.argv
proc = json.load(open(a[a.index("--load-settings") + 1].split(";")[1]))
out = a[a.index("--outputdir") + 1]
model = a[-1]
valid = {{"aligned", "back", "nearest", "random"}}   # like Orca: an unknown seam_position is silently ignored
pos = proc.get("seam_position") if proc.get("seam_position") in valid else "aligned"
g = ["; total layer number: 3", "; estimated printing time (normal mode) = 9m 0s", "; total filament used [g] = 2.5", "; filament_type = PLA",
     "; layer_height = 0.2", "G28"]
for i in range(1, 4):
    g += [";LAYER_CHANGE", f";Z:{{i * 0.2:g}}", "G1 X20 Y%d F12000" % (10 + i), ";TYPE:Outer wall", "G1 X30 Y%d E1" % (10 + i), "G1 X30 Y30 E2", "G1 X20 Y30 E3", "G1 X20 Y%d E4" % (10 + i)]
g += ["; CONFIG_BLOCK_START", "; seam_position = " + pos, "; seam_slope_type = " + proc.get("seam_slope_type", "none"),
      "; seam_slope_conditional = " + proc.get("seam_slope_conditional", "0"), "; CONFIG_BLOCK_END"]
stem = os.path.splitext(os.path.basename(model))[0]
open(os.path.join(out, stem + ".gcode"), "w").write("\\n".join(g) + "\\n")
json.dump({{"return_code": 0}}, open(os.path.join(out, "result.json"), "w"))
"""

FAKE_SCAD = f"""#!{sys.executable}
import sys
a = sys.argv
o = a[a.index("-o") + 1]
if o.endswith(".stl"):
    open(o, "w").write("solid x\\nendsolid\\n")
elif o.endswith(".png"):
    from PIL import Image
    Image.new("RGB", (40, 40), (90, 90, 200)).save(o)
"""

SCAD = """// Clip: holds a card
GAP = 2.1;   // slot
W = 20;
NAME = "clip";
include <lib.scad>
module body(h = 5) { cube([W, 10, h]); }
function f(x) = x * 2;
difference() { body(); translate([2, 2, -1]) cube([W - 4, GAP, 8]); }
"""


def tool(path, text):
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture
def env(tmp_path):
    models = tmp_path / "models"
    (models / "scad").mkdir(parents=True)
    (models / "scad" / "lib.scad").write_text("// helper\n")
    (models / "scad" / "clip_v1.scad").write_text(SCAD)
    orca, scad = tool(tmp_path / "fake-orca", FAKE_ORCA), tool(tmp_path / "fake-scad", FAKE_SCAD)
    config.CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    config.CONFIG_FILE.write_text(f'models_dir = "{models}"\norca_slicer = "{orca}"\nopenscad = "{scad}"\nfilament = "pla"\n')
    config.reset()
    return models


def run(*argv):
    cli.main(list(argv))


# ---------- parsing and recording ----------

def test_scad_params_top_level_only():
    p = proto.scad_params(SCAD + "/* X = 9; */\n")
    assert p == {"GAP": 2.1, "W": 20, "NAME": "clip"}   # module/function bodies, comments and calls are not parameters


def test_py_params_uppercase_constants():
    p = proto.py_params("GAP = 2.1\nW = GAP * 2\nname = 'x'\n_PRIV = 1\nLABEL = 'a'\nBAD = foo()\n")
    assert p == {"GAP": 2.1, "W": 4.2, "LABEL": "a", "BAD": "foo()"}


def test_design_name_strips_version_tails():
    assert [proto.design_name(s) for s in ("wallet_v14", "wallet_rev2", "wallet_v3_two_envelopes", "wallet", "my_v2_thing")] == \
        ["wallet", "wallet", "wallet", "wallet", "my"]


def test_record_dedupe_and_param_changes(env):
    src = env / "scad" / "clip_v1.scad"
    v1, new = proto.record(src, job="j1", note="first")
    assert new and v1["id"] == "v1" and v1["parent"] is None and v1["deps"].keys() == {"lib.scad"} and v1["source"] == "scad/clip_v1.scad"
    assert len(v1["sha256"]) == 64 and (proto.root() / "clip/src/v001.scad").read_text() == SCAD
    same, new = proto.record(src, job="j2")
    assert not new and same["jobs"] == ["j1", "j2"]
    v2, new = proto.record(src, defines={"GAP": "1.9"}, job="j3", note="tighter")
    assert new and v2["parent"] == "v1" and v2["params"]["GAP"] == 1.9 and v2["param_changes"] == {"GAP": [2.1, 1.9]}
    (env / "scad" / "lib.scad").write_text("// changed helper\n")
    v3, new = proto.record(src, defines={"GAP": "1.9"})
    assert new and v3["parent"] == "v2" and v3["param_changes"] == {}   # a dependency change alone is a new version


def test_record_never_breaks_make(env, capsys):
    a = type("A", (), {"D": None, "design": None, "note": None})()
    assert proto.record_make(a, env / "scad" / "missing.scad", env / "nowhere" / "x.gcode") is None
    assert "not recorded" in capsys.readouterr().err


# ---------- make / try / verdict ----------

def test_make_records_version_and_links_job(env, capsys):
    run("make", "clip_v1", "--note", "first hook", "-D", "GAP=2.4", "-f", "pla")
    out = capsys.readouterr().out
    assert "proto: clip/v1 (new version)" in out
    v = proto.get_version("clip", "v1")
    assert v["params"]["GAP"] == 2.4 and v["defines"] == {"GAP": "2.4"} and v["note"] == "first hook" and len(v["jobs"]) == 1
    job = config.get().jobs / v["jobs"][0]
    assert json.loads((job / "job.json").read_text())["proto"] == "clip/v1"
    run("make", "clip_v1", "-D", "GAP=2.4")
    assert proto.versions("clip")[0]["jobs"].__len__() == 2 and len(proto.versions("clip")) == 1


def test_try_overrides_inherits_settings_and_leaves_no_work_file(env, capsys):
    run("make", "clip_v1", "-q", "fine", "--walls", "4", "--note", "base")
    r = proto.try_version("clip", {"GAP": 1.9}, "tighter", opts={"seam": "back"})
    v2 = proto.get_version("clip", "v2")
    assert r["version"] == "clip/v2" and v2["parent"] == "v1" and v2["params"]["GAP"] == 1.9 and v2["note"] == "tighter"
    assert v2["settings"]["quality"] == "fine" and v2["settings"]["walls"] == 4 and v2["settings"]["seam"] == "back"
    assert r["minutes"] == 9.0 and r["grams"] == "2.5" and r["shot"].endswith(".jpg")
    assert not list((env / "scad").glob("clip_try*.scad"))
    r3 = proto.try_version("clip", {"W": 30}, "wider, from v1", from_v="v1")
    v3 = proto.get_version("clip", r3["version"].split("/")[1])
    assert v3["parent"] == "v1" and v3["params"]["GAP"] == 2.1 and v3["params"]["W"] == 30


def test_try_cli_never_queues_or_prints(env, capsys, monkeypatch):
    from p3d import runner
    monkeypatch.setattr(runner, "start", lambda *a, **k: pytest.fail("try must not print"))
    monkeypatch.setattr(runner, "cmd_queue", lambda *a, **k: pytest.fail("try must not queue"))
    run("make", "clip_v1", "--note", "base")
    run("proto", "try", "clip", "-D", "GAP=2.0", "--note", "n")
    assert "try: clip/v2" in capsys.readouterr().out


def test_verdict_and_rate_update_the_version(env):
    from p3d import printlog
    run("make", "clip_v1", "--note", "base")
    v = proto.get_version("clip", "v1")
    job = v["jobs"][0]
    gcode = config.get().jobs / job / "clip_v1.gcode"
    printlog.log_job(gcode, "done", 9)
    assert proto.get_version("clip", "v1")["status"] == "printed"
    tracker.set_verdict("last", "fail", "seam,fit", "gap too tight")
    v = proto.get_version("clip", "v1")
    assert v["status"] == "fail" and v["verdict"] == "fail" and v["issues"] == ["fit", "seam"]
    printlog.cmd_rate(4, "looks", None, None)
    v = proto.get_version("clip", "v1")
    assert v["rating"] == 4 and "looks" in v["issues"]
    tracker.set_verdict("last", "pass")
    assert proto.get_version("clip", "v1")["status"] == "pass"


# ---------- commands ----------

def test_show_format_learn_best_note_and_missing_note_flag(env, capsys):
    run("make", "clip_v1", "--note", "two envelopes")
    run("proto", "try", "clip", "-D", "GAP=1.9", "-D", "W=24")
    capsys.readouterr()
    run("proto", "learn", "clip", "v1", "--learned", "slot works", "--lost", "no stop")
    run("proto", "best", "clip", "v1")
    run("proto", "show", "clip")
    out = capsys.readouterr().out
    assert '"two envelopes"' in out and "v2 <- v1" in out and "GAP 2.1->1.9, W 20->24" in out and "(no note)" in out
    assert "+ slot works" in out and "- no stop" in out and "no note on v2" in out and "* v1" in out
    run("proto", "note", "clip", "v2", "narrower slot")
    assert proto.get_version("clip", "v2")["note"] == "narrower slot"
    run("proto", "list")
    assert "clip" in capsys.readouterr().out


def test_diff_restore_and_no_overwrite(env, capsys):
    run("make", "clip_v1", "--note", "a")
    (env / "scad" / "clip_v1.scad").write_text(SCAD.replace("cube([W - 4", "cube([W - 6"))
    run("make", "clip_v1", "--note", "b")
    capsys.readouterr()
    run("proto", "diff", "clip", "v1", "v2")
    out = capsys.readouterr().out
    assert "-difference" in out and "+difference" in out
    run("proto", "restore", "clip", "v1", "--as", "clip_old")
    assert (env / "scad" / "clip_old.scad").read_text() == SCAD
    with pytest.raises(SystemExit):
        run("proto", "restore", "clip", "v1", "--as", "clip_old")
    run("proto", "restore", "clip", "v2", "--as", "clip_old", "--force")
    assert "W - 6" in (env / "scad" / "clip_old.scad").read_text()


def test_import_backfills_in_order_with_header_note(env, tmp_path):
    files = []
    for i, gap in enumerate((3.3, 2.7, 2.1), start=3):
        f = tmp_path / f"wallet_v{i}.scad"
        f.write_text(f"// wallet v{i}: gap {gap}\nGAP = {gap};\n")
        files.append(f)
    run("proto", "import", "wallet", *map(str, files))
    vs = proto.versions("wallet")
    assert [v["id"] for v in vs] == ["v1", "v2", "v3"] and [v["parent"] for v in vs] == [None, "v1", "v2"]
    assert vs[0]["note"] == "wallet v3: gap 3.3" and vs[2]["param_changes"] == {"GAP": [2.7, 2.1]} and not vs[1]["jobs"]


# ---------- fits ----------

def test_fit_lookup_recommendation_and_warning(env, capsys):
    for val, res in ((2.0, "tight"), (2.4, "good"), (2.6, "good"), (3.5, "loose")):
        run("fit", "add", "card_gap", str(val), res, "--material", "pla", "--design", "wallet", "--version", "v9")
    run("fit", "add", "card_gap", "1.0", "tight", "--material", "petg")
    capsys.readouterr()
    run("fit", "lookup", "card_gap", "--material", "pla")
    out = capsys.readouterr().out
    assert "good 2.4-2.6 (2 rows); tight at 2; loose at 3.5" in out
    d = proto.new_design("clip", material="pla")
    proto.map_fit("clip", "GAP", "card_gap")
    d = proto.load_design("clip")
    assert fits.check(d, {"GAP": 1.9}, "pla")[0].startswith("FIT: GAP=1.9 (card_gap, pla) is tight at 2")
    assert fits.check(d, {"GAP": 2.0}, "pla")           # at the known tight value
    assert not fits.check(d, {"GAP": 2.5}, "pla") and not fits.check(d, {"GAP": 3.0}, "pla")
    assert fits.check(d, {"GAP": 1.0}, "petg") and not fits.check(d, {"GAP": 1.5}, "tpu")
    run("make", "clip_v1", "-D", "GAP=1.9", "-f", "pla")
    assert "FIT: GAP=1.9" in capsys.readouterr().out


def test_fit_rejects_bad_result(env):
    with pytest.raises(SystemExit):
        run("fit", "add", "card_gap", "2", "snug")


# ---------- seam ----------

def test_seam_keys_reach_orca_and_job_settings(env):
    assert seam.settings() == {}
    assert seam.settings("nearest") == {"seam_position": "nearest"}
    assert seam.settings(looks=True) == {"seam_position": "back", "seam_slope_type": "external", "seam_slope_conditional": "1"}
    assert seam.settings("random", True)["seam_position"] == "random"
    stl = env / "x.stl"
    stl.write_text("solid x\nendsolid\n")
    out, final, info = cli.slice_model(stl, keep_orient=True, seam="back", looks=True)
    proc = json.loads((out / "process.json").read_text())
    assert proc["seam_position"] == "back" and proc["seam_slope_type"] == "external" and proc["seam_slope_conditional"] == "1"
    assert json.loads((out / "job.json").read_text())["settings"]["seam"] == "back"
    assert json.loads((out / "job.json").read_text())["settings"]["looks"] is True
    assert info["seam_problems"] == []
    assert "; seam_position = back" in final.read_text()


def test_seam_value_orca_ignores_is_reported(env, capsys):
    assert seam.verify(_gcode(env, "aligned"), {"seam_position": "rear"}) == ["seam_position = rear was not applied (Orca wrote aligned)"]
    with pytest.raises(SystemExit):
        seam.settings("rear")


def _gcode(env, pos):
    g = env / "t.gcode"
    g.write_text(f"; CONFIG_BLOCK_START\n; seam_position = {pos}\n; CONFIG_BLOCK_END\n")
    return g


def test_seam_picture(env, capsys):
    run("make", "clip_v1", "--looks")
    capsys.readouterr()
    run("seam", "last")
    out = capsys.readouterr().out.strip()
    assert out.startswith("seam:") and out.endswith(".jpg") and "shots" in out
    pts, _ = seam.starts(next(config.get().jobs.glob("*/*.gcode")))
    assert [p[0] for p in pts] == [0.2, 0.4, 0.6] and pts[0][1:] == (20.0, 11.0)


def test_rate_tags_have_advice():
    from p3d import insights, printlog
    for t in ("seam", "fit", "function", "strength", "looks"):
        assert t in printlog.ISSUES and insights.ADVICE[t]
    assert "--looks" in insights.ADVICE["seam"] and "p3d seam" in insights.ADVICE["seam"] and "p3d fit lookup" in insights.ADVICE["fit"]


# ---------- MCP tool functions (no server needed) ----------

def test_mcp_tools_plain_functions(env):
    assert mcpserver.proto_list() == []
    mcpserver.proto_new("clip", "holds a card", ["fits 2 mm"], "pla")
    run("make", "clip_v1", "--note", "base")
    assert mcpserver.proto_list()[0]["versions"] == 1
    shown = mcpserver.proto_show("clip")
    assert shown["goal"] == "holds a card" and len(shown["versions"]) == 1
    assert mcpserver.proto_version("clip", "v1")["params"]["GAP"] == 2.1
    r = mcpserver.proto_try("clip", {"GAP": 1.8}, "tighter", looks=True)
    assert r["version"] == "clip/v2" and r["minutes"] == 9.0 and r["shot"].endswith(".jpg") and "fit_warnings" in r
    assert mcpserver.proto_learn("clip", "v1", ["a"], ["b"])["learned"] == ["a"]
    assert mcpserver.proto_note("clip", "v1", "new note")["note"] == "new note"
    assert mcpserver.fit_add("pin_hole", 0.2, "good", "pla")["result"] == "good"
    assert "good 0.2" in mcpserver.fit_lookup("pin_hole", "pla")["recommendation"]
    assert mcpserver.seam_shot("last")["shot"].endswith(".jpg")
    assert "error" in mcpserver.proto_show("nope")


def test_mcp_server_registers_tools(env):
    pytest.importorskip("mcp")
    import asyncio
    app = mcpserver.server_class()("p3d")
    for t in mcpserver.TOOLS:
        app.tool()(t)
    names = {t.name for t in asyncio.run(app.list_tools())}
    assert names == {t.__name__ for t in mcpserver.TOOLS} and "proto_try" in names


def test_mcp_missing_message(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "mcp", None)
    monkeypatch.setitem(sys.modules, "mcp.server", None)
    for m in ("mcp.server.fastmcp", "mcp.server.mcpserver"):
        monkeypatch.setitem(sys.modules, m, None)
    with pytest.raises(SystemExit) as e:
        mcpserver.serve()
    assert "pipx inject p3d mcp" in str(e.value)


def test_py_design_overrides_rewrite_constants(env, tmp_path):
    src = tmp_path / "bracket_v2.py"
    src.write_text('"""Bracket: first cut."""\nHOLE = 4.2\nTHICK = 3\n\ndef build():\n    return HOLE\n')
    v, _ = proto.record(src, note="x")
    assert v["design"] == "bracket" and v["params"] == {"HOLE": 4.2, "THICK": 3}
    work, rest = proto._materialize("bracket", v, {"HOLE": "4.5"}, 2)
    assert "HOLE = 4.5" in work.read_text() and "THICK = 3" in work.read_text() and rest == {} and work.name == "bracket_try2.py"
    with pytest.raises(SystemExit):
        proto._materialize("bracket", v, {"NOPE": "1"}, 2)
    assert proto.header_note(src.read_text(), ".py") == "Bracket: first cut."
