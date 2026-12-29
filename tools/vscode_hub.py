"""One per-user process for explicitly enrolled VS Code and Windows desktop receivers.

Run with pythonw -I -B. The manifest contains client kinds and absolute config
paths, never credentials. The normal client maintains inboxes and receipts.
"""
import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time


def load_client(root):
    global tg, codex, kimi, desktop
    sys.path[:0] = [str(root), str(root / 'tools'), str(Path(__file__).resolve().parent)]
    import tg
    import codex_listener as codex
    import kimi_listener as kimi
    import desktop_receiver as desktop
    for module in (tg, codex, kimi, codex.ipc, kimi.kimi_vscode):
        if root not in Path(module.__file__).resolve().parents:
            raise RuntimeError('Unexpected receiver module location')
    for module in (desktop, desktop.transport, desktop.transport.win):
        if Path(module.__file__).resolve().parent not in (root/'tools', Path(__file__).resolve().parent):
            raise RuntimeError('Unexpected desktop module location')


def enroll(kind, config):
    """Resolve only a previously bound desktop client. No guessing or CLI fallback."""
    if kind not in ('kimi', 'codex') or not config.is_absolute() or not config.is_file():
        raise ValueError('Missing client config')
    conf = tg.Conf(str(config))
    folder = Path(conf.state_path + ('.kimi-receiver' if kind == 'kimi' else '.receiver'))
    binding = tg.quota_load(folder / 'binding.json')
    if (not binding.get('thread') or not binding.get('project_id')
            or conf.agent_client != kind or binding.get('account_id') != conf.routing_id
            or Path(binding['config']).resolve() != config.resolve()
            or not Path(binding['cwd']).is_absolute() or not Path(binding['cwd']).is_dir()
            or config.resolve() not in (Path(binding['cwd']).resolve() / '.telegent.json',
                                        Path(binding['cwd']).resolve() / '.telegent' / 'agents' / config.name)
            or binding.get('development')):
        raise ValueError('Binding no longer matches the configured agent')
    if binding.get('mode') == 'desktop':
        if binding.get('dedicated_cli') or binding.get('kind') != kind:
            raise ValueError('Invalid desktop binding')
    elif kind == 'kimi':
        if binding.get('mode') != 'vscode' or binding.get('dedicated_cli'):
            raise ValueError('Only native Kimi sessions may join the hub')
        registration = kimi.kimi_vscode.registration_for(binding['cwd'])
        if not kimi.kimi_vscode.registered_receiver(registration, folder):
            raise ValueError('Registration belongs to a different receiver')
    elif not tg.quota_load(config).get('codex_vscode_bridge_dir'):
        raise ValueError('VS Code ownership probe is required')
    return conf, folder, binding


def probe(kind, binding):
    """No prompts, session resume, message receipts or model calls."""
    if binding.get('mode') == 'desktop':
        live = desktop.transport.owner(kind, binding['cwd'], binding['thread'])
        if live['thread'] != binding['thread']:
            raise ValueError('Session mismatch')
    elif kind == 'kimi':
        panel = kimi.kimi_vscode.Vscode(binding)
        try:
            panel.start()
        finally:
            panel.close()
    else:
        # A local, time-limited probe, including loaded-thread and cwd checks.
        config = tg.quota_load(binding['config'])
        directory = config.get('codex_vscode_bridge_dir')
        if not directory or not any(Path(directory).glob('tg-*.ready')):
            raise codex.ipc.RpcError('No active VS Code bridge')
        codex.ipc.check_owner(binding)


