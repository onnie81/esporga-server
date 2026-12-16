# Copyright © 2026 Danele Murua
# SPDX-License-Identifier: MIT
"""End to end: a server on a free local port, the fake agent enrolled and approved, jobs against a synthetic golden."""
import hashlib, json, os, socket, sqlite3, subprocess, sys, tempfile, time, unittest, urllib.error, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, '..', 'esporga.py')
AGENT = os.path.join(HERE, '..', 'fake_agent.py')


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = self.tmp.name
        self.rom = os.urandom(4096)
        self.rom_sha = hashlib.sha256(self.rom).hexdigest()
        write(f'{t}/goldens/demo/manifest.json', json.dumps({
            'title': 'Demo', 'rom': 'demo/demo.3ds',
            'states': [{'frame': 600, 'state': 'states/600.state', 'keys': '40:a*2'}]}).encode())
        write(f'{t}/goldens/demo/states/600.state', b'state')
        write(f'{t}/goldens/demo/states/saves/sdmc/save.bin', b'save')
        write(f'{t}/cores/demo/azahar_libretro.so', b'core')
        write(f'{t}/cores/demo/build.json', json.dumps({'sha': 'abcdef0123456789'}).encode())
        write(f'{t}/server-roms/demo/demo.3ds', self.rom)
        os.makedirs(f'{t}/agent-roms')
        self.port = free_port()
        self.env = dict(os.environ, ESPORGA_HOME=f'{t}/data', ESPORGA_GOLDENS=f'{t}/goldens', ESPORGA_CORES=f'{t}/cores',
                        ESPORGA_ROMS=f'{t}/server-roms')
        self.url = f'http://127.0.0.1:{self.port}'
        self.server = None

    def start_server(self):
        self.server = subprocess.Popen([sys.executable, SERVER, 'serve', '--port', str(self.port)], env=self.env,
                                       stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                urllib.request.urlopen(self.url + '/v1/ping', timeout=1)
                return
            except OSError:
                time.sleep(0.1)

    def tearDown(self):
        if self.server:
            self.server.terminate()
            self.server.wait()
        self.tmp.cleanup()

    def cli(self, *args, check=True):
        return subprocess.run([sys.executable, SERVER, *args], env=self.env, check=check, capture_output=True, text=True)

    def enroll(self, approve_args=(), agent_args=()):
        agent = subprocess.Popen([sys.executable, AGENT, self.url, f'{self.tmp.name}/agent', '--roms', f'{self.tmp.name}/agent-roms',
                                  *agent_args], stdout=subprocess.PIPE, text=True)
        line = agent.stdout.readline()
        self.assertTrue(line.startswith('pending, code '), line)
        self.cli('approve', line.split()[-1], '--name', 'dev1', *approve_args)
        return agent

    def submit(self, batch):
        self.cli('submit', '--device', 'dev1', '--game', 'demo', '--state', '600', '--cores', 'demo', '--reps', '1',
                 '--no-warmup', '--frames', '300', '--batch', batch, '--priority', '5')

    def jobs(self, batch):
        with sqlite3.connect(f'{self.tmp.name}/data/esporga.db') as c:
            return c.execute('select id, state, status, priority, spec from jobs where batch=?', (batch,)).fetchall()

    def wait_job(self, batch):
        for _ in range(600):
            rows = self.jobs(batch)
            if rows and rows[0][1] in ('done', 'failed'):
                return rows[0]
            time.sleep(0.1)
        self.fail(f'{batch} did not finish')

    def token(self):
        with open(f'{self.tmp.name}/agent/agent.json') as f:
            return json.load(f)['token']

    def get_blob(self, sha, token):
        r = urllib.request.Request(f'{self.url}/v1/blob/{sha}', headers={'Authorization': 'Bearer ' + token})
        try:
            with urllib.request.urlopen(r) as resp:
                return resp.status
        except urllib.error.HTTPError as e:
            return e.code

    def agent_roms(self):
        out = {}
        for dp, _, fs in os.walk(f'{self.tmp.name}/agent-roms'):
            for f in fs:
                with open(os.path.join(dp, f), 'rb') as fh:
                    out[f] = hashlib.sha256(fh.read()).hexdigest()
        return out

    def test_missing_rom_is_uploaded_to_a_device_with_sending_on(self):
        self.start_server()
        agent = self.enroll(['--send-roms'], ['--jobs', '1'])
        self.submit('t1')
        self.assertIn('done', agent.communicate(timeout=60)[0])
        jid, state, status, priority, spec = self.jobs('t1')[0]
        self.assertEqual((state, status, priority), ('done', 'done', 5))
        rom = json.loads(spec)['rom']
        self.assertEqual((rom['sha256'], rom['size'], rom['name']), (self.rom_sha, len(self.rom), 'demo.3ds'))
        self.assertEqual(self.agent_roms(), {'demo.3ds': self.rom_sha})
        with open(f'{self.tmp.name}/data/results/{jid}/job.json') as f:
            self.assertTrue(json.load(f)['spec']['rom']['download'])
        with open(f'{self.tmp.name}/data/results/{jid}/frames.log') as f:
            self.assertEqual(len(f.read().splitlines()), 300)
        self.assertIn('median of runs 5.00 ms', self.cli('results', 't1').stdout)

    def test_device_with_sending_off_gets_403_and_no_rom(self):
        self.start_server()
        agent = self.enroll([], ['--jobs', '1'])
        self.submit('t2')
        agent.communicate(timeout=60)
        _, state, status, _, spec = self.jobs('t2')[0]
        self.assertEqual((state, status), ('failed', 'no-rom'))
        self.assertEqual(self.agent_roms(), {})
        self.assertEqual(self.get_blob(self.rom_sha, self.token()), 403)
        self.assertEqual(self.get_blob(json.loads(spec)['core']['sha256'], self.token()), 200)

    def test_device_with_its_own_copy_uses_it(self):
        write(f'{self.tmp.name}/agent-roms/elsewhere/renamed.3ds', self.rom)
        self.start_server()
        agent = self.enroll([], ['--jobs', '1'])
        self.submit('t3')
        agent.communicate(timeout=60)
        self.assertEqual(self.jobs('t3')[0][1:3], ('done', 'done'))
        self.assertEqual(self.agent_roms(), {'renamed.3ds': self.rom_sha})

    def test_toggling_takes_effect_on_the_next_poll(self):
        self.start_server()
        agent = self.enroll([], ['--jobs', '2'])
        self.submit('t4')
        self.assertEqual(self.wait_job('t4')[1:3], ('failed', 'no-rom'))
        self.assertEqual(self.get_blob(self.rom_sha, self.token()), 403)
        self.assertIn('sending ROMs on', self.cli('device', 'dev1', '--send-roms', 'on').stdout)
        self.assertIn('roms sent', self.cli('devices').stdout)
        self.assertEqual(self.get_blob(self.rom_sha, self.token()), 200)
        self.submit('t5')
        agent.communicate(timeout=60)
        self.assertEqual(self.jobs('t5')[0][1:3], ('done', 'done'))
        self.assertEqual(self.agent_roms(), {'demo.3ds': self.rom_sha})

    def test_roms_command_fills_the_rom_folder(self):
        self.start_server()
        agent = self.enroll([], ['--os', 'windows', '--agent', '0.1.3', '--jobs', '1'])
        refused = self.cli('roms', '--device', 'dev1', '--games', 'demo', check=False)
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn('sending ROMs is off', refused.stderr)
        self.cli('device', 'dev1', '--send-roms', 'on')
        self.assertIn('1 ROMs for dev1', self.cli('roms', '--device', 'dev1', '--games', 'demo', '--batch', 'f1').stdout)
        self.assertIn('fetch', agent.communicate(timeout=60)[0])
        self.assertEqual(self.jobs('f1')[0][1:3], ('done', 'done'))
        self.assertEqual(self.agent_roms(), {'demo.3ds': self.rom_sha})

    def test_database_of_an_older_server_starts_with_sending_off(self):
        os.makedirs(f'{self.tmp.name}/data')
        token = 'old-token'
        rom = f'{self.tmp.name}/server-roms/demo/demo.3ds'
        with sqlite3.connect(f'{self.tmp.name}/data/esporga.db') as c:
            c.executescript('''
create table devices(id text primary key, name text, info text, code text, token_hash text, pending_token text,
  approved integer default 0, created real, last_seen real, telemetry text);
create table blobs(sha256 text primary key, name text, size integer, path text, mtime real, added real);
create table drivers(name text primary key, sha256 text);
create table jobs(id integer primary key autoincrement, device text, batch text, seq integer, label text, spec text,
  state text default 'queued', attempts integer default 0, created real, started real, finished real, status text, exit_code integer);
''')
            c.execute("insert into devices(id, name, info, code, token_hash, approved) values('d1', 'old', '{}', 'ABCDEF', ?, 1)",
                      (hashlib.sha256(token.encode()).hexdigest(),))
            c.execute('insert into blobs(sha256, name, size, path, mtime, added) values(?,?,?,?,?,?)',
                      (self.rom_sha, 'demo.3ds', len(self.rom), rom, os.path.getmtime(rom), time.time()))
        self.start_server()
        self.assertIn('roms own', self.cli('devices').stdout)
        self.assertEqual(self.get_blob(self.rom_sha, token), 403)
        self.cli('device', 'old', '--send-roms', 'on')
        self.assertEqual(self.get_blob(self.rom_sha, token), 200)

    def test_unapproved_device_is_refused(self):
        self.start_server()
        r = urllib.request.Request(f'{self.url}/v1/poll', headers={'Authorization': 'Bearer nope'})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(r)
        self.assertEqual(e.exception.code, 401)


if __name__ == '__main__':
    unittest.main()
