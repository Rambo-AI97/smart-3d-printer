# Camera: job photos, timelapse, bed-clear check, failure watch

Added 2026-12-03 (phases P1 and P2 of the camera plan: photos, timelapse; P3 bed-clear check and P4 failure watch below).

Only the dashboard process (`p3d web`) opens the webcam. The print sender fetches frames over HTTP from the local dashboard
(`/api/cam.jpg`, which wakes the camera on demand), in a background thread. If the dashboard or camera is not there, one line is logged and
the print goes on unchanged.

## What gets photographed
`start`, every layer change (`layer0001`, ...; the photo shows the layer just finished), `first_layer` (a copy of layer 1), `paused`, and the
end (`end`, or `failed`). Files: `<job folder>/cam/<NNNN>_<tag>.jpg`.
Retention: layer frames older than 14 days are pruned when a new job starts. Keyframes (`start`, `first_layer`, `end`, `failed`), the last
layer frame of each job, and everything of a job in the failure library stay.
Failure library: a job that fails, fails a verdict, or is rated with issue tags gets `cam/failure.json` (status, reason, tags, key photos,
last layer frame) and no pruning.

## Phone pings (ntfy, photo attached)
Titles start with "Hephaestus". After layer 1: "First layer done - looks right?" with a Pause button (POST `/api/pause`).
On done: "Plate ready to clear" with a Rate button that opens the job in the dashboard (replaces the plain "Print done" message when a photo
was taken). On failure: photo plus the reason (replaces "Print FAILED").

## Config keys (config.toml)
| key | default | meaning |
|---|---|---|
| `camera_photos` | true | take job photos |
| `camera_ping_first_layer` | true | first-layer ping |
| `camera_ping_done` | true | done / failed pings with a photo |
| `dashboard_url` | "" | base URL for ntfy buttons, e.g. `http://host:8765`; empty = found at run time |
| `camera_watch` | "shadow" | failure watch: `shadow` (log only) / `alert` (ping + Pause button) / `pause` (also pauses) / `off` |
| `camera_bed_park_y` | 0 | nozzle Y at which the bed stands for calibration; 0 = `park_y` (where a cancelled print leaves the bed) |
| `camera_blob_min_mm2` | 100 | bed check: an object smaller than this (mm2 on the plate) does not count |
| `camera_mount` | "frame" | `frame` = camera fixed to the printer frame; `gantry` = rides the X gantry (watch geometry off, change score only) |
| `camera_model` | "qwen3.5:9b" | local Ollama vision model for tie-breaks / second opinions (logged); empty = off |
| `camera_park_xy` | [] | `--timelapse-park` waiting spot [x, y]; empty = the bed's far corner |

## Web API
- `GET /api/job/<job_id>/cam` -> `{"job", "frames": [{"file", "tag", "layer", "time"}]}`
- `GET /api/job/<job_id>/cam/<file>` -> the JPEG. Besides real file names, `start`, `first_layer`, `end`, `failed`, `latest` and `result`
  (end, else failed) work as names. Job ids and file names are checked against fixed patterns (no path escapes).
- `/api/history/cards` rows carry `pjob` and `photos`; `/api/proto/design` versions carry `photo` and `render` (job ids).

## Dashboard
Prints > Past prints: a Photos button on each job with photos shows the key photos and a Timelapse player (slider, play/pause, loads frames
on demand, no ffmpeg). Prototypes: a version with a photographed job shows render and real print side by side. Tracker items show the
result photo.

## Smooth timelapse (`--timelapse-park`)
`p3d print JOB --timelapse-park` or `p3d queue add JOB --timelapse-park` sets `timelapse_park` in the job's `job.json`. At each layer change
the sender lifts 0.4 mm, parks the head at the corner, waits (M400), takes the photo, and returns. Cost about 2 s per layer; the estimate is
added to the job's `est_total_min` and shown as `timelapse_extra_min` in the state. Marlin printers only (not the network senders).

## CLI
`p3d cam snap [--tag x]` photographs into the running job (else the shots folder). `p3d cam frames JOB` lists a job's photos.

## Vision (P3 and P4)
Needs numpy next to Pillow: `pip install numpy` (extra `p3d[vision]`; for the pipx install `pipx inject p3d numpy`). Without it the checks say
"unavailable" and everything else works as before. Numbers lead; the local vision model is only a tie-breaker and every answer is logged to
`model_log.jsonl` (a first test had it wrong twice, so code decides). Calibration and reference frames live in `~/.local/share/p3d/camera/`
(`P3D_CAMERA_DIR` overrides), never in the print data folder.

