#!/usr/bin/env python3
# Copyright © 2026 Danele Murua
# SPDX-License-Identifier: MIT
"""Esporga device lab: job server and command line.

usage: esporga.py serve [--host 127.0.0.1] [--port 8790]
       esporga.py devices
       esporga.py approve <code> [--name <name>] [--send-roms]
       esporga.py device <name> --send-roms on|off
       esporga.py driver <name> <zip>
       esporga.py drivers
       esporga.py submit --device <name> --game <golden dir> --state <frame> --cores <a,b> [--drivers stock,<name>]
                         [--reps 4] [--frames 450] [--load-at 30] [--shots 250,420] [--option k=v]... [--env K=V]...
                         [--batch <name>] [--priority N] [--timeout 300] [--cooldown-c 2] [--cooldown-max 300]
                         [--cores-dir <dir>] [--api vulkan|gles] [--shader-cache warm|cold] [--no-warmup]
       esporga.py roms --device <name> (--games <a,b> | --games-file <file> | --all) [--batch <name>] [--priority N]
       esporga.py jobs [--batch <name>]
       esporga.py cancel <batch>
       esporga.py results <batch> [--from 151] [--to 420]

environment:
  ESPORGA_HOME         database, blobs and results (default ./data)
  ESPORGA_GOLDENS      golden directories, one per game (default ./goldens)
  ESPORGA_GOLDENS_WIN  Windows copies of the save states, same layout (default: none)
  ESPORGA_CORES        cores, <name>/azahar_libretro.so or .dll with build.json (default ./cores)
  ESPORGA_CORES_WIN    cores for Windows devices (default: ESPORGA_CORES)
  ESPORGA_ROMS         ROMs, at the paths the golden manifests name; sent to devices with sending ROMs on (default ./roms)
  ESPORGA_DIST         agent packages offered for install (default $ESPORGA_HOME/dist)
"""
import hashlib, io, json, os, re, secrets, shutil, sqlite3, sys, tarfile, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

ROOT = os.path.abspath(os.environ.get('ESPORGA_HOME', 'data'))
DB, BLOBS, RESULTS = f'{ROOT}/esporga.db', f'{ROOT}/blobs', f'{ROOT}/results'
GOLD = os.path.abspath(os.environ.get('ESPORGA_GOLDENS', 'goldens'))
GOLD_WIN = os.environ.get('ESPORGA_GOLDENS_WIN', '')
CORES = os.path.abspath(os.environ.get('ESPORGA_CORES', 'cores'))
CORES_WIN = os.environ.get('ESPORGA_CORES_WIN', '') or CORES
ROMS = os.path.abspath(os.environ.get('ESPORGA_ROMS', 'roms'))
ROM_EXT = ('.3ds', '.cci', '.cxi', '.zcci', '.zcxi')
DIST = os.environ.get('ESPORGA_DIST', '') or f'{ROOT}/dist'
DEFAULT_ENV = {'AZAHAR_FIXED_CLOCK': '1', 'AZAHAR_NO_BAR': '1', 'AZAHAR_MSAA': '0', 'AZAHAR_ASYNC_SHADERS': '0',
               'AZAHAR_FRAGMENT_INTERPRETER': '0', 'AZAHAR_PRESENT_WAIT': '1'}
ATTEMPTS = 2
_lock = threading.Lock()

SCHEMA = '''
create table if not exists devices(id text primary key, name text, info text, code text, token_hash text, pending_token text,
  approved integer default 0, created real, last_seen real, telemetry text, send_roms integer default 0);
create table if not exists blobs(sha256 text primary key, name text, size integer, path text, mtime real, added real,
  rom integer default 0);
create table if not exists drivers(name text primary key, sha256 text);
create table if not exists jobs(id integer primary key autoincrement, device text, batch text, seq integer, label text, spec text,
  state text default 'queued', attempts integer default 0, created real, started real, finished real, status text, exit_code integer,
  priority integer default 0);
'''


