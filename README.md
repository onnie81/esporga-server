<!-- Copyright © 2026 Danele Murua -->
<!-- SPDX-License-Identifier: MIT -->

# esporga-server

Job server and command line of the Esporga device lab. Devices running an Esporga agent enroll, poll for jobs, run
them with the Esporga runner and upload the results. One Python file, standard library only, data in SQLite.

## Requirements

Python 3.11 or later. The `zstandard` module is optional: with it the server reads title IDs of Z3DS-compressed ROMs.

## Layout

| Variable | Default | Content |
|---|---|---|
| `ESPORGA_HOME` | `./data` | Database, blobs and results |
| `ESPORGA_GOLDENS` | `./goldens` | One directory per game: `manifest.json`, `states/<frame>.state`, `states/saves/` |
| `ESPORGA_GOLDENS_WIN` | none | Windows copies of the save states, same layout |
| `ESPORGA_CORES` | `./cores` | `<name>/azahar_libretro.so` (or `.dll`) and `<name>/build.json` |
| `ESPORGA_CORES_WIN` | `ESPORGA_CORES` | Cores for Windows devices |
| `ESPORGA_ROMS` | `./roms` | ROMs, at the relative paths the golden manifests name |
| `ESPORGA_DIST` | `$ESPORGA_HOME/dist` | Agent packages offered for install |

## Sending ROMs

Whether the server sends ROMs is set per device by the operator, at approval (`approve <code> --send-roms`) or later
(`device <name> --send-roms on|off`). `devices` shows the setting.

With sending on, the server uploads a ROM from its ROM folder to the device when a job needs it and the device does
not have it. The device keeps it in the ROM folder chosen when the agent was installed. `roms` queues fetch jobs that
put ROMs there ahead of time (Windows agents 0.1.3 and Android agents 0.1.6 and later).

With sending off, the device uses its own copies only. A job whose ROM the device lacks ends as `no-rom`, and the
server answers 403 to the device's requests for ROM files.

A device that already has a ROM, found by its hash, uses its own copy either way. Cores, save states and drivers go to
every approved device.

The server opens the database of an older server by adding the setting with sending off for every device. Turn it on
per device: `python3 esporga.py device thor --send-roms on`.

## Running

```
python3 esporga.py serve --port 8790
```

The server listens on 127.0.0.1. Reach it from devices through a tunnel, never by opening ports 80 or 443; see the
umbrella repository's `infra/`.

## Command line

| Command | Does |
|---|---|
| `devices` | Lists enrolled devices, their codes and last telemetry |
| `approve <code> [--name <name>] [--send-roms]` | Approves a pending device; it gets its token on the next enroll |
| `device <name> --send-roms on\|off` | Turns sending ROMs to the device on or off; takes effect on its next poll |
| `roms --device <name> (--games <a,b> \| --games-file <file> \| --all)` | Queues fetch jobs for the games' ROMs |
| `driver <name> <zip>` | Registers a GPU driver package |
| `drivers` | Lists registered drivers and the drivers devices report |
| `submit ...` | Queues a batch (below) |
| `jobs [--batch <name>]` | Lists the last 60 jobs |
| `cancel <batch>` | Cancels the queued jobs of a batch |
| `results <batch> [--from 151] [--to 420]` | Median frame time of each core and driver over a frame range |

`submit` queues one job per core, driver and repetition, plus a warm-up run of each pair unless `--no-warmup` or
`--shader-cache cold`:

```
python3 esporga.py submit --device thor --game Some_Game --state 600 --cores base,patched \
    --reps 4 --frames 450 --shots 40,420 --env AZAHAR_GPU_MODE=threaded --batch try1 --priority 10
```

| Flag | Default | Meaning |
|---|---|---|
| `--device` | | Device name given at approval |
| `--game` | | Golden directory, relative to `ESPORGA_GOLDENS` or absolute |
| `--state` | | Frame of the save state in the golden |
| `--cores` | | Core names in the cores directory, comma separated |
| `--cores-dir` | `ESPORGA_CORES` | Other cores directory |
| `--drivers` | `stock` | Driver names, comma separated |
| `--reps` | 4 | Repetitions; pairs alternate order between repetitions |
| `--frames` | 450 | Frames to run |
| `--load-at` | 30 | Frame the state is loaded at |
| `--shots` | none | Frames to take pictures at |
| `--option k=v` | | Core option, repeatable |
| `--env K=V` | | Environment of the run, repeatable, over the defaults below |
| `--batch` | time stamp | Batch name |
| `--priority` | 0 | Jobs with higher priority go out first |
| `--timeout` | 300 | Seconds a run may take |
| `--shader-cache` | `warm` | `warm` or `cold` |
| `--api` | | `vulkan` or `gles` |
| `--cooldown-c`, `--cooldown-max` | 2, 0 | Wait for the SoC to cool to within this many degrees of idle, for at most this many seconds |

Default environment of a run: `AZAHAR_FIXED_CLOCK=1 AZAHAR_NO_BAR=1 AZAHAR_MSAA=0 AZAHAR_ASYNC_SHADERS=0
AZAHAR_FRAGMENT_INTERPRETER=0 AZAHAR_PRESENT_WAIT=1`. A state with input in its manifest entry (`keys`) also gets
`AZAHAR_KEYS`.

The HTTP API and the job spec are in [docs/protocol.md](docs/protocol.md).

## Testing

```
python3 -m unittest -v tests/test_e2e.py
```

The tests start a server on a free local port with a temporary `ESPORGA_HOME`, enroll `fake_agent.py`, approve it and
run jobs against a synthetic golden. They check that a device with sending on gets a ROM it lacks, that a device with
sending off gets 403 for ROM files and ends the job as `no-rom`, that a device with its own copy uses it, that toggling
takes effect on the next poll, that `roms` fills the agent's ROM folder, and that an older database starts with sending
off.

`fake_agent.py` also works against a real server: `fake_agent.py <url> <state dir> --roms <dir> --runner <esporga_runner>`.
