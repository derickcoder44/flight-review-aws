"""Unit tests for the scripts in server/. Run with: npm test"""
import base64
import contextlib
import datetime
import importlib.util
import io
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import uuid

SERVER = pathlib.Path(__file__).parent.parent / 'server'
sys.dont_write_bytecode = True


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, SERVER / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class LogKeeperTest(unittest.TestCase):
    """The keeper, with a dict for S3 and a pretend 1000-byte disk."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        k = self.keeper = load('log_keeper', 'log-keeper.py')
        k.DATA, k.LOGS, k.TMP = self.dir, self.dir + '/log_files', self.dir + '/tmp'
        os.mkdir(k.LOGS)
        os.mkdir(k.TMP)
        k.MIN_AGE, k.MIN_FREE, k.BUCKET = 0, 300, 'bucket'
        self.s3, self.s3_works, self.copies = {}, True, 0
        k.aws, k.s3_size = self.fake_aws, lambda i: len(self.s3[i]) if i in self.s3 else None
        k.free = lambda: 1000 - sum(e.stat().st_size for e in os.scandir(k.LOGS))
        self.db = sqlite3.connect(self.dir + '/logs.sqlite')
        self.addCleanup(self.db.close)
        self.db.execute('create table Logs (Id text)')
        self.db.commit()
        quiet = contextlib.redirect_stdout(io.StringIO())
        quiet.__enter__()
        self.addCleanup(quiet.__exit__, None, None, None)

    def fake_aws(self, *args):
        source, target = args[2], args[3]
        if not self.s3_works:
            return types.SimpleNamespace(returncode=1, stderr='no network')
        self.copies += 1
        if target.startswith('s3://'):
            self.s3[target.rsplit('/', 1)[1][:-4]] = pathlib.Path(source).read_bytes()
        else:
            pathlib.Path(target).write_bytes(self.s3[source.rsplit('/', 1)[1][:-4]])
        return types.SimpleNamespace(returncode=0, stderr='')

    def add(self, size):
        log_id = str(uuid.uuid4())
        path = pathlib.Path(self.keeper.LOGS, log_id + '.ulg')
        path.write_bytes(b'x' * size)
        self.db.execute('insert into Logs values (?)', (log_id,))
        self.db.commit()
        # make sure arrival times differ
        while os.stat(path).st_ctime_ns <= getattr(self, 'last', 0):
            os.utime(path)
        self.last = os.stat(path).st_ctime_ns
        return log_id

    def on_disk(self, log_id):
        return os.path.exists('%s/%s.ulg' % (self.keeper.LOGS, log_id))

    def test_nothing_moves_while_there_is_room(self):
        logs = [self.add(200), self.add(200)]
        self.keeper.make_room(300)
        self.assertTrue(all(map(self.on_disk, logs)))
        self.assertEqual(self.s3, {})

    def test_oldest_goes_first_and_only_as_many_as_needed(self):
        first, second, third = self.add(300), self.add(300), self.add(300)
        self.keeper.make_room(300)
        self.assertEqual([self.on_disk(i) for i in (first, second, third)], [False, True, True])
        self.assertEqual(list(self.s3), [first])

    def test_log_already_in_s3_is_not_copied_again(self):
        first = self.add(900)
        self.s3[first] = b'x' * 900
        self.keeper.make_room(300)
        self.assertFalse(self.on_disk(first))
        self.assertEqual(self.copies, 0)

    def test_log_stays_on_disk_if_s3_copy_fails(self):
        first = self.add(900)
        self.s3_works = False
        self.keeper.make_room(300)
        self.assertTrue(self.on_disk(first))

    def test_log_with_incomplete_s3_copy_is_copied_again(self):
        first = self.add(900)
        self.s3[first] = b'x' * 10
        self.keeper.make_room(300)
        self.assertFalse(self.on_disk(first))
        self.assertEqual(len(self.s3[first]), 900)

    def test_new_arrivals_are_left_alone(self):
        self.keeper.MIN_AGE = 120
        first = self.add(900)
        self.keeper.make_room(300)
        self.assertTrue(self.on_disk(first))

    def test_planted_links_are_not_followed(self):
        secret = pathlib.Path(self.dir, 'secret')
        secret.write_bytes(b'x' * 10)
        link = pathlib.Path(self.keeper.LOGS, str(uuid.uuid4()) + '.ulg')
        link.symlink_to(secret)
        self.keeper.make_room(10 ** 9)
        self.assertEqual(self.s3, {})
        self.assertTrue(link.is_symlink() and secret.exists())

    def test_other_files_are_left_alone(self):
        other = pathlib.Path(self.keeper.LOGS, 'notes.ulg')
        other.write_bytes(b'x' * 900)
        self.keeper.make_room(300)
        self.assertTrue(other.exists())

    def test_restore_brings_back_the_same_bytes(self):
        first = self.add(900)
        self.keeper.make_room(300)
        self.assertEqual(self.keeper.restore(first), 'ok')
        self.assertEqual(pathlib.Path(self.keeper.LOGS, first + '.ulg').read_bytes(), b'x' * 900)
        self.assertEqual(os.listdir(self.keeper.TMP), [])

    def test_restored_log_counts_as_newest(self):
        first, second = self.add(400), self.add(400)
        self.keeper.make_room(300)
        self.assertFalse(self.on_disk(first))
        self.keeper.restore(first)
        self.keeper.make_room(300)
        self.assertEqual([self.on_disk(first), self.on_disk(second)], [True, False])

    def test_deleted_log_is_not_restored(self):
        first = self.add(900)
        self.keeper.make_room(300)
        self.db.execute('delete from Logs')
        self.db.commit()
        self.assertEqual(self.keeper.restore(first), 'missing')

    def test_failed_download_leaves_nothing_behind(self):
        first = self.add(900)
        self.keeper.make_room(300)
        self.s3_works = False
        self.assertEqual(self.keeper.restore(first), 'failed')
        self.assertEqual(os.listdir(self.keeper.TMP), [])
        self.assertFalse(self.on_disk(first))

    def test_bad_ids_are_refused(self):
        for bad in ('', '../../etc/passwd', 'a' * 36, "x' or 1=1"):
            self.assertEqual(self.keeper.restore(bad), 'missing')


class BackupTest(unittest.TestCase):
    NOW = datetime.datetime(2027, 1, 10, tzinfo=datetime.timezone.utc)
    OBJECTS = [{'Key': 'data/log_files/kept.ulg', 'LastModified': '2027-01-01T00:00:00+00:00'},
               {'Key': 'data/log_files/gone.ulg', 'LastModified': '2027-01-01T00:00:00+00:00'},
               {'Key': 'data/log_files/new.ulg', 'LastModified': '2027-01-09T12:00:00Z'}]

    def setUp(self):
        self.backup = load('backup', 'backup.py')

    def test_only_old_logs_missing_from_the_database_are_removed(self):
        self.assertEqual(self.backup.deleted_keys(self.OBJECTS, {'kept'}, self.NOW),
                         ['data/log_files/gone.ulg'])

    def test_empty_database_removes_nothing(self):
        self.assertEqual(self.backup.deleted_keys(self.OBJECTS, set(), self.NOW), [])


class OverlayTest(unittest.TestCase):
    def setUp(self):
        self.path, self.finders = list(sys.path), list(sys.meta_path)
        self.overlay = load('overlay', 'overlay/sitecustomize.py')
        self.dir = tempfile.mkdtemp()
        self.addCleanup(self.clean)
        sys.path.insert(0, self.dir)

    def clean(self):
        sys.path[:], sys.meta_path[:] = self.path, self.finders
        sys.modules.pop('helper', None)
        shutil.rmtree(self.dir)

    def test_helper_is_patched_before_others_import_from_it(self):
        pathlib.Path(self.dir, 'helper.py').write_text(
            'def get_log_filename(log_id):\n    return %r + "/" + log_id + ".ulg"\n' % self.dir)
        asked = []
        self.overlay.fetch = asked.append
        from helper import get_log_filename
        log_id, present = str(uuid.uuid4()), str(uuid.uuid4())
        pathlib.Path(self.dir, present + '.ulg').touch()
        self.assertEqual(get_log_filename(log_id), '%s/%s.ulg' % (self.dir, log_id))
        get_log_filename(present)
        get_log_filename('../secret')
        self.assertEqual(asked, [log_id])

    def test_upload_limit_is_added_and_other_settings_kept(self):
        class Server:
            def __init__(self, apps, **kwargs):
                self.kwargs = kwargs
        self.overlay.patch_server(types.SimpleNamespace(Server=Server))
        server = Server({}, port=1, http_server_kwargs={'max_buffer_size': 5})
        self.assertEqual(server.kwargs, {'port': 1, 'http_server_kwargs': {
            'max_buffer_size': 5, 'max_body_size': 1024 ** 3}})

    def test_keeper_being_down_is_not_fatal(self):
        self.overlay.SOCKET = self.dir + '/none.sock'
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.overlay.fetch(str(uuid.uuid4()))
        self.assertIn('unavailable', output.getvalue())

    def test_fetch_talks_to_the_keeper(self):
        self.overlay.SOCKET = '/tmp/keeper-test-%d.sock' % os.getpid()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(lambda: (server.close(), os.unlink(self.overlay.SOCKET)))
        server.bind(self.overlay.SOCKET)
        server.listen()
        got = []

        def answer():
            conn, _ = server.accept()
            with conn:
                got.append(conn.makefile().readline())
                conn.sendall(b'ok\n')
        thread = threading.Thread(target=answer)
        thread.start()
        with contextlib.redirect_stdout(io.StringIO()):
            self.overlay.fetch('some-id')
        thread.join(5)
        self.assertEqual(got, ['some-id\n'])


class UploadGateTestBase(unittest.TestCase):
    def setUp(self):
        self.module = load('upload_gate', 'upload-gate.py')
        self.gate = self.make('site', 'secret')

    def make(self, site_key, secret, password='pw'):
        return self.module.Gate(password, site_key, secret, b'k' * 32, 'logs.example')

    def ask(self, gate, method='GET', path='/check', body='', usage=None, github=None, **headers):
        """One request over a real socket; returns (status, headers, body)."""
        path_ = '/tmp/gate-test-%d.sock' % os.getpid()
        server = self.module.Server(path_, self.module.handler(gate, usage, github))
        threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .01}).start()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.connect(path_)
                lines = ['%s %s HTTP/1.0' % (method, path), 'Content-Length: %d' % len(body)]
                lines += ['%s: %s' % (k.replace('_', '-'), v) for k, v in headers.items()]
                sock.sendall(('\r\n'.join(lines) + '\r\n\r\n' + body).encode())
                head, _, content = sock.makefile(newline='').read().partition('\r\n\r\n')
        finally:
            server.shutdown()
            server.server_close()
            os.unlink(path_)
        return int(head.split()[1]), head, content


class GitHubIdTest(UploadGateTestBase):
    """IDs signed with a throwaway key that stands in for GitHub's."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.folder)
        cls.keys = {}
        for name in ('github', 'attacker'):
            path = '%s/%s.pem' % (cls.folder, name)
            subprocess.run(['openssl', 'genrsa', '-out', path, '2048'], check=True, capture_output=True)
            out = subprocess.run(['openssl', 'rsa', '-in', path, '-modulus', '-noout'], check=True, capture_output=True)
            cls.keys[name] = int(out.stdout.decode().strip().split('=')[1], 16)

    def setUp(self):
        super().setUp()
        self.github = self.module.GitHubIds('https://logs.example', 'me/pipeline=42')
        self.fetches = 0
        def fetch_keys():
            self.fetches += 1
            return {'k1': (self.keys['github'], 65537)}
        self.github.fetch_keys = fetch_keys

    def token(self, signer='github', head=None, **claims):
        encode = lambda x: base64.urlsafe_b64encode(x).decode().rstrip('=')
        now = time.time()
        claims = {'iss': self.module.GITHUB, 'aud': 'https://logs.example', 'nbf': now - 5, 'exp': now + 300,
                  'repository': 'me/pipeline', 'repository_id': '42', **claims}
        signed = '.'.join(encode(json.dumps(x).encode()) for x in ({'alg': 'RS256', 'kid': 'k1', **(head or {})}, claims))
        signature = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', '%s/%s.pem' % (self.folder, signer)],
                                   input=signed.encode(), check=True, capture_output=True).stdout
        return 'Bearer %s.%s' % (signed, encode(signature))

    def test_real_id_is_accepted(self):
        self.assertEqual(self.github.repo(self.token()), 'me/pipeline')

    def test_everything_else_is_refused(self):
        now = time.time()
        bad = {'wrong key': self.token(signer='attacker'), 'other repo': self.token(repository='you/pipeline'),
               're-created repo': self.token(repository_id='43'), 'for another site': self.token(aud='https://other.example'),
               'expired': self.token(exp=now - 1), 'not yet valid': self.token(nbf=now + 600),
               'other issuer': self.token(iss='https://evil.example'), 'no algorithm': self.token(head={'alg': 'none'}),
               'other algorithm': self.token(head={'alg': 'HS256'}), 'unknown key': self.token(head={'kid': 'k2'}),
               'unsigned': self.token().rsplit('.', 1)[0] + '.', 'junk': 'Bearer a.b.c', 'empty': 'Bearer ',
               'list as repo': self.token(repository=['me/pipeline']), 'nothing': None}
        head, body, signature = self.token().split('.')
        bad['changed after signing'] = '.'.join((head, self.token(repository_id='042').split('.')[1], signature))
        with contextlib.redirect_stdout(io.StringIO()):
            for name, value in bad.items():
                self.assertIsNone(self.github.repo(value), name)

    def test_unknown_keys_do_not_hammer_github(self):
        for _ in range(5):
            self.github.repo(self.token(head={'kid': 'nope'}))
        self.assertEqual(self.fetches, 1)

    def test_id_only_opens_uploading_and_names_the_repo(self):
        full = types.SimpleNamespace(limit=40 * 10 ** 9, largest=1000, room_for=lambda size: size < 1000)
        def ask(uri='/upload', method='POST', path='/check', size='10'):
            return self.ask(self.gate, path=path, usage=full, github=self.github, Authorization=self.token(),
                            X_Forwarded_Uri=uri, X_Forwarded_Method=method, X_Upload_Size=size)
        status, head, _ = ask()
        self.assertEqual(status, 200)
        self.assertIn('X-Upload-Repo: me/pipeline', head)
        self.assertEqual(ask(size='1000')[0], 429)  # the same monthly limit
        self.assertEqual(ask(uri='/error_label')[0], 401)
        self.assertEqual(ask(uri='/edit_entry', path='/check-password')[0], 401)
        self.assertEqual(ask(method='GET')[0], 401)


