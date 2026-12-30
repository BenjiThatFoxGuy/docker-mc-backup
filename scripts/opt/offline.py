"""Offline backup controller. Only a verified clean stop grants one start."""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from zoneinfo import ZoneInfo

from croniter import croniter

ENV = os.environ
WORKER = Path(__file__).with_name('backup-loop.sh')
ERRORS = (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError)


def docker(*args, timeout=30, stderr=None):
    return subprocess.check_output(
        ['docker', '--host', 'unix:///var/run/docker.sock', 'container', *args],
        timeout=timeout, text=True, stderr=stderr)


def lookup(name):
    """Accept the service name from the compose file, or a container_name."""
    try:
        # Fails under host networking, which is fine, so keep Docker quiet about it.
        own, = json.loads(docker('inspect', socket.gethostname(), stderr=subprocess.DEVNULL))
        project = own['Config']['Labels']['com.docker.compose.project']
    except (subprocess.CalledProcessError, KeyError, TypeError):
        return name  # this sidecar was not started by compose
    found = docker('ls', '--all', '--format', '{{.Names}}',
                   '--filter', f'label=com.docker.compose.project={project}',
                   '--filter', f'label=com.docker.compose.service={name}',
                   '--filter', 'label=com.docker.compose.oneoff=False').split()
    if len(found) > 1:
        raise RuntimeError(f'Service {name} has several containers; use a container_name')
    return found[0] if found else name


def inspect():
    """Look the server up by its configured name every time."""
    name = lookup(ENV['MC_CONTAINER'])
    item, = json.loads(docker('inspect', name))
    if item['Name'].lstrip('/') != name:
        raise RuntimeError(f'No compose service or container is called {name}')
    if item['HostConfig']['AutoRemove']:
        raise RuntimeError('Cannot restart a container with automatic removal enabled')
    if not item['State']['StartedAt']:
        raise RuntimeError('Docker did not report when the server started')
    return name, item['State']


def healthy(state):
    return (state['Status'] == 'running' and state['Running'] is True
            and not (state['Restarting'] or state['Paused'] or state['Dead'] or state['Error'])
            and (state.get('Health') or {}).get('Status') == 'healthy')


def verify_exit(boot):
    _, state = inspect()
    if not (state['StartedAt'] == boot and state['Status'] == 'exited' and state['Running'] is False
            and state['ExitCode'] == 0 and state['OOMKilled'] is False
            and state['Error'] == '' and state['Restarting'] is False
            and state['Dead'] is False and state['Paused'] is False
            and state['FinishedAt'] and not state['FinishedAt'].startswith('0001-')):
        raise RuntimeError(f"Unverified shutdown (exit={state.get('ExitCode')}, "
                           f"OOM={state.get('OOMKilled')}); no backup or automatic start")
    return state['FinishedAt']