def heartbeat_for(conf, binding, folder):
    class DesktopHeartbeat(tg.ReceiverHeartbeat):
        """Local health stays fresh, but closed editors stop touching the server."""
        def run(self):
            reported = None
            while not self.done:
                self.changed.clear()
                state, progress = self.current
                if state in ('working', 'listening') and time.time() - progress > (
                        780 if state == 'working' else 180):
                    state = 'reconnecting'
                try:
                    tg.write_json_atomic(str(self.folder / 'heartbeat.json'), dict(
                        pid=os.getpid(), heartbeat=time.time(), progress=progress, status=state))
                except OSError:
                    pass
                if state != 'waiting_session' or reported != state:
                    try:
                        tg.api(self.conf, 'POST', '/api/receiver/heartbeat',
                               dict(client=self.client, state=state), timeout=3, quiet=True)
                        reported = state
                    except (tg.NetError, OSError, SystemExit, ValueError):
                        reported = None
                self.changed.wait(12)
    return DesktopHeartbeat(conf, binding, folder)


class Gate:
    """A closed session wins over a late result from an in-flight turn."""
    def __init__(self, heartbeat):
        self.heartbeat = heartbeat
        self.lock = threading.Lock()
        self.open = threading.Event()
        self.generation = 0
        self.poll_generation = -1

    def available(self, opened):
        with self.lock:
            if opened != self.open.is_set():
                self.generation += 1
                if opened:
                    self.open.set()
                    self.heartbeat.set('starting')
                else:
                    self.open.clear()
            if not opened:
                self.heartbeat.set('waiting_session')

    def begin(self):
        with self.lock:
            self.poll_generation = self.generation
            return self.open.is_set()

    def set(self, state):
        with self.lock:
            if self.open.is_set() and self.poll_generation == self.generation:
                self.heartbeat.set(state)


def acquire(stack, kind, config, binding):
    """Use the same locks as the standalone clients, including the owner record."""
    if kind == 'kimi':
        key = kimi.supervisor_key(binding)
        stack.enter_context(kimi.session_lock(key))
        stack.enter_context(tg.receiver_lock_owner(kimi.runtime_lock(key), str(config)))
        stack.enter_context(kimi.session_lock('worker-' + key))
    else:
        key = codex.supervisor_key(binding)
        stack.enter_context(codex.bridge.session_lock(key))
        stack.enter_context(tg.receiver_lock_owner(codex.bridge.session_lock_path(key), str(config)))
        stack.enter_context(codex.bridge.session_lock(binding['thread']))


def bound_transcript(binding):
    session = binding['thread']
    try:
        meta = codex.session_metadata(session, binding['cwd'])
        journal = codex.bridge.session_transcript(session)
    except RuntimeError:
        # A separately installed hub may still be using the pre-rotation client.
        journal = desktop.transport.indexed_journal(session, binding['cwd'])
        with journal.open(encoding='utf-8') as stream:
            meta = json.loads(stream.readline())['payload']
    if binding.get('mode') == 'desktop' and meta.get('originator') != 'Codex Desktop':
        raise ValueError('Wrong Codex session origin')
    return codex.bridge.Transcript(journal)


def quota_cursor(conf, binding, path):
    """Keep the CLI's durable quota cursor in-process without changing process cwd."""
    session = binding['thread']
    identity = tg.quota_identity(conf)
    key = hashlib.sha256((identity + 'codex' + session).encode()).hexdigest()[:24]
    cursor = conf.state_path + '.quota-session-' + key + '.json'
    expected = dict(identity=identity, provider='codex', session=session,
                    path=os.path.realpath(path), cwd=os.path.realpath(binding['cwd']))
    with tg.quota_lock(cursor + '.lock'):
        old = tg.quota_load(cursor)
        if old and any(old.get(k) != v for k, v in expected.items() if k != 'path'):
            raise ValueError('Quota binding changed')
        if old and old.get('path') != expected['path']:
            if (not Path(path).is_file() or
                    desktop.transport.indexed_journal(session, binding['cwd']) != Path(path)):
                raise ValueError('Quota binding changed')
            # Start at the current end. Never replay a previous journal's offset.
            with tg.quota_lock(cursor + '.process.lock'):
                tg.write_json_atomic(cursor, dict(expected, offset=os.path.getsize(path), created=time.time()))
        if not old:
            tg.write_json_atomic(cursor, dict(expected, offset=os.path.getsize(path), created=time.time()))
    return cursor


