"""Hooks into an unmodified Flight Review at Python start-up (via PYTHONPATH).

1. helper.get_log_filename(): if a log was moved to S3, ask the log keeper on
   the host to bring it back before Flight Review opens it.
2. bokeh Server: raise the upload size limit to MAX_UPLOAD_MB.
3. DownloadHandler: send logs in small pieces. Flight Review reads the whole
   file into memory first, so a few big downloads could take the site down.
4. UploadHandler: start the description of a log that a GitHub workflow
   uploaded with the repository's name, which server/upload-gate.py checked.

Nothing in the Flight Review source tree is changed, so updating it only means
building a newer commit. If one of these names ever disappears upstream, the
smoke test (scripts/smoke-test.sh) fails.
"""
import importlib.abc
import importlib.util
import os
import re
import socket
import sys

SOCKET = '/run/log-keeper/keeper.sock'
LOG_ID = re.compile(r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')


def fetch(log_id):
    """Ask the host to restore a log; errors just leave the file missing."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(300)
            sock.connect(SOCKET)
            sock.sendall(log_id.encode() + b'\n')
            reply = sock.makefile().readline().strip()
        if reply != 'missing':
            print('log keeper:', log_id, reply)
    except OSError as error:
        print('log keeper unavailable:', error)


def patch_helper(module):
    original = module.get_log_filename

    def get_log_filename(log_id):
        path = original(log_id)
        if not os.path.exists(path) and LOG_ID.match(str(log_id)):
            fetch(log_id)
        return path

    module.get_log_filename = get_log_filename


def patch_server(module):
    original = module.Server.__init__

    def init(self, *args, **kwargs):
        http = dict(kwargs.get('http_server_kwargs') or {})
        http['max_body_size'] = int(os.environ.get('MAX_UPLOAD_MB', '1024')) * 1024 * 1024
        kwargs['http_server_kwargs'] = http
        original(self, *args, **kwargs)

    module.Server.__init__ = init


def patch_download(module):
    original = module.DownloadHandler.get

    async def get(self, *args, **kwargs):
        log_id = self.get_argument('log', '')
        if self.get_argument('type', '0') not in ('1', '2', '3') and LOG_ID.match(log_id):
            path = module.get_log_filename(log_id)
            if os.path.exists(path):
                with open(path, 'rb') as log:
                    self.set_header('Content-Type', 'application/octet-stream')
                    self.set_header('Content-Disposition', 'attachment; filename=%s.ulg' % log_id)
                    self.set_header('Content-Length', str(os.fstat(log.fileno()).st_size))
                    self.set_header('X-Sent-In-Pieces', '1')
                    while True:
                        piece = log.read(262144)
                        if not piece:
                            return
                        self.write(piece)
                        await self.flush()  # wait until the visitor has taken it
        original(self, *args, **kwargs)

    module.DownloadHandler.get = get


def patch_upload(module):
    original = module.UploadHandler.post

    def post(self, *args, **kwargs):
        repo = self.request.headers.get('X-Upload-Repo', '')
        if re.match(r'^[\w.-]+/[\w.-]+$', repo) and self.multipart_streamer:
            get_values = self.multipart_streamer.get_values

            def labelled(*args, **kwargs):
                values = get_values(*args, **kwargs)
                values['description'] = ('[%s] ' % repo).encode() + values.get('description', b'')
                return values

            self.multipart_streamer.get_values = labelled
        return original(self, *args, **kwargs)

    module.UploadHandler.post = post


PATCHES = {'helper': patch_helper, 'plot_app.helper': patch_helper,
           'bokeh.server.server': patch_server, 'tornado_handlers.download': patch_download,
           'tornado_handlers.upload': patch_upload}


class PatchFinder(importlib.abc.MetaPathFinder):
    """Runs a patch right after the module it belongs to is imported."""

    def find_spec(self, name, path, target=None):
        if name not in PATCHES:
            return None
        sys.meta_path.remove(self)
        try:
            spec = importlib.util.find_spec(name)
        finally:
            sys.meta_path.insert(0, self)
        if spec is None or spec.loader is None:
            return None
        run = spec.loader.exec_module

        def exec_module(module):
            run(module)
            PATCHES[name](module)

        spec.loader.exec_module = exec_module
        return spec


sys.meta_path.insert(0, PatchFinder())
