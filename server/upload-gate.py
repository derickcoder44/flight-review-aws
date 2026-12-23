#!/usr/bin/env python3
"""Decides who may use Flight Review's upload page.

Caddy asks /check before every request to /upload, and before any other request
that sends data. It is allowed with either
  - a cookie, given out after passing Cloudflare Turnstile ("I'm not a bot"), or
  - the upload password (HTTP basic auth), for scripts, or
  - for POST /upload only, the signed ID that GitHub gives a workflow run, if
    its repository is in UPLOAD_REPOS. The log is then labelled with the
    repository's name.
Browsers with neither see the Turnstile page. If no Turnstile keys are set,
they are asked for the password instead, so uploads are never simply open.
Deleting (/check-password) always takes the password.

All uploads together, by bot check or password, stop at MONTHLY_UPLOAD_GB per
calendar month (UTC).
"""
import base64
import datetime
import hashlib
import hmac
import html
import http.server
import json
import os
import secrets
import socketserver
import sqlite3
import subprocess
import threading
import time
import urllib.parse
import urllib.request

SOCKET = '/opt/flight_review/gate/gate.sock'
DATA = '/opt/flight_review_data'
KEY_FILE = '/opt/flight_review/gate-cookie.key'
GITHUB = 'https://token.actions.githubusercontent.com'
VERIFY_URL = 'https://challenges.cloudflare.com/turnstile/v0/siteverify'
COOKIE = 'upload_pass'
VALID_FOR = 12 * 3600
USER = 'flight'
ACTION = 'upload'

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Upload a log - Flight Review</title>
<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" async defer></script>
<style>
body { margin: 0; min-height: 100vh; display: grid; place-content: center; justify-items: center;
  gap: 20px; background: #f6f5f2; color: #2a2927; text-align: center;
  font: 17px/1.5 ui-sans-serif, system-ui, sans-serif; }