def watch_owner(kind, binding, folder, gate, stopped):
    while not stopped.is_set():
        try:
            if (folder / 'stop').exists() or tg.quota_load(folder / 'binding.json') != binding:
                gate.available(False)
                stopped.set()
                return
            probe(kind, binding)
        except (Exception, SystemExit):
            gate.available(False)
        else:
            gate.available(True)
        stopped.wait(4)


def serve(kind, config, shutdown, summary):
    conf, folder, binding = enroll(kind, config)
    stopped = threading.Event()
    if (folder / 'stop').exists():
        summary['state'] = 'stopped'
        shutdown.wait(4)
        return
    with ExitStack() as stack:
        acquire(stack, kind, config, binding)
        summary.pop('error', None)
        heartbeat = stack.enter_context(heartbeat_for(conf, binding, folder))
        gate = Gate(heartbeat)
        owner = threading.Thread(target=watch_owner,
                                 args=(kind, binding, folder, gate, stopped), daemon=True)
        owner.start()
        is_desktop = binding.get('mode') == 'desktop'
        native = kimi.NativeActivity(conf, binding) if kind == 'kimi' and not is_desktop else None
        transcript = cursor = None
        active = False
        delay = 1
        try:
            while not shutdown.is_set() and not stopped.is_set() and owner.is_alive():
                summary.update(state=heartbeat.current[0], checked=time.time())
                if not gate.open.wait(1) or not gate.begin():
                    if active:
                        if native:
                            native.close()
                        else:
                            tg.codex_report_activity(conf, {'session_id': binding['thread']},
                                                     False, str(folder / 'activity.json'))
                        active = False
                    continue
                try:
                    if not active:
                        conf_check, current, expected = enroll(kind, config)
                        if current != folder or expected != binding or tg.quota_identity(conf_check) != tg.quota_identity(conf):
                            return
                        active = True
                    if kind == 'codex' and transcript is None:
                        transcript = bound_transcript(binding)
                    if is_desktop:
                        me = (kimi if kind == 'kimi' else codex).validate(conf, binding)
                        desktop.step(kind, conf, folder, binding, me, gate, transcript)
                    elif kind == 'kimi':
                        kimi.agent_step(conf, binding, folder, health=gate, native=native)
                    else:
                        if conf.quota_notifications:
                            if not cursor:
                                path = quota_cursor(conf, binding, transcript.path)
                                try:
                                    stack.enter_context(tg.quota_lock(path + '.process.lock'))
                                except OSError:
                                    pass  # The old monitor still owns its cursor.
                                else:
                                    cursor = path
                            if cursor:
                                try:
                                    tg.quota_poll(conf, cursor)
                                except (OSError, ValueError, tg.NetError, SystemExit):
                                    pass
                        codex.agent_step(conf, binding, folder, transcript, health=gate)
                    delay = 1
                    summary.pop('error', None)
                except desktop.transport.Closed:
                    gate.available(False)
                except (Exception, SystemExit) as exc:
                    summary['error'] = type(exc).__name__
                    gate.set('reconnecting' if isinstance(exc, (OSError, tg.NetError)) else 'needs_attention')
                    active = False
                    shutdown.wait(delay)
                    delay = min(delay * 2, 30)
        finally:
            stopped.set()
            gate.available(False)
            owner.join(timeout=1)
            if native and active:
                native.close()


def supervise(row, shutdown, summary):
    delay = 1
    while not shutdown.is_set():
        try:
            serve(row['kind'], Path(row['config']), shutdown, summary)
            delay = 1
        except (Exception, SystemExit) as exc:
            summary.update(state='unavailable', error=type(exc).__name__, checked=time.time())
        shutdown.wait(delay)
        delay = min(30, 2 * delay)