def db():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def init():
    os.makedirs(BLOBS, exist_ok=True)
    os.makedirs(RESULTS, exist_ok=True)
    with db() as c:
        c.executescript(SCHEMA)
        # databases of older servers: priorities, sending ROMs off for every device, ROM blobs marked as such
        for table, column, decl in (('jobs', 'priority', 'integer default 0'), ('devices', 'send_roms', 'integer default 0'),
                                    ('blobs', 'rom', 'integer default 0')):
            if column not in [r[1] for r in c.execute(f'pragma table_info({table})')]:
                c.execute(f'alter table {table} add column {column} {decl}')
                if table == 'blobs':
                    for r in c.execute('select sha256, name, path from blobs').fetchall():
                        if is_rom_file(r['name'], r['path']):
                            c.execute('update blobs set rom=1 where sha256=?', (r['sha256'],))


def token_hash(t):
    return hashlib.sha256(t.encode()).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 22), b''):
            h.update(chunk)
    return h.hexdigest()


def is_rom_file(name, path):
    return (name or '').lower().endswith(ROM_EXT) or os.path.commonpath([os.path.abspath(path), ROMS]) == ROMS


def add_blob(path, name=None, copy=False, rom=False):
    """Registers a file for download by content hash. Large files stay where they are unless copy is set.
    A ROM is only sent to devices with sending ROMs on."""
    st = os.stat(path)
    with db() as c:
        r = c.execute('select sha256 from blobs where path=? and size=? and mtime=?', (os.path.abspath(path), st.st_size, st.st_mtime)).fetchone()
        if r:
            if rom:
                c.execute('update blobs set rom=1 where sha256=?', (r['sha256'],))
            return r['sha256'], st.st_size
    sha = sha256_file(path)
    where = os.path.abspath(path)
    if copy:
        where = f'{BLOBS}/{sha}'
        if not os.path.exists(where):
            shutil.copyfile(path, where + '.tmp')
            os.replace(where + '.tmp', where)
    with db() as c:
        c.execute('insert or replace into blobs(sha256, name, size, path, mtime, added, rom) values(?,?,?,?,?,?,?)',
                  (sha, name or os.path.basename(path), st.st_size, where, st.st_mtime, time.time(), int(rom)))
    return sha, st.st_size


def add_bytes(data, name):
    sha = hashlib.sha256(data).hexdigest()
    where = f'{BLOBS}/{sha}'
    if not os.path.exists(where):
        with open(where + '.tmp', 'wb') as f:
            f.write(data)
        os.replace(where + '.tmp', where)
    with db() as c:
        c.execute('insert or replace into blobs(sha256, name, size, path, mtime, added) values(?,?,?,?,?,?)',
                  (sha, name, len(data), where, os.stat(where).st_mtime, time.time()))
    return sha, len(data)


def rom_ident(path):
    """Title ID and uncompressed size of a CCI/CXI, plain or Z3DS-compressed (zcci/zcxi; needs the zstandard module)."""
    import struct
    with open(path, 'rb') as f:
        head = f.read(32)
        if head[:4] == b'Z3DS':
            import zstandard
            under = head[4:8].decode('ascii', 'replace')
            hs, ms = struct.unpack_from('<HI', head, 10)
            usize = struct.unpack_from('<Q', head, 24)[0]
            f.seek(hs + ms)
            data = zstandard.ZstdDecompressor().stream_reader(f).read(0x200)
        else:
            f.seek(0)
            data = f.read(0x200)
            under = data[0x100:0x104].decode('ascii', 'replace')
            usize = os.path.getsize(path)
    off = 0x118 if under == 'NCCH' else 0x108
    return '%016x' % struct.unpack_from('<Q', data, off)[0], usize