### Calibrate (once per camera position; one click after the camera moved)
Dashboard Live tab, camera card, **Calibrate bed**: put the bed at its park position (the Y a cancelled print leaves it at), tap the 4 plate corners
on the picture in the order shown (1 = the X0 Y0 corner, 2 = same edge, X max, 3 = far corner, 4 = X0 Y max), tick "the bed is empty in this picture"
and **Save**. That stores the homography and the empty-bed reference. Later with a clear plate: **Bed is empty now - save reference** (new light,
new filament colour of the plate, etc.). CLI: `p3d cam calib --corners x,y x,y x,y x,y` (pixels, same order; `--no-empty` keeps the old reference
out), `p3d cam empty`. Saving corners without an empty picture drops the old reference (the view probably changed).
A camera that rides the gantry sees a different view at every Z: set `camera_mount = "gantry"`, calibrate at the height you check at.

### P3 bed-clear check (`src/p3d/vision/bedclear.py`)
The bed is warped top-down (2 mm per pixel, compensated for the bed's Y position) and compared with the empty reference: per-channel gain/offset fit
(so a light change is not an object), then a colour difference plus an outline difference, speckle removed, connected blobs measured in mm2.
Result `{clear: true|false|null, score, blobs: [{x_mm, y_mm, area_mm2, bbox_mm}], frame, model_opinion, reason, note}`. `null` = cannot tell (not
calibrated, no reference, too dark, no numpy, no picture) and is never treated as clear. Blobs under `camera_blob_min_mm2` do not block; the model may
turn a small borderline blob into "not clear" but never clears a real one. Limits: an object exactly the plate's brightness and texture only shows
by its outline; tall objects lean in the picture (parallax); a shadow of a hand counts.
- Run it: dashboard **Check bed now**, or `p3d cam bedcheck [--bed-y Y]` (prints the objects and the annotated photo path).
- Wired into `p3d queue next`, the dashboard **Start next** / **Start next print** and any autopilot that calls them: calibrated and not clear ->
  the job stays queued, the dashboard shows "Bed not clear" with the photo (objects boxed) and a **Start anyway** button, and ntfy sends
  "Hephaestus: Bed not clear" with the photo and a Start anyway button. `p3d queue next --start-anyway` / `POST /api/queue/next?bed_ok=1` start regardless.
  Unknown -> it starts, with a note in the message. Not calibrated -> nothing changes. `p3d print JOB` never checks (a plain "print" means the plate is clear).
- The printer is not moved for the check (there is no safe idle move path in p3d: the sender owns the serial port during prints and
  homing needs the nozzle clear). The bed is checked wherever it stands; callers that know the nozzle Y pass it, otherwise it is assumed to
  stand at the park position and the result says so. After a print or a cancel the bed is parked, so the usual "start next" case is right.

### P4 failure watch (`src/p3d/vision/watch.py`), shadow mode
After every layer photo (same background thread, never blocks streaming) the frame gets a verdict `ok | suspect | fail` (or `unknown` when
too dark) appended to `<job>/cam/watch.jsonl` with reasons and scores. Checks, all on the Y-compensated top-down map (the sender passes the nozzle Y
at capture; park-shot frames are best because the head is out of the way):
1. outside the expected footprint: G-code extents of layers 1..N (extrusion moves only, prime line excluded), projected and grown by 6 mm + 0.5 x Z,
   are masked; change versus the first frame outside the mask that keeps growing = spaghetti / detached candidate (2 points, 3 after 3 frames);
2. part gone (printed area looks like the empty bed again, 2 points, 3 on a second frame) and outline drift versus the last frame (1-2 points);
3. frame-to-frame change spike (1 point).
3 points = fail, 1-2 = suspect. Without a calibration or without a Y position only check 3 runs on the plain picture.
On suspect/fail frames the local model gets a yes/no question; its answer is stored in the row and in `model_log.jsonl`.
Modes (`camera_watch`): `shadow` default, logs only, never pings or pauses. `alert`: one ping per job with the photo and Pause/Cancel buttons on the first
`fail`. `pause`: the same ping and the existing pause request (the print stops at the next layer change). `off`: nothing.
In `alert` and `pause`, 3 dark frames in a row (dark room) send one "Camera can't see the print" ping per job: turn a light on.
`p3d cam watch-report [JOB|--all]` lists per job the verdict counts against the job's rating, issue tags and status in print_log (read-only) as
hit / miss / false alarm / ok / unrated, with totals. Enable `alert` when false alarms stay near zero over about 10 rated prints.
The dashboard camera card shows `Watch: ok (shadow, layer N)  |  Bed: clear (14:03)` under the picture.

### Tuning on real frames
`python3 scripts/vision_bench.py DIR [--model] [--gcode JOB.gcode] [--bed-y Y]` prints one row per frame (bed-clear result, watch verdict, model answers).
`--synthetic` runs it on generated frames (`p3d.vision.synth`; the tests use the same generator).

## Not covered
Network-printer senders (`netsender`) take no photos yet. mp4 export is a later step.