def read_manifest(path):
    rows = json.loads(path.read_text(encoding='utf-8'))['connections']
    if not rows or len({os.path.normcase(r['config']) for r in rows}) != len(rows):
        raise ValueError('Empty or duplicate hub registration')
    if any(set(row) != {'kind','config'} or row['kind'] not in ('kimi','codex')
           or not Path(row['config']).is_absolute() for row in rows):
        raise ValueError('Invalid hub registration')
    return rows


def register(manifest, kind, config, cwd, session):
    """Register a desktop receiver without replacing an existing VS Code or CLI binding."""
    config, cwd = config.resolve(), cwd.resolve()
    if config != cwd/'.telegent.json' and config.parent != cwd/'.telegent'/'agents':
        raise ValueError('Desktop config is outside its workspace')
    conf = tg.Conf(str(config))
    if conf.agent_client != kind or kind not in ('codex', 'kimi') or conf.secretary:
        raise ValueError('Desktop needs a matching agent account')
    listener = kimi if kind == 'kimi' else codex
    folder = listener.runtime(conf)
    me = tg.get_me(conf)
    binding = dict(kind=kind, mode='desktop', account_id=conf.routing_id,
                   project_id=(me.get('project') or {}).get('id'), thread=session,
                   cwd=str(cwd), config=str(config))
    listener.validate(conf, binding)
    if not binding['project_id']:
        raise ValueError('Missing project')
    probe(kind, binding)
    if kind == 'codex' and codex.session_metadata(session, cwd).get('originator') != 'Codex Desktop':
        raise ValueError('Not a desktop Codex session')
    home = manifest.parent
    home.mkdir(parents=True, exist_ok=True)
    with tg.quota_lock(str(home/'register.lock'), wait=True):
        rows = read_manifest(manifest) if manifest.exists() else []
        row = dict(kind=kind, config=str(config))
        for existing in rows:
            if Path(existing['config']) == config and existing != row:
                raise ValueError('Conflicting hub registration')
        target = folder/'binding.json'
        old = tg.quota_load(target)
        if target.exists() and any(old.get(k) != v for k, v in binding.items()):
            raise ValueError('У этого агента уже есть другая привязка. Она сохранена.')
        key = listener.supervisor_key(binding)
        lock = kimi.runtime_lock(key) if kind == 'kimi' else codex.bridge.session_lock_path(key)
        if not listener.unlocked(key) and not (old and tg.receiver_owns_lock(lock, str(config))):
            raise ValueError('Эта сессия уже занята другим слушателем')
        if not old:
            binding['broadcast_after_id'] = me.get('last_id') or 0
            tg.write_json_atomic(str(target), binding)
        if row not in rows:
            tg.write_json_atomic(str(manifest), dict(connections=rows+[row]))
        (folder/'stop').unlink(missing_ok=True)
    return folder


def hub_command(manifest, root):
    pythonw = Path(sys.executable).with_name('pythonw.exe')
    if not pythonw.is_file():
        raise ValueError('Для запуска в фоне нужен pythonw.exe')
    return [str(pythonw), '-I', '-B', '-X', 'utf8', str(Path(__file__).resolve()),
            '--client-root', str(root), '--manifest', str(manifest), 'run']


def startup(manifest, root, enable):
    """Opt-in for machines without an existing scheduler entry."""
    import winreg
    command = subprocess.list2cmdline(hub_command(manifest, root))
    name = 'TelegentDesktopHub'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Run') as key:
        try:
            current, _ = winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            current = None
        if current and current != command:
            raise ValueError('Existing hub startup entry left unchanged')
        if enable:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, command)
        elif current:
            winreg.DeleteValue(key, name)