h1 { margin: 0; font-size: 24px; font-weight: 600; } p { margin: 0; } a { color: #a44ee0; }
form { min-height: 65px; }
</style></head><body>
<h1>Quick check before you upload</h1>
<p>%(message)s</p>
<form id="gate" method="post" action="/upload-check">
<div class="cf-turnstile" data-sitekey="%(site_key)s" data-action="%(action)s" data-theme="light" data-callback="passed"></div>
</form>
<p><a href="/browse">Back to Flight Review</a></p>
<script>function passed() { document.getElementById('gate').submit(); }</script>
<noscript><p>This check needs JavaScript.</p></noscript>
</body></html>"""


def unbase64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class GitHubIds:
    """Checks the signed ID (an OIDC token) of a GitHub Actions run."""

    def __init__(self, audience, repos):
        self.audience = audience
        # "owner/name=id,...": the id too, so a deleted and re-created name doesn't count
        self.repos = dict(item.rsplit('=', 1) for item in repos.split(',') if item)
        self.lock, self.keys, self.fetched = threading.Lock(), {}, 0

    def fetch_keys(self):
        with urllib.request.urlopen(GITHUB + '/.well-known/jwks', timeout=10) as reply:
            return {key['kid']: (int.from_bytes(unbase64(key['n']), 'big'), int.from_bytes(unbase64(key['e']), 'big'))
                    for key in json.load(reply)['keys'] if key.get('kty') == 'RSA'}

    def key(self, kid):
        with self.lock:
            age = time.time() - self.fetched
            if age > 3600 or (kid not in self.keys and age > 60):
                self.fetched = time.time()
                self.keys = self.fetch_keys()
            return self.keys.get(kid)

    def signed_by_github(self, header, signed, signature):
        """RSASSA-PKCS1-v1_5 with SHA-256, compared against the whole expected block."""
        key = self.key(header.get('kid')) if header.get('alg') == 'RS256' else None
        if not key or key[0].bit_length() < 2048:
            return False
        size = (key[0].bit_length() + 7) // 8
        if len(signature) != size:
            return False
        digest = bytes.fromhex('3031300d060960864801650304020105000420') + hashlib.sha256(signed).digest()
        expected = b'\x00\x01' + b'\xff' * (size - len(digest) - 3) + b'\x00' + digest
        return hmac.compare_digest(pow(int.from_bytes(signature, 'big'), key[1], key[0]).to_bytes(size, 'big'), expected)

    def repo(self, authorization):
        """The name of the allowed repository this ID belongs to, or None."""
        scheme, _, token = (authorization or '').partition(' ')
        if scheme.lower() != 'bearer' or not self.repos or len(token) > 8192:
            return None
        try:
            head, body, signature = token.strip().split('.')
            claims, now = json.loads(unbase64(body)), time.time()
            name = claims['repository']
            if (claims['iss'] != GITHUB or claims['aud'] != self.audience or name not in self.repos
                    or str(claims['repository_id']) != self.repos[name]
                    or not claims['nbf'] - 60 <= now < claims['exp']):
                return None
            if self.signed_by_github(json.loads(unbase64(head)), (head + '.' + body).encode(), unbase64(signature)):
                return name
        except (KeyError, TypeError, ValueError, AttributeError, OSError) as error:
            print('GitHub ID not accepted:', repr(error)[:200], flush=True)
        return None


class Usage:
    """How many bytes of logs were uploaded this month."""

    def __init__(self, limit, largest, bucket):
        self.limit, self.largest, self.bucket = limit, largest, bucket
        self.lock, self.cached = threading.Lock(), None

    def moved_sizes(self):
        """Sizes of the logs in S3, by file name."""
        result = subprocess.run(['aws', 's3api', 'list-objects-v2', '--bucket', self.bucket, '--prefix',
                                 'data/log_files/', '--output', 'json'], capture_output=True, text=True, check=True)
        return {item['Key'].rsplit('/', 1)[1]: item['Size']
                for item in json.loads(result.stdout or '{}').get('Contents') or []}

    def measure(self, today):
        if not os.path.exists(DATA + '/logs.sqlite'):
            return 0
        con = sqlite3.connect('file:%s/logs.sqlite?mode=ro' % DATA, uri=True, timeout=10)
        try:
            names = [row[0] + '.ulg' for row in con.execute(
                'select Id from Logs where Date >= ?', (today.strftime('%Y-%m-01'),))]
        finally:
            con.close()
        total, moved = 0, None
        for name in names:
            try:
                total += os.lstat('%s/log_files/%s' % (DATA, name)).st_size
            except FileNotFoundError:
                if moved is None:
                    moved = self.moved_sizes()
                total += moved.get(name, 0)
        return total

    def room_for(self, size):
        """If usage can't be worked out, there is no room."""
        with self.lock:
            now = time.time()
            if not self.cached or now - self.cached[0] > 20:
                try:
                    self.cached = now, self.measure(datetime.datetime.now(datetime.timezone.utc))
                except (OSError, sqlite3.Error, subprocess.SubprocessError, ValueError) as error:
                    print('could not measure uploads:', repr(error), flush=True)
                    return False
            return self.cached[1] + size <= self.limit


class Gate:
    def __init__(self, password, site_key, secret, cookie_key, hostname, action=ACTION):
        self.password, self.site_key, self.secret = password, site_key, secret
        self.cookie_key, self.hostname, self.action = cookie_key, hostname, action

    def sign(self, expires):
        return hmac.new(self.cookie_key, str(expires).encode(), hashlib.sha256).hexdigest()

    def new_cookie(self, now):
        expires = int(now) + VALID_FOR
        return '%d.%s' % (expires, self.sign(expires))

    def cookie_ok(self, header, now):
        for part in (header or '').split(';'):
            name, _, value = part.strip().partition('=')
            expires, _, signature = value.partition('.')
            if name == COOKIE and expires.isascii() and expires.isdigit() and len(expires) < 12:
                if hmac.compare_digest(signature.encode(), self.sign(int(expires)).encode()):
                    return int(expires) > now
        return False

    def password_ok(self, header):
        scheme, _, value = (header or '').partition(' ')
        if scheme.lower() != 'basic' or not self.password:
            return False
        expected = base64.b64encode(('%s:%s' % (USER, self.password)).encode())
        return hmac.compare_digest(value.strip().encode(), expected)

    def turnstile_ok(self, token, address):
        """Ask Cloudflare about a token. It must be from this site and this check."""
        if not (self.secret and self.hostname and token) or len(token) > 2048:
            return False
        body = urllib.parse.urlencode({'secret': self.secret, 'response': token, 'remoteip': address})
        try:
            with urllib.request.urlopen(VERIFY_URL, body.encode(), timeout=10) as reply:
                result = json.load(reply)
        except (OSError, ValueError) as error:
            print('turnstile check failed:', error, flush=True)
            return False
        if result.get('success') is not True:
            print('turnstile said no:', result.get('error-codes'), flush=True)
            return False
        if result.get('hostname') != self.hostname or (result.get('action') or '') != self.action:
            print('turnstile token is for something else:', result.get('hostname'), result.get('action'), flush=True)
            return False
        return True

    def page(self, message='This keeps bots from filling up the server.'):
        return PAGE % {'message': html.escape(message), 'site_key': html.escape(self.site_key),
                       'action': self.action}


def handler(gate, usage=None, github=None):
    class Handler(http.server.BaseHTTPRequestHandler):
        def reply(self, status, body='', **headers):
            data = body.encode()
            self.send_response(status)
            for name, value in {'Content-Type': 'text/html; charset=utf-8',
                                'Cache-Control': 'no-store', **headers}.items():
                self.send_header(name.replace('_', '-'), value)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):  # /check or /check-password, from Caddy
            repo = None
            if self.path.startswith('/check-password'):
                if gate.password_ok(self.headers.get('Authorization')):
                    self.reply(200)
                else:
                    self.reply(401, 'Login needed.', WWW_Authenticate='Basic realm="Flight Review admin"')
            elif gate.cookie_ok(self.headers.get('Cookie'), time.time()) or \
                    gate.password_ok(self.headers.get('Authorization')) or \
                    (repo := self.from_github()):
                size = self.headers.get('X-Upload-Size', '')
                if self.headers.get('X-Forwarded-Method', 'GET') == 'GET':
                    size = 0
                else:  # an upload that doesn't say how big it is counts as the largest
                    size = int(size) if size.isascii() and size.isdigit() else usage.largest if usage else 0
                if usage and self.headers.get('X-Forwarded-Uri', '').lower().startswith('/upload') \
                        and not usage.room_for(size):
                    self.reply(429, 'This month\'s upload limit (%d GB) is used up. It resets on the 1st.'
                               % (usage.limit // 10 ** 9))
                elif repo:
                    self.reply(200, X_Upload_Repo=repo)
                else:
                    self.reply(200)
            elif not (gate.site_key and gate.secret) or self.headers.get('Authorization'):
                self.reply(401, 'Login needed.', WWW_Authenticate='Basic realm="Flight Review upload"')
            elif self.headers.get('X-Forwarded-Method', 'GET') == 'GET':
                self.reply(403, gate.page())
            else:
                self.reply(403, gate.page('That check ran out. Do it again, then upload your log once more.'))

        def from_github(self):
            if github and self.headers.get('X-Forwarded-Method') == 'POST' and \
                    self.headers.get('X-Forwarded-Uri', '').partition('?')[0] == '/upload':
                return github.repo(self.headers.get('Authorization'))
            return None

        def do_POST(self):  # /upload-check, from the page above
            length = min(int(self.headers.get('Content-Length') or 0), 10000)
            form = urllib.parse.parse_qs(self.rfile.read(length).decode('utf-8', 'replace'))
            token = form.get('cf-turnstile-response', [''])[0]
            address = self.headers.get('X-Forwarded-For', '').split(',')[0].strip()
            if gate.turnstile_ok(token, address):
                self.reply(303, Location='/upload', Set_Cookie='%s=%s; Max-Age=%d; Path=/; '
                           'Secure; HttpOnly; SameSite=Lax' % (COOKIE, gate.new_cookie(time.time()), VALID_FOR))
            else:
                self.reply(403, gate.page("That didn't go through. Please try again."))

        def address_string(self):
            return 'caddy'

        def log_message(self, *args):
            pass

    return Handler


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def parameter(name):
    result = subprocess.run(['aws', 'ssm', 'get-parameter', '--name', '/flight-review/' + name,
                             '--with-decryption', '--query', 'Parameter.Value', '--output', 'text'],
                            capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ''


def main():
    if not os.path.exists(KEY_FILE):
        with open(os.open(KEY_FILE, os.O_CREAT | os.O_WRONLY, 0o600), 'wb') as file:
            file.write(secrets.token_bytes(32))
    gate = Gate(parameter('upload-password'),
                os.environ.get('TURNSTILE_SITE_KEY') or parameter('turnstile-site-key'),
                os.environ.get('TURNSTILE_SECRET') or parameter('turnstile-secret'),
                open(KEY_FILE, 'rb').read(),
                os.environ.get('SITE_HOST', ''), os.environ.get('TURNSTILE_ACTION', ACTION))
    os.makedirs(os.path.dirname(SOCKET), exist_ok=True)
    if os.path.exists(SOCKET):
        os.unlink(SOCKET)
    print('upload gate ready:', 'Turnstile' if gate.site_key and gate.secret else 'password only', flush=True)
    usage = Usage(int(os.environ['MONTHLY_UPLOAD_GB']) * 10 ** 9,
                  int(os.environ['MAX_UPLOAD_MB']) * 1024 ** 2, os.environ['BACKUP_BUCKET'])
    github = GitHubIds('https://' + os.environ['SITE_HOST'], os.environ.get('UPLOAD_REPOS', ''))
    Server(SOCKET, handler(gate, usage, github)).serve_forever()


if __name__ == '__main__':
    main()
