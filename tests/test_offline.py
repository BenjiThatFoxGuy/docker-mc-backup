"""Exercise the offline entrypoint without contacting Docker or Minecraft."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]


KICK = 'kick @a Server restarting for '


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / 'data'
        self.dest = self.root / 'backups'
        self.work = self.root / 'work'
        for path in (self.src, self.dest, self.work):
            path.mkdir()
        (self.src / 'world').mkdir()
        (self.src / 'world/level.dat').write_text('before')
        self.events = self.root / 'events'
        self.events.touch()
        self.env = dict(PATH=f'{self.root}:/usr/bin:/bin', BACKUP_MODE='offline',
                        EVENTS=str(self.events), SRC_DIR=str(self.src), DEST_DIR=str(self.dest),
                        OFFLINE_WORK_DIR=str(self.work), MC_CONTAINER='test-mc', RCON_HOST='test-mc',
                        OFFLINE_IDLE_TIME='0', INITIAL_DELAY='0', PRUNE_BACKUPS_DAYS='0', TZ='UTC',
                        PYTHONPATH=os.getenv('PYTHONPATH', ''), PYTHONDONTWRITEBYTECODE='1')
        self.tool('mc-monitor', 'echo "${PLAYERS:-0}"')
        self.tool('rcon-cli', 'echo "$*" >> "$EVENTS"; echo "Saved the game"')
        if not shutil.which('bc') and shutil.which('busybox'):
            (self.root / 'bc').symlink_to(shutil.which('busybox'))
        self.tool('docker', '''
case " $* " in
 *' exec '*) echo "$*" > "$OFFLINE_WORK_DIR/exec"; cat > "$OFFLINE_WORK_DIR/installed" ;;
 *' inspect '*) cat "$OFFLINE_WORK_DIR/engine" ;;
 *' ls '*) [ ! -e "$OFFLINE_WORK_DIR/service" ] || cat "$OFFLINE_WORK_DIR/service" ;;
 *' stop '*) echo stop >> "$EVENTS"; /bin/cp "$OFFLINE_WORK_DIR/exit" "$OFFLINE_WORK_DIR/engine" ;;
 *' start '*) echo start >> "$EVENTS"; /bin/cp "$OFFLINE_WORK_DIR/reboot" "$OFFLINE_WORK_DIR/engine"
             echo after > "$SRC_DIR/world/level.dat" ;;
 *) exit 2 ;;
esac''')
        self.state()
        self.state('exit', status='exited')
        self.state('reboot', started='boot2', health='starting')

    def tool(self, name, body):
        path = self.root / name
        path.write_text('#!/bin/sh\nset -eu\n' + body + '\n')
        path.chmod(0o755)

    def state(self, file='engine', status='running', started='boot1', health='healthy',
              **fields):
        state = dict(Status=status, StartedAt=started, Running=status == 'running',
                     Restarting=False, Paused=False, Dead=False, ExitCode=0, OOMKilled=False,
                     Error='', FinishedAt='end' if status == 'exited' else '', Health={'Status': health})
        state.update(fields)
        (self.work / file).write_text(json.dumps([dict(Name='/test-mc', State=state,
                                                      Config={'Labels': {'com.docker.compose.project': 'p'}},
                                                      HostConfig={'AutoRemove': False})]))

    def boot(self, n):
        """The server is healthy on boot n; its next start is boot n + 1."""
        self.state(started=f'boot{n}')
        self.state('exit', status='exited', started=f'boot{n}')
        self.state('reboot', started=f'boot{n + 1}', health='starting')

    def trigger(self, ok=True):
        result = subprocess.run(['bash', ROOT / 'scripts/bin/backup', 'now'], env=self.env,
                                capture_output=True, text=True, timeout=10)
        self.output = result.stdout + result.stderr
        self.assertEqual(result.returncode == 0, ok, self.output)
        return [x for x in self.events.read_text().splitlines() if not x.startswith('kick ')]

    def test_failing_post_script_keeps_a_good_backup(self):
        self.env['POST_BACKUP_SCRIPT'] = 'exit 1'
        self.trigger()
        self.assertEqual(len(list(self.dest.glob('*.tar.gz'))), 1)
        self.assertFalse(list(self.work.glob('failed-*')))

    def test_quiet_when_compose_cannot_identify_the_sidecar(self):
        # host networking gives the sidecar the host's hostname
        docker = self.root / 'docker'
        docker.write_text(docker.read_text().replace(
            'case " $* " in', f'case "$*" in *" inspect {socket.gethostname()}") '
            'echo "No such container" >&2; exit 1 ;; esac\ncase " $* " in', 1))
        self.trigger()
        self.assertNotIn('No such container', self.output)

    def test_hold_until_new_healthy_boot(self):
        self.state('exit', status='exited', ExitCode=137)
        expected = ['save-all', 'stop']
        self.assertEqual(self.trigger(False), expected)
        self.assertEqual(self.trigger(), expected)
        self.state()  # stale healthy state of old boot
        self.assertEqual(self.trigger(), expected)
        self.state(started='external', health='starting')
        self.assertEqual(self.trigger(), expected)
        self.assertFalse(list(self.dest.iterdir()))
        self.state(started='external')
        self.state('exit', status='exited', started='external')
        self.assertEqual(self.trigger(), expected + ['save-all', 'stop', 'start'])
        with tarfile.open(next(self.dest.glob('*.tar.gz'))) as archive:
            self.assertEqual(archive.extractfile('./world/level.dat').read(), b'before')

    def test_manual_runs_ignore_separation_but_never_overlap(self):
        self.env['MIN_BACKUP_SEPARATION'] = '1h'
        with (self.work / 'offline.lock').open('a') as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.trigger(), [])
        run = ['save-all', 'stop', 'start']
        self.assertEqual(self.trigger(), run)
        self.boot(2)
        self.assertEqual(self.trigger(), run * 2)

    def test_restarted_sidecar_starts_the_server_it_stopped(self):
        self.tool('cp', 'kill -9 $PPID; sleep 1')  # the sidecar dies mid-copy
        self.assertEqual(self.trigger(False), ['save-all', 'stop'])
        (self.root / 'cp').unlink()
        self.assertEqual(self.trigger(), ['save-all', 'stop', 'start'])
        self.assertFalse(list(self.work.glob('copy-*')))

    def test_restarted_sidecar_leaves_an_unclean_stop_alone(self):
        self.state('exit', status='exited', ExitCode=137)
        docker = self.root / 'docker'
        stop = '"$OFFLINE_WORK_DIR/exit" "$OFFLINE_WORK_DIR/engine"'
        docker.write_text(docker.read_text().replace(stop, stop + '; kill -9 $PPID'))
        self.assertEqual(self.trigger(False), ['save-all', 'stop'])
        self.assertEqual(self.trigger(), ['save-all', 'stop'])

    def test_accepts_the_compose_service_name(self):
        self.env['MC_CONTAINER'] = 'mc'
        (self.work / 'service').write_text('test-mc\n')
        self.assertEqual(self.trigger(), ['save-all', 'stop', 'start'])

    def test_busy_upload_does_not_block_the_next_backup(self):
        run = ['save-all', 'stop', 'start']
        with (self.work / 'upload.lock').open('a') as fd:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.trigger(), run)
            ready, = self.work.glob('ready-*')
            self.assertEqual(ready.stat().st_mode & 0o777, 0o755)
            time.sleep(1.1)
            self.boot(2)
            self.assertEqual(self.trigger(), run * 2)
            self.boot(3)
            self.assertEqual(self.trigger(), run * 2)  # two copies is the disk limit
            self.assertFalse(list(self.dest.iterdir()))
        self.assertEqual(self.trigger(), run * 2)
        self.assertEqual(len(list(self.dest.glob('*.tar.gz'))), 2)
        self.assertFalse(list(self.work.glob('ready-*')))

    def test_archiving_drops_to_the_backup_owner(self):
        self.tool('entrypoint-demoter', 'echo "as $2" >> "$EVENTS"; shift 2; exec "$@"')
        self.assertEqual(self.trigger(), ['as /backups', 'save-all', 'stop', 'start', 'as /backups'])

    def test_loop_keeps_scheduling_while_an_upload_hangs(self):
        self.tool('docker', r"""
