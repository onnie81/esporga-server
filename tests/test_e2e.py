# Copyright © 2026 Danele Murua
# SPDX-License-Identifier: MIT
"""End to end: a server on a free local port, the fake agent enrolled and approved, one job against a synthetic golden."""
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
        write(f'{t}/goldens/demo/manifest.json', json.dumps({
            'title': 'Demo', 'rom': 'demo/demo.3ds',
            'states': [{'frame': 600, 'state': 'states/600.state', 'keys': '40:a*2'}]}).encode())
        write(f'{t}/goldens/demo/states/600.state', b'state')
        write(f'{t}/goldens/demo/states/saves/sdmc/save.bin', b'save')
        write(f'{t}/cores/demo/azahar_libretro.so', b'core')
        write(f'{t}/cores/demo/build.json', json.dumps({'sha': 'abcdef0123456789'}).encode())
        write(f'{t}/server-roms/demo/demo.3ds', self.rom)
        write(f'{t}/agent-roms/somewhere/renamed.3ds', self.rom)
        self.port = free_port()
        self.env = dict(os.environ, ESPORGA_HOME=f'{t}/data', ESPORGA_GOLDENS=f'{t}/goldens', ESPORGA_CORES=f'{t}/cores',
                        ESPORGA_ROMS=f'{t}/server-roms')
        self.server = subprocess.Popen([sys.executable, SERVER, 'serve', '--port', str(self.port)], env=self.env,
                                       stderr=subprocess.DEVNULL)
        self.url = f'http://127.0.0.1:{self.port}'
        for _ in range(100):
            try:
                urllib.request.urlopen(self.url + '/v1/ping', timeout=1)
                break
            except OSError:
                time.sleep(0.1)

    def tearDown(self):
        self.server.terminate()
        self.server.wait()
        self.tmp.cleanup()

    def cli(self, *args):
        return subprocess.run([sys.executable, SERVER, *args], env=self.env, check=True, capture_output=True, text=True).stdout

    def enroll(self, agent_args):
        agent = subprocess.Popen([sys.executable, AGENT, self.url, f'{self.tmp.name}/agent', *agent_args],
                                 stdout=subprocess.PIPE, text=True)
        line = agent.stdout.readline()
        self.assertTrue(line.startswith('pending, code '), line)
        self.cli('approve', line.split()[-1], '--name', 'dev1')
        return agent

    def submit(self, batch):
        self.cli('submit', '--device', 'dev1', '--game', 'demo', '--state', '600', '--cores', 'demo', '--reps', '1',
                 '--no-warmup', '--frames', '300', '--batch', batch, '--priority', '5')

    def jobs(self, batch):
        with sqlite3.connect(f'{self.tmp.name}/data/esporga.db') as c:
            return c.execute('select id, state, status, priority, spec from jobs where batch=?', (batch,)).fetchall()

    def test_job_runs_and_rom_stays_on_device(self):
        agent = self.enroll(['--roms', f'{self.tmp.name}/agent-roms', '--jobs', '1'])
        self.submit('t1')
        out = agent.communicate(timeout=60)[0]
        self.assertIn('done', out)
        [(jid, state, status, priority, spec)] = self.jobs('t1')
        self.assertEqual((state, status, priority), ('done', 'done', 5))
        rom = json.loads(spec)['rom']
        sha = hashlib.sha256(self.rom).hexdigest()
        self.assertEqual((rom['name'], rom['path'], rom['sha256'], rom['size']), ('demo.3ds', 'demo/demo.3ds', sha, len(self.rom)))
        self.assertEqual(json.loads(spec)['env']['AZAHAR_KEYS'], '40:a*2')
        with open(f'{self.tmp.name}/data/results/{jid}/frames.log') as f:
            frames = f.read().splitlines()
        self.assertEqual(len(frames), 300)
        self.assertIn('median of runs 5.00 ms', self.cli('results', 't1'))
        with open(f'{self.tmp.name}/agent/agent.json') as f:
            token = json.load(f)['token']
        r = urllib.request.Request(f'{self.url}/v1/blob/{sha}', headers={'Authorization': 'Bearer ' + token})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(r)
        self.assertEqual(e.exception.code, 404)

    def test_job_fails_without_the_rom(self):
        agent = self.enroll(['--jobs', '1'])
        self.submit('t2')
        agent.communicate(timeout=60)
        [(_, state, status, _, _)] = self.jobs('t2')
        self.assertEqual((state, status), ('failed', 'no-rom'))

    def test_rom_registered_by_an_older_server_is_not_served(self):
        agent = self.enroll(['--once'])
        agent.communicate(timeout=60)
        rom = f'{self.tmp.name}/server-roms/demo/demo.3ds'
        sha = hashlib.sha256(self.rom).hexdigest()
        with sqlite3.connect(f'{self.tmp.name}/data/esporga.db') as c:
            c.execute('insert into blobs(sha256, name, size, path, mtime, added) values(?,?,?,?,?,?)',
                      (sha, 'demo.3ds', len(self.rom), rom, os.path.getmtime(rom), time.time()))
        with open(f'{self.tmp.name}/agent/agent.json') as f:
            token = json.load(f)['token']
        r = urllib.request.Request(f'{self.url}/v1/blob/{sha}', headers={'Authorization': 'Bearer ' + token})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(r)
        self.assertEqual(e.exception.code, 404)

    def test_unapproved_device_is_refused(self):
        r = urllib.request.Request(f'{self.url}/v1/poll', headers={'Authorization': 'Bearer nope'})
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(r)
        self.assertEqual(e.exception.code, 401)


if __name__ == '__main__':
    unittest.main()