def save_state(work, state):
    # A crash during stop must never look like permission to start or archive.
    pending = work / 'state.new'
    with pending.open('w') as out:
        json.dump(state, out)
        out.flush()
        os.fsync(out.fileno())
    pending.replace(work / 'state.json')
    fd = os.open(work, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_all(src):
    env = ENV.copy()
    generated = src / '.rcon-cli.env'  # written by itzg/minecraft-server
    if not (env.get('RCON_PASSWORD') or env.get('RCON_PASSWORD_FILE')) and generated.exists():
        for line in generated.read_text().splitlines():
            key, _, value = line.partition('=')
            if key.strip() == 'password':
                env['RCON_PASSWORD'] = value.strip().strip('"\'')
    if env.get('RCON_PASSWORD_FILE'):
        env['RCON_PASSWORD'] = Path(env['RCON_PASSWORD_FILE']).read_text().rstrip('\n')
    env.setdefault('RCON_HOST', ENV['MC_CONTAINER'])
    env.setdefault('RCON_PORT', '25575')
    env.setdefault('RCON_PASSWORD', 'minecraft')
    subprocess.run(['rcon-cli', 'save-all'], env=env, check=True, timeout=300)


def paths():
    src = Path(ENV.get('SRC_DIR', '/data')).resolve(strict=True)
    dest = Path(ENV.get('DEST_DIR', '/backups')).resolve()
    work = Path(ENV['OFFLINE_WORK_DIR']).resolve(strict=True)
    if not src.is_dir() or not any(src.iterdir()) or not work.is_dir():
        raise ValueError('Expected a populated source and a writable work directory')
    for a, b in ((src, work), (src, dest), (work, dest)):
        if a.is_relative_to(b) or b.is_relative_to(a):
            raise ValueError('Keep SRC_DIR, DEST_DIR and OFFLINE_WORK_DIR separate')
    for pattern in ENV.get('INCLUDES', '.').split(','):
        if Path(pattern).is_absolute() or '..' in Path(pattern).parts or pattern.startswith('-'):
            raise ValueError('Offline includes must be relative to the snapshot')
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', ENV['MC_CONTAINER']):
        raise ValueError('Invalid MC_CONTAINER')
    return src, work


def worker(action, src, stamp):
    env = dict(ENV, SRC_DIR=str(src), OFFLINE_SNAPSHOT_TS=str(stamp), ONE_SHOT='true')
    command = ['bash', WORKER, action]
    if shutil.which('entrypoint-demoter'):  # archives get the same owner as live backups
        command = ['entrypoint-demoter', '--match', '/backups', *command]
    subprocess.run(command, env=env, check=True)


@contextmanager
def locked(path):
    """Yield False when someone else holds the lock."""
    with path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def start(work, state):
    name, _ = inspect()
    try:
        docker('start', name, timeout=120)
    finally:
        # One stop, one start attempt. A killed sidecar skips this and retries.
        del state['stopping']
        save_state(work, state)


def recover(work, state):
    """Finish a clean stop left behind by a sidecar that died before the start."""
    try:
        verify_exit(state['stopping'])
    except ERRORS:
        return False  # still stopping, or not a clean exit
    print('Starting the server this sidecar stopped before it was interrupted')
    start(work, state)
    return True


def snapshot(src, work, boot, state, eligible):
    if len(list(work.glob('ready-*'))) >= 2:
        print('Two snapshots are still waiting to upload; skipping')
        return
    with locked(work / 'upload.lock') as idle:
        if idle:  # a running upload has already passed these checks
            worker('preflight', src, 0)
    holder = Path(tempfile.mkdtemp(prefix='copy-', dir=work))
    holder.chmod(0o755)  # the demoted archiver has to get in
    try:
        save_all(src)
        name, current = inspect()
        if current['StartedAt'] != boot or not healthy(current) or not eligible():
            print('Shutdown no longer eligible; skipping')
            return
        stamp = int(time.time())
        state['hold'] = state['stopping'] = boot
        state.pop('idle', None)
        save_state(work, state)
        print('Stopping', name)
        # Never accept Docker's default short timeout and forced SIGKILL.
        docker('stop', '--timeout', '-1', name, timeout=None)
        finished = verify_exit(boot)
        try:
            subprocess.run(['cp', '-a', '--reflink=auto', '--', src, holder / 'data'], check=True)
            holder.rename(work / f'ready-{stamp}')
            state['last'] = stamp
            save_state(work, state)
        finally:
            # A copy failure is recoverable. An uncertain exit is not.
            if verify_exit(boot) != finished:
                raise RuntimeError('Container changed while copying; leaving it alone')
            start(work, state)
            _, current = inspect()
            if current['StartedAt'] == boot or not current['Running'] or current['Restarting']:
                raise RuntimeError('Docker did not confirm a new running server')
        print('Server restarted; snapshot', stamp, 'is waiting to be archived')
    finally:
        shutil.rmtree(holder, ignore_errors=True)  # already renamed on success


def upload(work):
    """Archive waiting snapshots one at a time, without holding up the next stop."""
    with locked(work / 'upload.lock') as idle:
        if not idle:
            return
        failed = 0
        for ready in sorted(work.glob('ready-*')):
            try:
                worker('snapshot', ready / 'data', ready.name.removeprefix('ready-'))
            except ERRORS:
                retained = work / ready.name.replace('ready-', 'failed-')
                ready.rename(retained)
                print('Backup failed; retained snapshot at', retained, file=sys.stderr)
                failed += 1
            else:
                shutil.rmtree(ready)
        if failed:
            raise RuntimeError(f'{failed} snapshot(s) could not be archived')


def players():
    host = ENV.get('SERVER_HOST') or ENV.get('RCON_HOST') or ENV['MC_CONTAINER']
    output = subprocess.check_output(['mc-monitor', 'status', '--host', host, '--port',
                                      ENV.get('SERVER_PORT', '25565'), '--show-player-count'],
                                     text=True, timeout=10).strip()
    if not output.isdecimal():
        raise ValueError('Unknown player count')
    return int(output)


def seconds(value):
    total = 0
    for part in value.split():
        match = re.fullmatch(r'(\d+(?:\.\d+)?)([smhd]?)', part)
        if not match:
            raise ValueError(f'Invalid duration: {value}')
        total += float(match[1]) * dict(s=1, m=60, h=3600, d=86400)[match[2] or 's']
    return total


class Schedule:
    def __init__(self):
        self.zone = ZoneInfo(ENV.get('TZ') or 'UTC')
        self.cron = ENV.get('CRON_SCHEDULE')
        if self.cron and not croniter.is_valid(self.cron):
            raise ValueError('Invalid CRON_SCHEDULE')
        self.interval = seconds(ENV.get('BACKUP_INTERVAL', '24h'))
        if not self.cron and self.interval <= 0:
            raise ValueError('Offline loop needs CRON_SCHEDULE or a positive BACKUP_INTERVAL')
        self.idle = seconds(ENV.get('OFFLINE_IDLE_TIME', '15m'))
        self.gap = seconds(ENV.get('MIN_BACKUP_SEPARATION', '0'))
        window = [ENV.get('KICK_WINDOW_START'), ENV.get('KICK_WINDOW_END')]
        if any(window) and not all(window):
            raise ValueError('Set both KICK_WINDOW_START and KICK_WINDOW_END')
        self.window = [datetime.strptime(x, '%H:%M').time() for x in window] if all(window) else None

    def after(self, now):
        if not self.cron:
            return now + self.interval
        start = datetime.fromtimestamp(now, self.zone)
        return croniter(self.cron, start).get_next(datetime).timestamp()

    def can_kick(self, now):
        if not self.window:
            return False
        start, end = self.window
        clock = datetime.fromtimestamp(now, self.zone).time()
        return start <= clock < end if start < end else clock >= start or clock < end

    def allowed(self, now, last, upcoming, idle):
        if last is not None and now - last < self.gap:
            return False
        if self.can_kick(now):
            return True
        # Leave room for the next run that is allowed to disconnect players.
        while upcoming - now < self.gap:
            if self.can_kick(upcoming):
                return False
            upcoming = self.after(upcoming)
        return idle


def tick(src, work, plan, due):
    with locked(work / 'offline.lock') as free:
        if not free:
            if due:
                print('Offline controller is busy; skipping')
            return
        path = work / 'state.json'
        state = json.loads(path.read_text()) if path.exists() else {}
        for stale in work.glob('copy-*'):  # half copies from a killed sidecar
            shutil.rmtree(stale)
        if 'stopping' in state and recover(work, state):
            return
        before = dict(state)
        _, current = inspect()
        boot = current['StartedAt']
        now = time.time()
        if not healthy(current) or boot == state.get('hold'):
            state.pop('idle', None)
            if state != before:
                save_state(work, state)
            if due:
                print('Waiting for a healthy Minecraft boot; skipping')
            return
        state.pop('stopping', None)  # whatever we stopped has been booted again
        if state.pop('hold', None):
            print('New healthy Minecraft boot; resuming backups')
        try:
            online = players()
        except ERRORS as exc:
            print('Player count unknown:', exc, file=sys.stderr)
            online = None
        if online == 0:
            state.setdefault('idle', now)
        else:
            state.pop('idle', None)
        idle = online == 0 and now - state['idle'] >= plan.idle
        if state != before:
            save_state(work, state)
        if not due:
            return
        if not plan.allowed(now, state.get('last'), plan.after(now), idle):
            print('Backup not eligible (players, idle time or separation); skipping')
            return
        snapshot(src, work, boot, state,
                 lambda: plan.can_kick(time.time()) or players() == 0)


def forget_idle(work):
    # Nobody was watching while the sidecar was down.
    with (work / 'offline.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        path = work / 'state.json'
        state = json.loads(path.read_text()) if path.exists() else {}
        if state.pop('idle', None) is not None:
            save_state(work, state)


def uploader(work, poll):
    while True:
        try:
            upload(work)
        except ERRORS as exc:
            print('Offline backup failed:', exc, file=sys.stderr)
        time.sleep(poll)


def loop(src, work, plan):
    forget_idle(work)
    poll = seconds(ENV.get('OFFLINE_POLL_INTERVAL', '15s'))
    if poll <= 0:
        raise ValueError('OFFLINE_POLL_INTERVAL must be positive')
    threading.Thread(target=uploader, args=(work, poll), daemon=True).start()
    upcoming = plan.after(time.time())
    while True:
        now = time.time()
        due = now >= upcoming
        if due:
            upcoming = plan.after(now)
        try:
            tick(src, work, plan, due)
        except ERRORS as exc:
            print('Offline backup failed:', exc, file=sys.stderr)
        time.sleep(max(0, min(poll, upcoming - time.time())))


if __name__ == '__main__':
    if sys.argv[1:] == ['--check']:
        sys.exit(0)
    try:
        if sys.argv[1:] not in (['now'], ['loop']):
            raise ValueError('Expected backup now or backup loop')
        plan = Schedule()
        if sys.argv[1] == 'now':
            src, work = paths()
            tick(src, work, plan, True)
            upload(work)
        else:
            loop(*paths(), plan)
    except ERRORS as exc:
        print('Offline backup failed:', exc, file=sys.stderr)
        sys.exit(1)