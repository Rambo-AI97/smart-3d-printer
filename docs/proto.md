# Prototype versions, fit memory and seams

Design a part in small steps without losing what each step taught you. Everything is stored under `<data_dir>/proto/` and nothing here ever prints or queues a job.

## Versions

`p3d make` and `p3d build` record a version after every good slice:

```
p3d make bracket_v3 --note "thicker arm, 2 mm slot for the card"
p3d make bracket_v3 -D SLOT=2.2 --design bracket --note "slot 0.1 wider"
```

- The design name is the file name without a trailing `_v3`, `_rev2` or `_v3_text` (`--design NAME` overrides it).
- A version stores a snapshot of the source, its SHA-256 (and of any `use<>`/`include<>` file), the parameters (top-level `NAME = value;` in `.scad`, UPPERCASE constants in `.py`, then your `-D` overrides), what changed against the parent, your note, the jobs sliced from it, the verdict and rating.
- Same source, dependencies and parameters as the latest version: no new version, the job is added to it.
- `p3d verdict` and `p3d rate` write the outcome back to the version that lists the job (`pass`, `fail`, rating, issue tags).
- Recording never makes `make`/`build` fail; a problem is printed as a warning.

```
p3d proto new bracket --goal "holds a 2 mm card" --req "slot 2 mm" --material petg
p3d proto show bracket
  v4 <- v3  11-28  pass 5  SLOT 2.4->2.2, CL 0.55  "slot 0.1 wider"
        + card slides in with one hand
        - no longer fits the old case
p3d proto try bracket -D SLOT=2.1 --from v3 --note "narrower again"   # same slice settings as that version's last job
p3d proto learn bracket v4 --learned "0.2 tolerance is enough" --lost "tight in PLA"
p3d proto note bracket v4 "text"      p3d proto best bracket v4
p3d proto diff bracket v3 v4          p3d proto restore bracket v3 --as bracket_old   # never overwrites without --force
p3d proto import bracket old_v1.scad old_v2.scad old_v3.scad                           # backfill, in this order, no jobs
```

`proto try` writes a temporary `NAME_tryN.scad` (or `.py`) next to the original source so `use<>` still resolves, builds it and removes it again. For `.py` designs `-D K=V` rewrites the UPPERCASE constant `K`.

## Fit memory

```
p3d fit add card_gap 2.4 good --material petg --design bracket --version v4
p3d fit lookup card_gap --material petg
  card_gap: good 2.3-2.5 (3 rows); tight at 2.1; loose at 2.8
p3d proto fits bracket SLOT card_gap       # map a parameter to a joint type
```

Results: `tight`, `good`, `loose`, `fail`. Joint types are free text; suggested: `card_gap`, `snap_catch`, `thread_radial`, `pin_hole`, `press_fit`, `slide_fit`, `cap_fit`, `pocket`. For every mapped parameter, `make`, `build` and `try` print a `FIT:` warning when the value is at or beyond a known tight/fail value for that material and outside the good range (smaller = tighter is assumed unless your rows say otherwise).

## Seams

- `--seam aligned|back|nearest|random` on `slice`, `make`, `build`, `proto try` (Orca key `seam_position`).
- `--looks`: seam `back` plus a scarf joint (`seam_slope_type = external`, `seam_slope_conditional = 1`). The G-code is checked after slicing: Orca silently ignores values it does not know, so a value that did not arrive is reported as `SEAM WARNING`.
- `p3d seam JOB` (job id, part of its name, or `last`): a JPG of where each layer's outer wall starts, top view and two side views.
- Rate tags `seam`, `fit`, `function`, `strength`, `looks` give next-step advice in `p3d rate` and `p3d suggest`.

## MCP server

`p3d mcp` runs a stdio [MCP](https://modelcontextprotocol.io) server so an AI assistant can use the same data. It needs the optional extra: `pipx inject p3d mcp` (or `uv tool install 'p3d[mcp]'`).

Tools: `proto_list`, `proto_show`, `proto_version`, `proto_new`, `proto_try` (returns version, job, minutes, grams, warnings, fit warnings, preview JPG path), `proto_learn`, `proto_note`, `fit_lookup`, `fit_add`, `seam_shot`. Example client entry: `{"command": "p3d", "args": ["mcp"]}`.
