# Camera: job photos and timelapse

Added 2026-12-03 (phases P1 and P2 of the camera plan).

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

## Not covered
Network-printer senders (`netsender`) take no photos yet. mp4 export is a later step.