def tar_dir(base, names):
    """Deterministic uncompressed tar of the given subdirectories of base."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w', format=tarfile.USTAR_FORMAT) as t:
        for top in names:
            root = os.path.join(base, top)
            if not os.path.isdir(root):
                continue
            for dirpath, dirs, files in os.walk(root):
                dirs.sort()
                rel = os.path.relpath(dirpath, base)
                ti = tarfile.TarInfo(rel)
                ti.type, ti.mode, ti.mtime = tarfile.DIRTYPE, 0o755, 0
                t.addfile(ti)
                for f in sorted(files):
                    p = os.path.join(dirpath, f)
                    if os.path.islink(p) or not os.path.isfile(p):
                        continue
                    ti = tarfile.TarInfo(os.path.join(rel, f))
                    ti.size, ti.mode, ti.mtime = os.path.getsize(p), 0o644, 0
                    with open(p, 'rb') as fh:
                        t.addfile(ti, fh)
    return buf.getvalue()


_battery_paused = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'esporga'

    def log_message(self, fmt, *a):
        sys.stderr.write('%s %s\n' % (time.strftime('%Y-%m-%d %H:%M:%S'), fmt % a))

    def send_json(self, code, obj=None):
        body = b'' if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def read_body(self, limit=1 << 30):
        n = int(self.headers.get('Content-Length') or 0)
        if n > limit:
            raise ValueError('body too large')
        return self.rfile.read(n) if n else b''

    def device(self):
        auth = self.headers.get('Authorization', '')
        if not auth.startswith('Bearer '):
            return None
        with db() as c:
            r = c.execute('select * from devices where token_hash=? and approved=1', (token_hash(auth[7:]),)).fetchone()
            if r:
                c.execute('update devices set last_seen=? where id=?', (time.time(), r['id']))
        return r

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == '/v1/ping':
            return self.send_json(200, {'ok': True})
        if u.path in ('/agent', '/agent.apk'):
            return self.agent_latest()
        if u.path.startswith('/dl/'):
            return self.agent_file(u.path[len('/dl/'):])
        for kind in ('linux', 'spruce', 'windows'):
            if u.path == '/' + kind or u.path.startswith(f'/{kind}/'):
                return self.package_file(kind, u.path[len(kind) + 2:] if u.path != '/' + kind else self.installer(kind))
        d = self.device()
        if not d:
            return self.send_json(401, {'error': 'unauthorized'})
        if u.path == '/v1/poll':
            return self.poll(d)
        if u.path.startswith('/v1/blob/'):
            return self.blob(d, u.path[len('/v1/blob/'):])
        self.send_json(404)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == '/v1/enroll':
            return self.enroll()
        d = self.device()
        if not d:
            return self.send_json(401, {'error': 'unauthorized'})
        if u.path == '/v1/telemetry':
            body = self.read_body(1 << 20).decode('utf-8', 'replace')
            with db() as c:
                c.execute('update devices set telemetry=? where id=?', (body, d['id']))
            return self.send_json(204)
        if u.path.startswith('/v1/result/'):
            return self.result(d, u.path[len('/v1/result/'):])
        self.send_json(404)

    def enroll(self):
        try:
            req = json.loads(self.read_body(1 << 16) or b'{}')
        except Exception:
            return self.send_json(400)
        dev = str(req.get('device_id', ''))[:64]
        if not dev:
            return self.send_json(400)
        with _lock, db() as c:
            r = c.execute('select * from devices where id=?', (dev,)).fetchone()
            if not r:
                code = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(6))
                c.execute('insert into devices(id, name, info, code, created, last_seen) values(?,?,?,?,?,?)',
                          (dev, dev, json.dumps(req), code, time.time(), time.time()))
                self.log_message('enroll %s code %s %s', dev, code, req.get('model'))
                return self.send_json(200, {'status': 'pending', 'code': code})
            c.execute('update devices set info=?, last_seen=? where id=?', (json.dumps(req), time.time(), dev))
            if r['approved'] and r['pending_token']:
                c.execute('update devices set pending_token=null where id=?', (dev,))
                return self.send_json(200, {'status': 'approved', 'token': r['pending_token'], 'name': r['name']})
            return self.send_json(200, {'status': 'approved' if r['approved'] else 'pending', 'code': r['code']})

    def poll(self, d):
        now = time.time()
        tel = json.loads(d['telemetry'] or '{}')
        pct = tel.get('battery_pct')
        low = False
        if pct is not None:
            low = _battery_paused.get(d['id'], False)
            low = pct < 40 if low else pct < 25
            if low != _battery_paused.get(d['id'], False):
                self.log_message('battery %s %s %d%% charging=%s', 'pause' if low else 'resume', d['name'], pct, tel.get('charging'))
            _battery_paused[d['id']] = low
            if pct < 10:
                return self.send_json(204)
        with _lock, db() as c:
            # the agent only asks when idle, so a job still running here was lost (agent or device restart)
            for j in c.execute("select id, attempts from jobs where device in (?, ?) and state='running'", (d['id'], d['name'])).fetchall():
                if j['attempts'] >= ATTEMPTS:
                    c.execute("update jobs set state='failed', status='lost', finished=? where id=?", (now, j['id']))
                else:
                    c.execute("update jobs set state='queued', started=null where id=?", (j['id'],))
            fetch = 1 if d['send_roms'] and fetch_ok(d) else 0
            q = "select * from jobs where device=? and state='queued' and (label != 'fetch' or ?) order by priority desc, id limit 1"
            if low:
                # Low battery: only ROM downloads, which hardly load the device
                q = "select * from jobs where device=? and state='queued' and label = 'fetch' and ? order by priority desc, id limit 1"
            j = c.execute(q, (d['name'], fetch)).fetchone() or c.execute(q, (d['id'], fetch)).fetchone()
            if not j:
                return self.send_json(204)
            c.execute("update jobs set state='running', started=?, attempts=attempts+1 where id=?", (now, j['id']))
        spec = json.loads(j['spec'])
        spec.update(id=j['id'], batch=j['batch'], seq=j['seq'], label=j['label'])
        if isinstance(spec.get('rom'), dict):
            spec['rom']['download'] = bool(d['send_roms'])
        self.send_json(200, spec)

    @staticmethod
    def agent_apks():
        apks = []
        for f in os.listdir(DIST) if os.path.isdir(DIST) else []:
            m = re.fullmatch(r'esporga-agent-(\d+)\.(\d+)\.(\d+)\.apk', f)
            if m:
                apks.append((tuple(map(int, m.groups())), f))
        return [f for _, f in sorted(apks)]

    def agent_latest(self):
        apks = self.agent_apks()
        if not apks:
            return self.send_json(404)
        self.send_response(302)
        self.send_header('Location', '/dl/' + apks[-1])
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def agent_file(self, name):
        if name not in self.agent_apks():
            return self.send_json(404)
        self.send_file(os.path.join(DIST, name), 'application/vnd.android.package-archive', name)

    @staticmethod
    def installer(kind):
        return 'install.ps1' if kind == 'windows' else 'install.sh'

    def package_file(self, kind, name):
        dist = os.path.join(DIST, kind)
        ext = r'\.zip' if kind == 'windows' else r'\.tar\.gz'
        installer = self.installer(kind)
        m = re.fullmatch(r'latest-([a-z0-9_]+)', name)
        if m:
            pk = sorted((tuple(map(int, g.groups())), f) for f in (os.listdir(dist) if os.path.isdir(dist) else [])
                        for g in [re.fullmatch(rf'esporga-{kind}-{m.group(1)}-(\d+)\.(\d+)\.(\d+){ext}', f)] if g)
            if not pk:
                return self.send_json(404)
            name = pk[-1][1]
        elif name != installer and not re.fullmatch(rf'esporga-{kind}-[a-z0-9_]+-\d+\.\d+\.\d+{ext}', name):
            return self.send_json(404)
        path = os.path.join(dist, name)
        if not os.path.isfile(path):
            return self.send_json(404)
        self.send_file(path, 'text/plain; charset=utf-8' if name == installer else
                       'application/zip' if name.endswith('.zip') else 'application/gzip',
                       None if name == installer else name)

    def send_file(self, path, ctype, attachment):
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        if attachment:
            self.send_header('Content-Disposition', f'attachment; filename="{attachment}"')
        self.send_header('Content-Length', str(os.path.getsize(path)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        with open(path, 'rb') as f:
            shutil.copyfileobj(f, self.wfile)

    def blob(self, d, sha):
        with db() as c:
            r = c.execute('select * from blobs where sha256=?', (sha,)).fetchone()
        if not r or not os.path.exists(r['path']):
            return self.send_json(404)
        if (r['rom'] or is_rom_file(r['name'], r['path'])) and not d['send_roms']:
            return self.send_json(403, {'error': 'sending ROMs is off for this device'})
        size = os.path.getsize(r['path'])
        start, end = 0, size - 1
        rng = self.headers.get('Range', '')
        if rng.startswith('bytes='):
            try:
                a, _, z = rng[6:].partition('-')
                start, end = int(a), (int(z) if z.strip() else size - 1)
            except ValueError:
                start, end = 0, size - 1
        start, end = max(0, min(start, size)), max(0, min(end, size - 1))
        partial = start > 0 or end < size - 1
        self.send_response(206 if partial else 200)
        self.send_header('Content-Type', 'application/octet-stream')
        self.send_header('Content-Length', str(max(0, end - start + 1)))
        if partial:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        left = max(0, end - start + 1)
        with open(r['path'], 'rb') as f:
            f.seek(start)
            while left:
                chunk = f.read(min(1 << 20, left))
                if not chunk:
                    break
                left -= len(chunk)
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    return

    def result(self, d, job):
        try:
            jid = int(job)
            data = self.read_body()
        except Exception:
            return self.send_json(400)
        with db() as c:
            j = c.execute('select * from jobs where id=?', (jid,)).fetchone()
        if not j or j['device'] not in (d['name'], d['id']):
            return self.send_json(404)
        out = f'{RESULTS}/{jid}'
        os.makedirs(out, exist_ok=True)
        with open(f'{out}/result.tar.gz', 'wb') as f:
            f.write(data)
        try:
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as t:
                for m in t.getmembers():
                    if not m.isfile() or m.name.startswith('/') or '..' in m.name.split('/'):
                        continue
                    dest = os.path.join(out, m.name)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    src, left = t.extractfile(m), 64 << 20
                    with open(dest, 'wb') as fh:
                        while left > 0:
                            chunk = src.read(min(left, 1 << 20))
                            if not chunk:
                                break
                            fh.write(chunk)
                            left -= len(chunk)
        except Exception as e:
            self.log_message('result %s: bad archive %s', jid, e)
        status = self.headers.get('X-Esporga-Status', 'done')
        try:
            code = int(self.headers.get('X-Esporga-Exit', '0'))
        except ValueError:
            code = -1
        with db() as c:
            if status == 'interrupted':
                c.execute("update jobs set state='queued', started=null, attempts=max(attempts-1, 0) where id=?", (jid,))
                shutil.rmtree(out, ignore_errors=True)
            else:
                c.execute('update jobs set state=?, status=?, exit_code=?, finished=? where id=?',
                          ('done' if status == 'done' else 'failed', status, code, time.time(), jid))
        self.log_message('result %s %s exit %s %d bytes', jid, status, code, len(data))
        self.send_json(204)


def agent_info(d):
    tel = json.loads(d['telemetry'] or '{}') if d['telemetry'] else {}
    return tel.get('device') or (json.loads(d['info']) if d['info'] else {})


def fetch_ok(d):
    """Fetch jobs (ROMs into the ROM folder chosen at install) go only to agents that know them: Windows 0.1.3 and
    Android 0.1.6 and later."""
    i = agent_info(d)
    try:
        version = tuple(map(int, str(i.get('agent', '0')).split('.')))
    except ValueError:
        return False
    if i.get('os') == 'windows':
        return version >= (0, 1, 3)
    return bool(i.get('android')) and version >= (0, 1, 6)


def opt_list(args, flag):
    return [args[i + 1] for i, a in enumerate(args) if a == flag]


def opt(args, flag, default=None):
    return args[args.index(flag) + 1] if flag in args else default


def cmd_serve(args):
    host, port = opt(args, '--host', '127.0.0.1'), int(opt(args, '--port', '8790'))
    srv = ThreadingHTTPServer((host, port), Handler)
    srv.daemon_threads = True
    sys.stderr.write(f'esporga serving on {host}:{port}, data in {ROOT}\n')
    srv.serve_forever()


def cmd_devices(_):
    with db() as c:
        for r in c.execute('select * from devices order by created'):
            info = json.loads(r['info'] or '{}')
            if r['telemetry']:
                info.update(json.loads(r['telemetry']).get('device') or {})
            seen = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(r['last_seen'] or 0))
            print(f"{r['name']:12s} {'approved' if r['approved'] else 'pending ':8s} code {r['code']}  "
                  f"roms {'sent' if r['send_roms'] else 'own '}  {info.get('model', '')} "
                  f"{info.get('gpu', '')} {info.get('os', '')} {info.get('android', '')} agent {info.get('agent', '')}  last seen {seen}")
            if r['telemetry']:
                print(f"             telemetry {r['telemetry'][:200]}")


def cmd_approve(args):
    code = args[0].upper()
    name = opt(args, '--name')
    send = '--send-roms' in args
    token = secrets.token_urlsafe(32)
    with db() as c:
        r = c.execute('select * from devices where code=? and approved=0', (code,)).fetchone()
        if not r:
            sys.exit(f'no pending device with code {code}')
        c.execute('update devices set approved=1, token_hash=?, pending_token=?, name=?, send_roms=? where id=?',
                  (token_hash(token), token, name or r['name'], int(send), r['id']))
    print(f'approved {name or r["name"]} ({r["id"]}), sending ROMs {"on" if send else "off"}')


def cmd_device(args):
    name, value = args[0], opt(args, '--send-roms')
    if value not in ('on', 'off'):
        sys.exit('usage: esporga.py device <name> --send-roms on|off')
    with db() as c:
        n = c.execute('update devices set send_roms=? where name=? or id=?', (int(value == 'on'), name, name)).rowcount
    if not n:
        sys.exit(f'no device {name}')
    print(f'{name}: sending ROMs {value}')


def cmd_roms(args):
    device = opt(args, '--device')
    with db() as c:
        d = c.execute('select * from devices where name=? or id=?', (device, device)).fetchone()
    if not d or not (agent_info(d).get('os') == 'windows' or agent_info(d).get('android')):
        sys.exit(f'{device}: fetch jobs are for Windows and Android agents')
    if not d['send_roms']:
        sys.exit(f'{device}: sending ROMs is off (esporga.py device {device} --send-roms on)')
    if '--all' in args:
        games = sorted(g for g in os.listdir(GOLD) if os.path.isfile(f'{GOLD}/{g}/manifest.json') and
                       json.load(open(f'{GOLD}/{g}/manifest.json')).get('states'))
    elif '--games-file' in args:
        games = [l.split()[0] for l in open(opt(args, '--games-file')) if l.strip()]
    else:
        games = opt(args, '--games', '').split(',')
    batch = opt(args, '--batch', time.strftime(f'roms-{device}-%Y%m%d-%H%M%S'))
    seen, seq = set(), 0
    for g in [g for g in games if g]:
        rom_path = f"{ROMS}/{json.load(open(f'{GOLD}/{g}/manifest.json'))['rom']}"
        if not os.path.isfile(rom_path):
            print(f'{g}: no ROM at {rom_path}')
            continue
        sha, size = add_blob(rom_path, rom=True)
        if sha in seen:
            continue
        seen.add(sha)
        spec = {'kind': 'fetch', 'game': g, 'roms': [{'sha256': sha, 'size': size, 'name': os.path.basename(rom_path)}]}
        with db() as c:
            c.execute('insert into jobs(device, batch, seq, label, spec, created, priority) values(?,?,?,?,?,?,?)',
                      (device, batch, seq, 'fetch', json.dumps(spec), time.time(), int(opt(args, '--priority', '0'))))
        seq += 1
    print(f'batch {batch}: {seq} ROMs for {device}' + ('' if fetch_ok(d) else ' (queued until its agent takes fetch jobs)'))


def cmd_driver(args):
    name, path = args[0], args[1]
    sha, size = add_blob(path, f'{name}.zip', copy=True)
    with db() as c:
        c.execute('insert or replace into drivers(name, sha256) values(?,?)', (name, sha))
    print(f'driver {name} {sha[:12]} {size} bytes')


def device_drivers(c, device):
    r = c.execute('select telemetry from devices where name=?', (device,)).fetchone()
    return (json.loads(r['telemetry']).get('drivers') or []) if r and r['telemetry'] else []


def cmd_drivers(_):
    with db() as c:
        for r in c.execute('select * from drivers order by name'):
            print(f"registered  {r['name']:20s} {r['sha256'][:12]}")
        for d in c.execute('select name from devices order by created').fetchall():
            for x in device_drivers(c, d['name']):
                print(f"{d['name']:10s}  {x.get('name', ''):28s} {x.get('version', ''):18s} {x['sha256'][:12]}  {x.get('path', '')}")


def cmd_submit(args):
    device, game, frame = opt(args, '--device'), opt(args, '--game'), int(opt(args, '--state'))
    cores = opt(args, '--cores').split(',')
    drivers = opt(args, '--drivers', 'stock').split(',')
    reps, frames, load_at = int(opt(args, '--reps', '4')), int(opt(args, '--frames', '450')), int(opt(args, '--load-at', '30'))
    shots = [int(x) for x in opt(args, '--shots', '').split(',') if x]
    batch = opt(args, '--batch', time.strftime('b%Y%m%d-%H%M%S'))
    options = dict(kv.split('=', 1) for kv in opt_list(args, '--option'))
    env = dict(DEFAULT_ENV)
    env.update(dict(kv.split('=', 1) for kv in opt_list(args, '--env')))
    gdir = os.path.abspath(game if os.path.isabs(game) else os.path.join(GOLD, game))
    man = json.load(open(f'{gdir}/manifest.json'))
    st_keys = next((e.get('keys') for e in man.get('states', []) if str(e.get('frame')) == str(frame)), None)
    if isinstance(st_keys, str) and ':' in st_keys and 'AZAHAR_KEYS' not in env:
        env['AZAHAR_KEYS'] = st_keys
    rom_path = f"{ROMS}/{man['rom']}"
    rom_sha, rom_size = add_blob(rom_path, rom=True)
    try:
        rom_tid, rom_usize = rom_ident(rom_path)
    except Exception:
        rom_tid, rom_usize = '', 0
    rom = {'sha256': rom_sha, 'size': rom_size, 'name': os.path.basename(rom_path), 'title_id': rom_tid, 'usize': rom_usize}
    with db() as c:
        dr = c.execute('select info from devices where name=? or id=?', (device, device)).fetchone()
    windows = bool(dr and dr['info'] and json.loads(dr['info']).get('os') == 'windows')
    st_path = f'{gdir}/states/{frame}.state'
    if windows and GOLD_WIN:
        st_path = f'{GOLD_WIN}/{os.path.basename(gdir)}/states/{frame}.state'
        if not os.path.isfile(st_path):
            sys.exit(f'{os.path.basename(gdir)} {frame}: no Windows copy of the state in {GOLD_WIN}')
    st_sha, _ = add_blob(st_path, f'{frame}.state', copy=True)
    saves_sha, _ = add_bytes(tar_dir(f'{gdir}/states/saves', ['sdmc', 'nand', 'sysdata']), 'saves.tar')
    cores_dir = opt(args, '--cores-dir', CORES_WIN if windows else CORES)
    core_specs = {}
    for name in cores:
        p = next((f'{cores_dir}/{name}/azahar_libretro.{e}' for e in ('so', 'dll') if os.path.isfile(f'{cores_dir}/{name}/azahar_libretro.{e}')),
                 f'{cores_dir}/{name}/azahar_libretro.so')
        sha, size = add_blob(p, f'{name}.{p.rsplit(".", 1)[1]}', copy=True)
        build = f'{cores_dir}/{name}/build.json'
        core_specs[name] = {'name': name, 'sha256': sha, 'size': size,
                            'build': json.load(open(build)).get('sha', '')[:12] if os.path.isfile(build) else ''}
    drv_specs = {}
    with db() as c:
        for name in drivers:
            if name == 'stock':
                drv_specs[name] = {'name': 'stock'}
                continue
            r = c.execute('select sha256 from drivers where name=?', (name,)).fetchone()
            if r:
                drv_specs[name] = {'name': name, 'sha256': r['sha256']}
                continue
            found = [d for d in device_drivers(c, device) if name.lower() in
                     (d.get('name', '') + ' ' + d.get('description', '') + ' ' + os.path.basename(d.get('path', ''))).lower()]
            if len({d['sha256'] for d in found}) != 1:
                sys.exit(f'driver {name}: ' + ('; '.join(f"{d.get('name')} {d.get('version')} {d['path']}" for d in found) or
                                               f'not registered and not on {device} (esporga.py drivers)'))
            d = found[0]
            drv_specs[name] = {'name': name, 'sha256': d['sha256'], 'lib': d.get('lib', ''), 'source': 'device',
                               'meta': f"{d.get('name')} {d.get('version')}"}
    pairs = [(c_, d_) for d_ in drivers for c_ in cores]
    cache = opt(args, '--shader-cache', 'warm')
    order = [(-1, p_) for p_ in pairs] if cache == 'warm' and '--no-warmup' not in args else []
    for rep in range(reps):
        order += [(rep, p_) for p_ in (pairs if rep % 2 == 0 else list(reversed(pairs)))]
    seq = 0
    with db() as c:
        for rep, (core, drv) in order:
            spec = {'core': core_specs[core], 'driver': drv_specs[drv], 'rom': rom,
                    'saves': {'sha256': saves_sha}, 'state': {'sha256': st_sha, 'frame': frame},
                    'game': os.path.basename(gdir), 'frames': frames, 'load_at': load_at, 'shots': shots,
                    'timeout_s': int(opt(args, '--timeout', '300')), 'options': options, 'env': env, 'rep': rep,
                    'shader_cache': cache, **({'api': opt(args, '--api', '')} if opt(args, '--api', '') else {}),
                    'cooldown': {'delta_c': float(opt(args, '--cooldown-c', '2')),
                                 'max_s': int(opt(args, '--cooldown-max', '0'))}}
            c.execute('insert into jobs(device, batch, seq, label, spec, created, priority) values(?,?,?,?,?,?,?)',
                      (device, batch, seq, f'{core}/{drv}', json.dumps(spec), time.time(), int(opt(args, '--priority', '0'))))
            seq += 1
    print(f'batch {batch}: {seq} runs on {device}')


def cmd_cancel(args):
    with db() as c:
        n = c.execute("update jobs set state='cancelled', finished=? where batch=? and state='queued'", (time.time(), args[0])).rowcount
    print(f'cancelled {n} queued runs of {args[0]}')


def cmd_jobs(args):
    batch = opt(args, '--batch')
    q = 'select * from jobs' + (' where batch=?' if batch else '') + ' order by id desc limit 60'
    with db() as c:
        for r in c.execute(q, (batch,) if batch else ()):
            dur = f"{(r['finished'] or time.time()) - r['started']:.0f}s" if r['started'] else ''
            print(f"{r['id']:5d} {r['batch']:22s} {r['seq']:3d} {r['label']:28s} {r['state']:8s} {r['status'] or '':10s} "
                  f"exit {r['exit_code'] if r['exit_code'] is not None else '':4} {dur}")


def cmd_results(args):
    import statistics
    batch = args[0]
    a, b = int(opt(args, '--from', '151')), int(opt(args, '--to', '420'))
    groups, cold = {}, {}
    with db() as c:
        rows = c.execute('select * from jobs where batch=? order by seq', (batch,)).fetchall()
    for r in rows:
        if r['state'] != 'done':
            groups.setdefault(r['label'], []).append(None)
            continue
        try:
            d = dict(tuple(map(int, l.split())) for l in open(f"{RESULTS}/{r['id']}/perf.log") if l.strip())
            ms = [d[f] / 1000 for f in range(a, b + 1) if f in d]
            try:
                state = json.load(open(f"{RESULTS}/{r['id']}/job.json")).get('shader_cache', 'cold')
            except Exception:
                state = 'cold'
            if state == 'cold' and json.loads(r['spec']).get('shader_cache') == 'warm':
                cold.setdefault(r['label'], []).extend(ms)
                continue
            groups.setdefault(r['label'], []).append(statistics.median(ms) if ms else None)
        except Exception:
            groups.setdefault(r['label'], []).append(None)
    for label, meds in groups.items():
        ok = [m for m in meds if m is not None]
        line = ' '.join(f'{m:.2f}' if m is not None else '--' for m in meds)
        print(f'{label:28s} median of runs {statistics.median(ok):.2f} ms  runs: {line}' if ok else f'{label:28s} no results')
    for label, ms in cold.items():
        ms = sorted(ms)
        print(f'{label:28s} cold run p50 {statistics.median(ms):.2f} p99 {ms[int(0.99 * (len(ms) - 1))]:.2f} max {ms[-1]:.2f} ms')


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    init()
    cmd, args = sys.argv[1], sys.argv[2:]
    {'serve': cmd_serve, 'devices': cmd_devices, 'approve': cmd_approve, 'device': cmd_device, 'driver': cmd_driver,
     'drivers': cmd_drivers, 'submit': cmd_submit, 'roms': cmd_roms, 'jobs': cmd_jobs, 'results': cmd_results,
     'cancel': cmd_cancel}.get(cmd, lambda _: sys.exit(__doc__))(args)


if __name__ == '__main__':
    main()
