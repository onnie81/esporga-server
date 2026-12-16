<!-- Copyright © 2026 Danele Murua -->
<!-- SPDX-License-Identifier: MIT -->

# Agent protocol

HTTP/1.1 with JSON bodies. The server listens on 127.0.0.1 and is reached through a tunnel. Every endpoint under `/v1/`
except `ping` and `enroll` needs `Authorization: Bearer <token>`, and answers `401` without a valid token of an
approved device.

## Enrollment

`POST /v1/enroll` with a JSON body. `device_id` is required (at most 64 characters); every other field is stored as the
device's info and shown by `esporga.py devices`. Fields the server reads: `os` (`windows` selects the Windows states
and cores), `model`, `gpu`, `android`, `agent`.

| Answer | Meaning |
|---|---|
| `{"status": "pending", "code": "K7PX2M"}` | New or not yet approved. The operator runs `esporga.py approve K7PX2M --name <name>`. |
| `{"status": "approved", "token": "...", "name": "<name>"}` | Sent once, on the first enroll after approval. The agent keeps the token. |
| `{"status": "approved", "code": "..."}` | Approved, token already delivered. |

The server stores only the SHA-256 of a token. An agent repeats `enroll` until it has a token.

## Sending ROMs

Each device has a setting, chosen by the operator, for whether the server sends it ROMs: `approve <code> --send-roms`,
`device <name> --send-roms on|off`. With it on, the server uploads from its ROM folder a ROM the device does not have.
With it off, the device uses its own copies only. A device that has a ROM uses its own copy either way. The server
opens the database of an older server by adding the setting with sending off for every device.

## Jobs

`GET /v1/poll` answers `204` when there is nothing to run, else `200` with a job spec. An agent polls only when idle:
a job of the device still marked running at poll time is put back in the queue, or failed as `lost` after two attempts.
Jobs go out by priority, then in submission order. While the device's last telemetry reports `battery_pct` below 25,
poll answers `204` until it is back above 40.

Job spec:

| Field | Content |
|---|---|
| `id`, `batch`, `seq`, `label` | Job number, batch name, order in the batch, `<core>/<driver>` |
| `core` | `name`, `sha256`, `size`, `build` (commit of the core, may be empty) |
| `driver` | `{"name": "stock"}`, a registered driver zip `name`, `sha256`, or a driver already on the device: `sha256`, `lib`, `source: "device"`, `meta` |
| `rom` | `sha256`, `size`, `name`, `title_id`, `usize` (uncompressed size), `download`: whether the server sends the ROM to this device |
| `state` | `sha256` of the save state, `frame` it was taken at |
| `saves` | `sha256` of a tar of the game's `sdmc`, `nand` and `sysdata` folders |
| `game` | Golden directory name |
| `frames`, `load_at`, `shots` | Frames to run, frame to load the state at, frames to take pictures at |
| `timeout_s` | Limit for the run |
| `options`, `env` | Core options and environment of the run |
| `rep` | Repetition; `-1` is a warm-up run |
| `shader_cache` | `warm` or `cold` |
| `api` | `vulkan` or `gles`, when set |
| `cooldown` | `delta_c`, `max_s`: wait until the SoC is within `delta_c` of its idle temperature, at most `max_s` seconds |

The agent looks for the ROM in its ROM folders by `sha256` and `size` and uses its own copy when it has one. When it
does not and `download` is true, it downloads the ROM from `/v1/blob/<sha256>` into the ROM folder chosen at install
and keeps it there. When `download` is false it reports the job with status `no-rom`. `download` is set when the job
is handed out, from the device's setting at that moment.

A fetch job puts ROMs in the ROM folder ahead of time:

```
{"id": 41, "batch": "roms-pc-20261216", "seq": 0, "label": "fetch", "kind": "fetch", "game": "<golden dir>",
 "roms": [{"sha256": "...", "size": 123, "name": "<file name>"}]}
```

The agent downloads each ROM it lacks and reports the job like any other, with a `job.json` listing the ROMs and where
they ended up. Fetch jobs go only to devices with sending on whose agent handles them (Windows agent 0.1.3 and later).

`GET /v1/blob/<sha256>` downloads a core, driver, save state, saves tar or ROM named by a job. `Range: bytes=a-b` is
supported (`206` with `Content-Range`). ROM files are served only to devices with sending on; other devices get `403`.

## Results

`POST /v1/result/<id>` with a gzip tar of the job's output files and these headers:

| Header | Content |
|---|---|
| `X-Esporga-Status` | `done`, `interrupted` (the job goes back in the queue and the upload is dropped), or any other word, which fails the job with that status |
| `X-Esporga-Exit` | Exit code of the run |

The server keeps the archive as `result.tar.gz` and unpacks its regular files (64 MiB at most each) next to it. Files
the tools read: `frames.log` and `perf.log` (`<frame> <microseconds>` per line), `job.json` (with `shader_cache`: the
cache state the run actually had), `shot_<frame>.png`, `runner.log`.

## Telemetry

`POST /v1/telemetry` with a JSON body of at most 1 MiB, stored as the device's last telemetry. Fields the server reads:
`battery_pct`, `charging`, `device` (same fields as enrollment), `drivers` (list of `name`, `version`, `description`,
`path`, `sha256`, `lib`).

## Downloads without a token

| Path | File in `ESPORGA_DIST` |
|---|---|
| `/agent`, `/agent.apk` | Redirect to the newest `esporga-agent-<x.y.z>.apk` |
| `/dl/<apk>` | That APK |
| `/linux`, `/spruce`, `/windows` | `install.sh` (`install.ps1` for Windows) in the subfolder of that name |
| `/<kind>/latest-<arch>` | Newest `esporga-<kind>-<arch>-<x.y.z>.tar.gz` (`.zip` for Windows) |
| `/<kind>/<package>` | That package |
| `/v1/ping` | `{"ok": true}` |