class UploadLabelTest(unittest.TestCase):
    def description(self, **headers):
        overlay = load('overlay_up', 'overlay/sitecustomize.py')
        sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != 'PatchFinder']
        class Handler:
            request = types.SimpleNamespace(headers=headers)
            multipart_streamer = types.SimpleNamespace(get_values=lambda names: {'description': b'a flight'})
            def post(self): return self.multipart_streamer.get_values(['description'])['description']
        overlay.patch_upload(types.SimpleNamespace(UploadHandler=Handler))
        return Handler().post()

    def test_log_is_labelled_with_its_repo(self):
        self.assertEqual(self.description(**{'X-Upload-Repo': 'me/pipeline'}), b'[me/pipeline] a flight')

    def test_other_logs_are_not(self):
        for headers in ({}, {'X-Upload-Repo': ''}, {'X-Upload-Repo': '<b>/x y'}):
            self.assertEqual(self.description(**headers), b'a flight')


class DownloadTest(unittest.TestCase):
    def run_get(self, log_id, kind='0', size=600000):
        overlay = load('overlay_dl', 'overlay/sitecustomize.py')
        sys.meta_path[:] = [f for f in sys.meta_path if type(f).__name__ != 'PatchFinder']
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        path = pathlib.Path(folder, 'log')
        path.write_bytes(os.urandom(size))
        calls = []
        class Handler:
            pieces, waiting = [], 0
            def get(self): calls.append('original')
            def get_argument(self, name, default=None): return {'log': log_id, 'type': kind}[name]
            def set_header(self, *a): pass
            def write(self, data): self.pieces.append(data)
            async def flush(self): calls.append('flush')
        overlay.patch_download(types.SimpleNamespace(DownloadHandler=Handler, get_log_filename=lambda i: str(path)))
        handler = Handler()
        handler.pieces = []
        __import__('asyncio').run(handler.get())
        return calls, handler.pieces, path.read_bytes()

    def test_log_is_sent_in_small_pieces(self):
        calls, pieces, content = self.run_get(str(uuid.uuid4()))
        self.assertEqual(b''.join(pieces), content)
        self.assertEqual(calls, ['flush'] * 3)

    def test_everything_else_is_left_to_flight_review(self):
        self.assertEqual(self.run_get(str(uuid.uuid4()), kind='2')[0], ['original'])
        self.assertEqual(self.run_get('../../etc/passwd')[0], ['original'])