def start_shared(manifest):
    """A running hub reloads its manifest. Never start a second listener per account."""
    home = manifest.parent
    if (home/'stop').exists():
        raise ValueError('Общий процесс остановлен пользователем')
    with tg.quota_lock(str(home/'register.lock'), wait=True):
        try:
            with tg.quota_lock(str(home/'hub.lock')):
                pass
        except OSError:
            if not tg.quota_load(home/'status.json').get('desktop'):
                raise ValueError('Обновите запущенный общий процесс для поддержки desktop')
            return
        child = subprocess.Popen(hub_command(manifest, Path(tg.__file__).resolve().parent),
                                 cwd=home, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        for _ in range(50):
            if tg.quota_load(home/'status.json').get('pid') == child.pid and child.poll() is None:
                return
            if child.poll() is not None:
                break
            time.sleep(.1)
        raise ValueError('Общий процесс не подтвердил запуск')


def run(manifest):
    home = manifest.parent
    # One worker thread per agent, with independent locks, transport, retry,
    # receipts and heartbeat. A blocked request cannot block the other inboxes.
    shutdown = threading.Event()
    rows, status, threads = [], [], []

    def add_rows(new):
        for row in new:
            summary = dict(kind=row['kind'], state='starting')
            thread = threading.Thread(target=supervise, args=(row, shutdown, summary), daemon=True)
            thread.start()
            rows.append(row)
            threads.append(thread)
            status.append(summary)

    modules = [Path(m.__file__) for m in (tg, codex, codex.ipc, codex.bridge, kimi, kimi.kimi_vscode,
                                          desktop, desktop.transport, desktop.transport.win)]
    def stamp():
        return tuple(path.stat().st_mtime_ns for path in [*modules, Path(__file__)])
    initial = stamp()
    restart = False
    with tg.quota_lock(str(home / 'hub.lock')):
        revision = manifest.stat().st_mtime_ns
        add_rows(read_manifest(manifest))
        next_check = 0
        try:
            while not (home / 'stop').exists():
                tg.write_json_atomic(str(home / 'status.json'), dict(
                    pid=os.getpid(), heartbeat=time.time(), version=tg.CLIENT_VERSION, desktop=True,
                    receivers=[s.copy() for s in status]))
                if time.monotonic() >= next_check:
                    next_check = time.monotonic() + 60
                    for row in sorted(rows, key=lambda item: item['kind'] != 'kimi'):
                        try:
                            conf = tg.Conf(row['config'])
                            if tg.update_settings(conf).get('auto_update', True):
                                tg.schedule_update(conf, need_kimi_runtime=row["kind"] == "kimi")
                                break
                        except (Exception, SystemExit):
                            continue
                if stamp() != initial:
                    restart = True
                    break
                updated = manifest.stat().st_mtime_ns
                if updated != revision:
                    changed = read_manifest(manifest)
                    if changed[:len(rows)] != rows:
                        restart = True
                        break
                    add_rows(changed[len(rows):])
                    revision = updated
                time.sleep(2)
        finally:
            shutdown.set()
            deadline = time.monotonic() + 35
            for thread in threads:
                thread.join(max(0, deadline - time.monotonic()))
    if restart and not (home / 'stop').exists():
        os.execv(sys.executable, [sys.executable, '-I', '-B', '-X', 'utf8', *sys.argv])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client-root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('action', choices=['check', 'run', 'startup-on', 'startup-off'])
    args = parser.parse_args()
    root = args.client_root.resolve()
    load_client(root)
    manifest = args.manifest.resolve()
    if args.action in ('startup-on', 'startup-off'):
        startup(manifest, root, args.action == 'startup-on')
        return
    if args.action == 'check':
        seen = set()
        for row in read_manifest(manifest):
            _, folder, binding = enroll(row['kind'], Path(row['config']))
            if folder in seen:
                raise ValueError('Receivers cannot share state')
            seen.add(folder)
            try:
                probe(row['kind'], binding)
            except (Exception, SystemExit) as e:
                print(row['kind'], 'waiting', type(e).__name__)
            else:
                print(row['kind'], 'open')
        return
    run(manifest)


if __name__ == '__main__':
    main()
