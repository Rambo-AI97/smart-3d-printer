"""MCP server (`p3d mcp`, stdio): prototype versions, fit memory and seam pictures as tools for an AI assistant.

Needs the optional `mcp` package: pipx inject p3d mcp   (or: uv tool install 'p3d[mcp]'). Nothing here prints, queues or starts a job.
The tool functions are plain Python (callable and testable without the server); serve() registers them.
"""
import contextlib
import functools
import sys


def _safe(fn):
    """stdout belongs to the MCP protocol: send chatter to stderr, turn exits into {'error': ...}."""
    @functools.wraps(fn)
    def run(*a, **kw):
        try:
            with contextlib.redirect_stdout(sys.stderr):
                return fn(*a, **kw)
        except SystemExit as e:
            return {"error": str(e.code) if e.code not in (None, 0) else "failed"}
    return run


@_safe
def proto_list():
    """List prototype designs: name, goal, number of versions, best version and the latest status."""
    from . import proto
    return [{"name": n, "goal": proto.load_design(n)["goal"], "versions": len(proto.versions(n)), "best": proto.load_design(n)["best"],
             "latest": (proto.versions(n) or [{"status": ""}])[-1]["status"]} for n in proto.designs()]


@_safe
def proto_show(design: str):
    """Show a design: goal, requirements, fit mappings and one line per version (parent, date, status, rating, parameter changes, note), plus what each taught (learned/lost)."""
    from . import proto
    s = proto.summary(design)
    s["learned"] = {v["id"]: {"learned": v["learned"], "lost": v["lost"]} for v in proto.versions(design) if v["learned"] or v["lost"]}
    return s


@_safe
def proto_version(design: str, v: str):
    """Full record of one version (v is like 'v3'): parameters, parameter changes, source hash, jobs, verdict, rating, issues, notes."""
    from . import proto
    return proto.get_version(design, v)


@_safe
def proto_new(name: str, goal: str = "", requirements: list[str] | None = None, material: str = ""):
    """Create (or update) a design with its goal, requirements and material (pla, petg, tpu)."""
    from . import proto
    return proto.new_design(name, goal, requirements or [], material)


@_safe
def proto_try(design: str, defines: dict | None = None, note: str = "", from_v: str | None = None, seam: str | None = None, looks: bool = False):
    """Make a new version of a design from an older one (default: the latest) with parameter overrides, e.g. defines={"GAP": 0.3}.
    Builds the model and slices it with the same settings as that version's last job (never prints or queues).
    Returns {version, job, minutes, grams, warnings, fit_warnings, shot} where shot is a small preview JPG path.
    seam is aligned|back|nearest|random; looks=True means back seam plus scarf joint."""
    from . import proto
    return proto.try_version(design, defines or {}, note, from_v, {"seam": seam, "looks": looks})


@_safe
def proto_learn(design: str, v: str = "", learned: list[str] | None = None, lost: list[str] | None = None):
    """Record what a version taught (learned) and what it gave up compared to the one before (lost). v empty = the latest version."""
    from . import proto
    r = proto.learn(design, v or None, learned or [], lost or [])
    return {"version": r["id"], "learned": r["learned"], "lost": r["lost"]}


@_safe
def proto_note(design: str, v: str, note: str):
    """Set the note of a version: what changed and why."""
    from . import proto
    return {"version": v, "note": proto.set_note(design, v, note)["note"]}


@_safe
def fit_lookup(joint: str = "", material: str = ""):
    """Look up remembered fit results (joint types like card_gap, snap_catch, thread_radial, pin_hole, press_fit, slide_fit, cap_fit, pocket).
    Returns the rows and a one-line recommendation: the good range plus known tight/fail/loose values."""
    from . import fits
    rs = fits.select(joint or None, material or None)
    return {"rows": rs[-20:], "recommendation": fits.recommend(rs, joint)}


@_safe
def fit_add(joint: str, value: float, result: str, material: str = "", design: str = "", version: str = "", note: str = ""):
    """Remember how a tested fit turned out. result is tight, good, loose or fail; value is the clearance or size in mm."""
    from . import fits
    return fits.add(joint, value, result, material, design, version, note)


@_safe
def seam_shot(job: str = "last"):
    """Make a small JPG showing where each layer's outer wall (and so the seam) starts, top view plus two side views. job = job id or 'last'. Returns the file path."""
    from . import seam
    return {"shot": str(seam.plot(seam.find_gcode(job)))}


TOOLS = (proto_list, proto_show, proto_version, proto_new, proto_try, proto_learn, proto_note, fit_lookup, fit_add, seam_shot)


def server_class():
    """FastMCP (mcp 1.x) or MCPServer (mcp 2.x); exits with install help when the package is missing."""
    try:
        try:
            from mcp.server.fastmcp import FastMCP
            return FastMCP
        except ImportError:
            from mcp.server.mcpserver import MCPServer
            return MCPServer
    except ImportError:
        sys.exit("p3d mcp needs the MCP package: pipx inject p3d mcp   (or: uv tool install 'p3d[mcp]')")


def serve():
    app = server_class()("p3d")
    for t in TOOLS:
        app.tool()(t)
    app.run()