class UploadGateTest(UploadGateTestBase):
    def test_cookie_works_until_it_expires(self):
        cookie = 'a=b; upload_pass=' + self.gate.new_cookie(1000)
        self.assertTrue(self.gate.cookie_ok(cookie, 1001))
        self.assertFalse(self.gate.cookie_ok(cookie, 1000 + self.module.VALID_FOR))

    def test_forged_cookies_are_refused(self):
        expires, signature = self.gate.new_cookie(1000).split('.')
        for bad in (None, '', 'upload_pass=', 'upload_pass=%d.%s' % (int(expires) + 1, signature),
                    'upload_pass=%s.' % expires, 'upload_pass=%s.\u00e9' % expires,
                    'upload_pass=\u00b2.x', 'other=%s.%s' % (expires, signature)):
            self.assertFalse(self.gate.cookie_ok(bad, 1001), bad)

    def test_password(self):
        basic = lambda text: 'Basic ' + __import__('base64').b64encode(text.encode()).decode()
        self.assertTrue(self.gate.password_ok(basic('flight:pw')))
        for bad in (None, 'Basic', basic('flight:no'), basic('other:pw'), 'Bearer pw'):
            self.assertFalse(self.gate.password_ok(bad), bad)
        self.assertFalse(self.make('s', 's', password='').password_ok(basic('flight:')))

    def test_deleting_takes_the_password_not_just_the_bot_check(self):
        cookie = 'upload_pass=' + self.gate.new_cookie(__import__('time').time())
        basic = 'Basic ' + __import__('base64').b64encode(b'flight:pw').decode()
        self.assertEqual(self.ask(self.gate, path='/check', Cookie=cookie)[0], 200)
        self.assertEqual(self.ask(self.gate, path='/check-password', Cookie=cookie)[0], 401)
        self.assertEqual(self.ask(self.gate, path='/check-password')[0], 401)
        self.assertEqual(self.ask(self.gate, path='/check-password', Authorization=basic)[0], 200)

    def usage(self, limit, ids=(), files=(), moved=None):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.module.DATA = folder
        os.mkdir(folder + '/log_files')
        con = sqlite3.connect(folder + '/logs.sqlite')
        con.execute('create table Logs (Id text, Date timestamp)')
        con.executemany('insert into Logs values (?, ?)', ids)
        con.commit()
        con.close()
        for name, size in files:
            pathlib.Path(folder, 'log_files', name + '.ulg').write_bytes(b'x' * size)
        usage = self.module.Usage(limit, 1000, 'bucket')
        usage.moved_sizes = lambda: moved
        return usage

    def test_usage_counts_this_month_on_disk_and_in_s3(self):
        day = __import__('datetime').datetime(2026, 12, 23)
        usage = self.usage(1, [('a', '2026-12-01 00:00:01.5'), ('b', '2026-12-20 10:00:00'), ('c', '2026-11-30 23:59:59')],
                           [('a', 10), ('c', 500)], {'b.ulg': 7, 'c.ulg': 500})
        self.assertEqual(usage.measure(day), 17)

    def test_monthly_limit(self):
        today = time.strftime('%Y-%m-%d', time.gmtime())
        usage = self.usage(100, [('a', today)], [('a', 60)])
        self.assertTrue(usage.room_for(40))
        self.assertFalse(usage.room_for(41))

    def test_uploads_stop_if_usage_is_unknown(self):
        usage = self.usage(100, [('a', time.strftime('%Y-%m-%d', time.gmtime()))])
        def fail():
            raise OSError('no S3')
        usage.moved_sizes = fail
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(usage.room_for(0))

    def test_full_month_refuses_uploads_but_not_other_requests(self):
        basic = 'Basic ' + __import__('base64').b64encode(b'flight:pw').decode()
        full = types.SimpleNamespace(limit=40 * 10 ** 9, largest=1000, room_for=lambda size: size < 1000)
        def ask(uri, **headers):
            return self.ask(self.gate, usage=full, Authorization=basic, X_Forwarded_Uri=uri,
                            X_Forwarded_Method='POST', **headers)[0]
        self.assertEqual(ask('/upload', X_Upload_Size='999'), 200)
        self.assertEqual(ask('/upload', X_Upload_Size='1000'), 429)
        self.assertEqual(ask('/upload'), 429)  # size not given
        self.assertEqual(ask('/UPLOAD', X_Upload_Size='x'), 429)
        self.assertEqual(ask('/error_label'), 200)

    def test_browser_gets_the_bot_check(self):
        status, _, body = self.ask(self.gate)
        self.assertEqual(status, 403)
        self.assertIn('data-sitekey="site"', body)

    def test_without_keys_the_password_is_asked_for(self):
        for gate in (self.make('', ''), self.make('site', '')):
            status, head, _ = self.ask(gate)
            self.assertEqual(status, 401)
            self.assertIn('WWW-Authenticate', head)

    def test_passing_gives_a_cookie_that_lets_you_upload(self):
        self.gate.turnstile_ok = lambda token, address: (token, address) == ('good', '1.2.3.4')
        status, head, _ = self.ask(self.gate, 'POST', '/upload-check', 'cf-turnstile-response=good',
                                   X_Forwarded_For='1.2.3.4')
        self.assertEqual(status, 303)
        cookie = head.split('Set-Cookie: ')[1].split(';')[0]
        self.assertEqual(self.ask(self.gate, Cookie=cookie, X_Forwarded_Method='POST')[0], 200)

    def test_failing_gives_no_cookie(self):
        self.gate.turnstile_ok = lambda token, address: False
        status, head, _ = self.ask(self.gate, 'POST', '/upload-check', 'cf-turnstile-response=bad')
        self.assertEqual(status, 403)
        self.assertNotIn('Set-Cookie', head)

    def answer(self, **reply):
        """Pretend Cloudflare gave this answer."""
        text = io.BytesIO(__import__('json').dumps(reply).encode())
        self.module.urllib = types.SimpleNamespace(
            parse=self.module.urllib.parse,
            request=types.SimpleNamespace(urlopen=lambda *a, **k: contextlib.closing(text)))
        with contextlib.redirect_stdout(io.StringIO()):
            return self.gate.turnstile_ok('token', '')

    def test_only_a_pass_for_this_site_and_page_counts(self):
        good = {'success': True, 'hostname': 'logs.example', 'action': 'upload'}
        self.assertTrue(self.answer(**good))
        for change in ({'success': False}, {'success': 'true'}, {'hostname': 'evil.example'},
                       {'hostname': None}, {'action': 'login'}, {'action': None}):
            self.assertFalse(self.answer(**{**good, **change}), change)

    def test_oversized_or_empty_tokens_are_not_sent(self):
        self.module.urllib = None  # any request would crash
        for token in ('', 'x' * 2049):
            self.assertFalse(self.gate.turnstile_ok(token, ''))

    def test_cloudflare_being_down_does_not_let_anyone_in(self):
        self.module.VERIFY_URL = 'http://127.0.0.1:9/'
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertFalse(self.gate.turnstile_ok('token', ''))


class SiteStripTest(unittest.TestCase):
    PAGE = '<html>\n\t<head>\n\t</head>\n<body>\n\t<nav id="header" class="x">'

    def setUp(self):
        self.strip = load('strip', 'add-site-strip.py')

    def test_strip_goes_above_the_bar(self):
        page = self.strip.add_strip(self.PAGE)
        self.assertLess(page.index('id="site-strip" href='), page.index('<nav id="header" class="x">'))

    def test_changed_header_is_skipped(self):
        self.assertIsNone(self.strip.add_strip('<html><header></header></html>'))


if __name__ == '__main__':
    unittest.main()
