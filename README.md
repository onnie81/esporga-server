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
| `ESPORGA_ROMS` | none | The server's own ROM folder, read only to put hashes of a ROM in job specs |
| `ESPORGA_DIST` | `$ESPORGA_HOME/dist` | Agent packages offered for install |

ROMs are never sent to devices. Each device keeps its own dumps and the agent finds them by hash or name.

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
| `approve <code> [--name <name>]` | Approves a pending device; it gets its token on the next enroll |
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

The test starts a server on a free local port with a temporary `ESPORGA_HOME`, enrolls `fake_agent.py`, approves it,
runs one job against a synthetic golden and checks the result, and that the ROM can not be downloaded.

`fake_agent.py` also works against a real server: `fake_agent.py <url> <state dir> --roms <dir> --runner <esporga_runner>`.
