"""The /restart-and-backup command: a tiny API, and the script that calls it."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import offline

APP = 'restart-and-backup'
TEMPLATE = Path(__file__).with_name(APP + '.sc')


def install(src, port):
    """Put the script into the running server and load it. Returns the server's answer."""
    name, _ = offline.inspect()
    properties = src / 'server.properties'
    lines = properties.read_text(errors='replace').splitlines() if properties.exists() else []
    level = dict(x.split('=', 1) for x in lines if '=' in x).get('level-name') or 'world'
    owner = (src / level).stat()
    url = offline.ENV.get('API_URL') or f'http://127.0.0.1:{port}'
    folder = f"{offline.ENV.get('MC_DATA_DIR', '/data')}/{level}/scripts"
    # Written through Docker, so the sidecar's own view of the data can stay read-only.
    subprocess.run(
        ['docker', '--host', 'unix:///var/run/docker.sock', 'container', 'exec', '-i',
         '-u', f'{owner.st_uid}:{owner.st_gid}', name,
         'sh', '-c', 'mkdir -p "$1" && cat > "$1/$2"', 'sh', folder, APP + '.sc'],
        input=TEMPLATE.read_text().replace('__API_URL__', url.rstrip('/') + '/backup'),
        text=True, check=True, timeout=30)
    return offline.rcon(src, 'script', 'load', APP)


def keep_installed(src, port, poll):
    """Install after every boot, which also covers a new sidecar image."""
    done = seen = failure = None
    while True:
        try:
            _, state = offline.inspect()
            boot = state['StartedAt'] if offline.healthy(state) else None
            # A boot has to stay healthy for one whole check before it is touched.
            settled, seen = boot == seen, boot
            if boot and settled and boot != done:
                answer = install(src, port)
                if f'loaded with /{APP} command' not in answer:
                    raise RuntimeError(f'the server did not load it: {answer}')
                offline.log('In-game command:', answer)
                done, failure = boot, None
        except offline.ERRORS as exc:
            if str(exc) != failure:  # say it once, not on every retry
                failure = str(exc)
                offline.log('In-game command not installed yet, retrying:', exc, error=True)
        time.sleep(poll)


class Backups:
    """At most one requested backup at a time."""

    def __init__(self, src, work):
        self.src, self.work = src, work
        self.child = None
        self.guard = threading.Lock()

    def last(self):
        path = self.work / 'state.json'
        return json.loads(path.read_text()).get('last') if path.exists() else None

    def kick(self):
        """Tell players why they are leaving. The stop disconnects them if this fails."""
        try:
            offline.rcon(self.src, 'kick', '@a', 'Server restarting for a backup')
        except offline.ERRORS as exc:
            offline.log('Could not kick the players:', exc, error=True)

    def start(self):
        with self.guard:
            if self.child and self.child.poll() is None and self.last() == self.before:
                return False  # asked for, but no snapshot yet
            with offline.locked(self.work / 'offline.lock', wait=2) as free:
                if not free:
                    return False
            self.before = self.last()
            offline.log('Backup requested from the game')
            self.kick()
            self.child = subprocess.Popen(
                [sys.executable, '-u', offline.__file__, 'now'])
            threading.Thread(target=self.report, args=(self.child, self.before),
                             daemon=True).start()
            return True

    def report(self, child, before):
        """Players were told a restart is coming, so say when it is not."""
        child.wait()
        if self.last() == before:
            try:
                offline.rcon(self.src, 'say', 'The backup did not run, see the mc-backup logs')
            except offline.ERRORS as exc:
                offline.log('Could not tell the server:', exc, error=True)


def start(src, work, poll):
    port = int(offline.ENV.get('API_PORT') or 8931)
    backups = Backups(src, work)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != '/backup':
                self.send_error(404)
                return
            self.send_response(202 if backups.start() else 409)
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass

    # No authentication: only bind where everyone who can connect is trusted.
    bind = offline.ENV.get('API_BIND') or '127.0.0.1'
    server = ThreadingHTTPServer((bind, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=keep_installed, args=(src, port, poll), daemon=True).start()
    offline.log(f'In-game command enabled, listening on {bind}:{port}')