engine="$OFFLINE_WORK_DIR/engine"
case " $* " in
 *' inspect '*) cat "$engine" ;;
 *' stop '*) echo stop >> "$EVENTS"
   sed -i -e 's/"running"/"exited"/' -e 's/"Running": true/"Running": false/' \
          -e 's/"FinishedAt": ""/"FinishedAt": "end"/' "$engine" ;;
 *' start '*) echo start >> "$EVENTS"
   sed -i -e 's/"exited"/"running"/' -e 's/"Running": false/"Running": true/' \
          -e 's/"FinishedAt": "end"/"FinishedAt": ""/' -e 's/"boot1*/&1/' "$engine" ;;
esac""")
        self.env.update(BACKUP_INTERVAL='1s', OFFLINE_POLL_INTERVAL='0.2s',
                        PRE_BACKUP_SCRIPT='sleep 30')
        loop = subprocess.Popen(['bash', ROOT / 'scripts/bin/backup', 'loop'], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            deadline = time.time() + 15
            while self.events.read_text().count('start') < 2 and time.time() < deadline:
                time.sleep(0.2)
            self.assertEqual(self.events.read_text().count('start'), 2)
        finally:
            os.killpg(loop.pid, signal.SIGKILL)
            loop.wait()

    def test_generated_rcon_password(self):
        (self.src / '.rcon-cli.env').write_text('password=gen=erated\n')
        self.tool('rcon-cli', '[ "$RCON_PASSWORD" = "gen=erated" ]; echo "$*" >> "$EVENTS"')
        self.assertEqual(self.trigger(), ['save-all', 'stop', 'start'])

    def test_oom_with_zero_code_is_not_clean(self):
        self.state('exit', status='exited', OOMKilled=True)
        self.assertEqual(self.trigger(False), ['save-all', 'stop'])
        self.assertFalse(list(self.dest.iterdir()))

    def test_failed_copy_after_clean_exit_still_restarts(self):
        self.tool('cp', 'exit 1')
        self.assertEqual(self.trigger(False), ['save-all', 'stop', 'start'])
        self.assertFalse(list(self.dest.iterdir()))

    def test_copy_is_discarded_if_the_server_starts_during_it(self):
        self.tool('cp', '/bin/cp "$@"; /bin/cp "$OFFLINE_WORK_DIR/reboot" "$OFFLINE_WORK_DIR/engine"')
        self.assertEqual(self.trigger(False), ['save-all', 'stop'])
        self.assertFalse(list(self.work.glob('ready-*')))
        self.assertFalse(list(self.dest.iterdir()))

    def test_pause_skips_until_someone_has_played(self):
        player = self.src / 'world/playerdata/a.dat'
        player.parent.mkdir()
        player.write_text('x')
        os.utime(player, (time.time() - 100,) * 2)
        (self.work / 'state.json').write_text(json.dumps({'copied': time.time() - 50}))
        self.env.update(PAUSE_IF_NO_PLAYERS='true', BACKUP_INTERVAL='1s',
                        PLAYERS_ONLINE_CHECK_INTERVAL='0.2s',
                        PRE_SAVE_ALL_SCRIPT='echo warned >> "$EVENTS"')
        loop = subprocess.Popen(['bash', ROOT / 'scripts/bin/backup', 'loop'], env=self.env,
                                stdout=(self.root / 'log').open('w'), stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            time.sleep(2.5)
            self.assertEqual(self.events.read_text(), '')
            self.assertIn('nobody has played', (self.root / 'log').read_text())
            os.utime(player)  # someone has been on
            deadline = time.time() + 10
            while 'start' not in self.events.read_text() and time.time() < deadline:
                time.sleep(0.2)
        finally:
            os.killpg(loop.pid, signal.SIGKILL)
            loop.wait()
        self.assertEqual(self.events.read_text().splitlines(),
                         ['warned', 'save-all', 'stop', 'start'])

    def test_save_all_can_be_turned_off(self):
        self.env['ENABLE_SAVE_ALL'] = 'false'
        self.assertEqual(self.trigger(), ['stop', 'start'])

    def test_in_game_command_installs_itself_and_triggers_a_backup(self):
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        self.env.update(IN_GAME_COMMAND='true', API_PORT=str(port), BACKUP_INTERVAL='1h',
                        BACKUP_ON_STARTUP='false', PLAYERS='2',
                        PLAYERS_ONLINE_CHECK_INTERVAL='0.2s')
        url = f'http://127.0.0.1:{port}/backup'
        # The first load is refused, as by a server that is not ready for it.
        self.tool('rcon-cli', '''echo "$*" >> "$EVENTS"
if [ "$1" != script ]; then echo "Saved the game"
elif [ -e "$OFFLINE_WORK_DIR/refused" ]; then echo "restart-and-backup app loaded with /restart-and-backup command"
else touch "$OFFLINE_WORK_DIR/refused"; echo "Unknown error"; fi''')

        def post():
            try:
                return urllib.request.urlopen(url, data=b'', timeout=10).status
            except urllib.error.HTTPError as error:
                return error.code

        def wait(word):
            deadline = time.time() + 10
            while word not in self.events.read_text() and time.time() < deadline:
                time.sleep(0.1)

        loop = subprocess.Popen(['bash', ROOT / 'scripts/bin/backup', 'loop'], env=self.env,
                                stdout=(self.root / 'log').open('w'), stderr=subprocess.STDOUT,
                                start_new_session=True)
        try:
            wait('script load restart-and-backup\nscript load')
            self.assertIn(url, (self.work / 'installed').read_text())
            self.assertIn('/data/world/scripts', (self.work / 'exec').read_text())
            with (self.work / 'offline.lock').open('a') as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                self.assertEqual(post(), 409)
            self.assertEqual(post(), 202)
            wait('start\n')
        finally:
            os.killpg(loop.pid, signal.SIGKILL)
            loop.wait()
        self.assertEqual(self.events.read_text().splitlines(),
                         ['script load restart-and-backup', 'script load restart-and-backup',
                          KICK + 'a manual in-game backup', 'save-all',
                          KICK + 'a manual in-game backup', 'stop', 'start'])

    def test_every_run_that_may_disconnect_players_says_why(self):
        self.trigger()
        self.assertEqual(self.events.read_text().splitlines(),
                         [KICK + 'a manual backup', 'save-all',
                          KICK + 'a manual backup', 'stop', 'start'])
        self.boot(2)
        self.events.write_text('')
        self.env.update(KICK_WINDOW_START='00:00', KICK_WINDOW_END='23:59', PLAYERS='2',
                        BACKUP_INTERVAL='1h', PLAYERS_ONLINE_CHECK_INTERVAL='0.2s')
        loop = subprocess.Popen(['bash', ROOT / 'scripts/bin/backup', 'loop'], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            deadline = time.time() + 10
            while 'start\n' not in self.events.read_text() and time.time() < deadline:
                time.sleep(0.1)
        finally:
            os.killpg(loop.pid, signal.SIGKILL)
            loop.wait()
        self.assertEqual(self.events.read_text().splitlines(),
                         [KICK + 'an offline backup', 'save-all',
                          KICK + 'an offline backup', 'stop', 'start'])

    def test_rejoin_before_stop(self):
        self.tool('mc-monitor', 'if [ -s "$EVENTS" ]; then echo 1; else echo 0; fi')
        self.env.update(BACKUP_INTERVAL='1s', OFFLINE_POLL_INTERVAL='0.2s')
        loop = subprocess.Popen(['bash', ROOT / 'scripts/bin/backup', 'loop'], env=self.env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            deadline = time.time() + 10
            while not self.events.read_text() and time.time() < deadline:
                time.sleep(0.2)
            time.sleep(1.5)
        finally:
            os.killpg(loop.pid, signal.SIGKILL)
            loop.wait()
        self.assertEqual(self.events.read_text().splitlines(), ['save-all'])

    def test_manual_backup_acts_like_the_kick_window(self):
        self.env.update(PLAYERS='2', OFFLINE_IDLE_TIME='1h')
        self.assertEqual(self.trigger(), ['save-all', 'stop', 'start'])
        for line in ('Waiting for test-mc to stop', 'Copying server data', 'Starting test-mc',
                     'Archiving snapshot'):
            self.assertIn(line, self.output)

    def test_cron_reserves_night_slot_across_midnight(self):
        from datetime import datetime
        from unittest.mock import patch
        from offline import Schedule
        self.env.update(CRON_SCHEDULE='0 1,15,23 * * *', KICK_WINDOW_START='00:30',
                        KICK_WINDOW_END='03:00', MIN_BACKUP_SEPARATION='3h')
        with patch.dict(os.environ, self.env, clear=True):
            plan = Schedule()
        def stamp(day, hour):
            return datetime.fromisoformat(f'2026-07-{day:02}T{hour:02}:00:00+00:00').timestamp()
        day, late, night = stamp(1, 15), stamp(1, 23), stamp(2, 1)
        self.assertEqual(plan.after(day), late)
        self.assertTrue(plan.allowed(day, None, late, idle=True))
        self.assertFalse(plan.allowed(day, None, late, idle=False))
        self.assertFalse(plan.allowed(late, day, night, idle=True))
        self.assertTrue(plan.allowed(night, day, plan.after(night), idle=False))
        self.assertFalse(plan.allowed(night, late, plan.after(night), idle=False))
        self.assertFalse(plan.can_kick(stamp(2, 3)))
