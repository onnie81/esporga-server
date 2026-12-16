#!/usr/bin/env python3
# Copyright © 2026 Danele Murua
# SPDX-License-Identifier: MIT
"""Minimal agent for testing the server: enrolls, polls, runs jobs and fetch jobs, and uploads their results.
The ROM folder (default <state dir>/roms) is searched by sha256 and size. A ROM the device lacks is downloaded into
it when the job offers it; otherwise the job ends as no-rom. With --runner, jobs run with the Esporga runner;
without it, the run is simulated (frame and perf logs only). --os and --agent are what it reports at enrollment.

usage: fake_agent.py <server url> <state dir> [--roms <dir>] [--runner <esporga_runner>] [--os linux] [--agent fake]
                     [--once] [--jobs N]"""
import hashlib, io, json, os, subprocess, sys, tarfile, time, urllib.error, urllib.request, uuid


def arg(flag, default=None):
    return sys.argv[sys.argv.index(flag) + 1] if flag in sys.argv else default


base, sd = sys.argv[1].rstrip('/'), sys.argv[2]
roms_dir, runner = arg('--roms', os.path.join(sys.argv[2], 'roms')), arg('--runner', '')
max_jobs = int(arg('--jobs', '0'))
os.makedirs(sd, exist_ok=True)
cfg_path = f'{sd}/agent.json'
cfg = json.load(open(cfg_path)) if os.path.exists(cfg_path) else {'device_id': str(uuid.uuid4())}
json.dump(cfg, open(cfg_path, 'w'))


def req(path, data=None, headers=None):
    h = dict(headers or {})
    if cfg.get('token'):
        h['Authorization'] = 'Bearer ' + cfg['token']
    return urllib.request.urlopen(urllib.request.Request(base + path, data=data, headers=h), timeout=120)


def file_hash(path, algo):
    h = hashlib.new(algo)
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 22), b''):
            h.update(chunk)
    return h.hexdigest()


def blob(sha, dest):
    if os.path.exists(dest) and file_hash(dest, 'sha256') == sha:
        return dest
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with req(f'/v1/blob/{sha}') as r, open(dest, 'wb') as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
    if file_hash(dest, 'sha256') != sha:
        raise RuntimeError(f'blob {sha}: hash mismatch')
    return dest


def find_rom(rs):
    for dp, _, fs in os.walk(roms_dir):
        for f in fs:
            p = os.path.join(dp, f)
            if os.path.getsize(p) == rs['size'] and file_hash(p, 'sha256') == rs['sha256']:
                return p
    return None


def obtain_rom(rs):
    """The ROM from the ROM folder, or downloaded into it. None when the device lacks it and the server does not send it."""
    rom = find_rom(rs)
    if rom or rs.get('download') is False:
        return rom
    os.makedirs(roms_dir, exist_ok=True)
    dest = os.path.join(roms_dir, rs['name'])
    if os.path.exists(dest):
        dest = os.path.join(roms_dir, rs['sha256'][:12] + '-' + rs['name'])
    try:
        return blob(rs['sha256'], dest)
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise


def fetch(job):
    """A fetch job: the listed ROMs end up in the ROM folder."""
    out = f"{sd}/jobs/{job['id']}/out"
    os.makedirs(out, exist_ok=True)
    roms, status = [], 'done'
    for rs in job.get('roms') or []:
        rom = obtain_rom(rs)
        roms.append({'name': rs['name'], 'sha256': rs['sha256'], 'path': rom})
        status = status if rom else 'failed'
    with open(f'{out}/job.json', 'w') as f:
        json.dump({'spec': job, 'roms': roms}, f)
    upload(job, out, status, 0 if status == 'done' else 1)
    return status


def simulate(job, out):
    with open(f'{out}/frames.log', 'w') as fl, open(f'{out}/perf.log', 'w') as pl:
        for f in range(1, job['frames'] + 1):
            fl.write(f'{f} 5000\n')
            pl.write(f'{f} 5000\n')
    return 0


def run(job, out, rom):
    home = f"{sd}/jobs/{job['id']}/home"
    os.makedirs(f'{home}/system', exist_ok=True)
    os.makedirs(f'{home}/saves/Azahar', exist_ok=True)
    core = blob(job['core']['sha256'], f"{sd}/blobs/{job['core']['sha256']}")
    state = blob(job['state']['sha256'], f"{sd}/blobs/{job['state']['sha256']}")
    saves = blob(job['saves']['sha256'], f"{sd}/blobs/{job['saves']['sha256']}")
    with tarfile.open(saves) as t:
        t.extractall(f'{home}/saves/Azahar', filter='data')
    if not runner:
        return simulate(job, out)
    cmd = [runner, '--core', core, '--rom', rom, '--system', f'{home}/system', '--saves', f'{home}/saves',
           '--frames', str(job['frames']), '--frame-log', f'{out}/frames.log']
    for k, v in job.get('options', {}).items():
        cmd += ['--option', f'{k}={v}']
    for s in job.get('shots', []):
        cmd += ['--shot', f'{s}:{out}/shot_{s}.png']
    env = dict(os.environ, **job.get('env', {}), AZAHAR_RELOAD=f"{job['load_at']}:{state}", AZAHAR_PERF_LOG=f'{out}/perf.log')
    with open(f'{out}/runner.log', 'w') as log:
        return subprocess.run(cmd, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=job.get('timeout_s', 600)).returncode


def upload(job, out, status, rc):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        for f in os.listdir(out):
            t.add(f'{out}/{f}', arcname=f)
    with req(f"/v1/result/{job['id']}", buf.getvalue(), {'X-Esporga-Status': status, 'X-Esporga-Exit': str(rc),
                                                         'Content-Type': 'application/gzip'}):
        pass


done = 0
while True:
    if not cfg.get('token'):
        r = json.load(req('/v1/enroll', json.dumps({'device_id': cfg['device_id'], 'model': 'fake', 'os': arg('--os', 'linux'),
                                                    'agent': arg('--agent', 'fake')}).encode(), {'Content-Type': 'application/json'}))
        if r.get('token'):
            cfg['token'] = r['token']
            json.dump(cfg, open(cfg_path, 'w'))
            print('enrolled as', r.get('name'), flush=True)
            continue
        print('pending, code', r['code'], flush=True)
        time.sleep(1)
        continue
    with req('/v1/poll') as r:
        if r.status == 204:
            if '--once' in sys.argv:
                break
            time.sleep(1)
            continue
        job = json.load(r)
    if job.get('kind') == 'fetch':
        print('fetch', job['id'], fetch(job), flush=True)
        done += 1
        if max_jobs and done >= max_jobs:
            break
        continue
    out = f"{sd}/jobs/{job['id']}/out"
    os.makedirs(out, exist_ok=True)
    try:
        rom = obtain_rom(job['rom'])
    except (OSError, RuntimeError, urllib.error.URLError):
        rom = None
    if rom is None:
        status, rc = 'no-rom', -1
    else:
        try:
            rc = run(job, out, rom)
            status = 'done' if rc == 0 else 'failed'
        except (OSError, RuntimeError, subprocess.SubprocessError, urllib.error.URLError) as e:
            status, rc = 'failed', -1
            with open(f'{out}/agent.log', 'w') as f:
                f.write(repr(e))
    with open(f'{out}/job.json', 'w') as f:
        json.dump({'spec': job, 'exit': rc, 'rom': rom, 'shader_cache': job.get('shader_cache', 'cold')}, f)
    upload(job, out, status, rc)
    print('job', job['id'], job['label'], status, flush=True)
    done += 1
    if max_jobs and done >= max_jobs:
        break
