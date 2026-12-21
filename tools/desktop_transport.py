"""Native transport for the *currently displayed* Windows desktop conversation."""
from contextlib import closing
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import uuid

import desktop_windows as win


class Unavailable(OSError):
    pass


class Closed(Unavailable):
    """Preflight failed before the transport could receive any message."""


def app_windows(kind):
    names = ('kimi code.exe',) if kind == 'kimi' else ('chatgpt.exe', 'codex.exe')
    for pid, path, hwnd in win.windows(names):
        if kind == 'kimi':
            if path.parent not in (Path(os.environ['LOCALAPPDATA'])/'Programs'/'Kimi Code',
                                    Path(os.environ['ProgramFiles'])/'Kimi Code'):
                continue
        elif (path.parent.name != 'app' or not path.parent.parent.name.startswith('OpenAI.Codex_')
              or not path.parent.parent.name.endswith('__2p2nqsd0c76g0')
              or path.parent.parent.parent != Path(os.environ['ProgramFiles'])/'WindowsApps'):
            continue
        try:
            docs = win.documents(hwnd)
        except OSError:
            continue
        for url, title in docs:
            yield pid, path, url, title


def launched_by(kind):
    for app in win.parent_apps():
        if app.name.lower() == 'code.exe':
            return False
        if kind == 'kimi' and app.name.lower() == 'kimi code.exe':
            return True
        if kind == 'codex' and app.name.lower() == 'chatgpt.exe' and app.parent.parent.name.startswith('OpenAI.Codex_'):
            return True
    return False


def kimi_home():
    return Path(os.environ.get('KIMI_CODE_HOME') or Path.home()/'.kimi-code')


def kap(pid, port, session, *, prompt=None, key=None):
    """No proxies, redirects, externally supplied URLs or authentication in logs."""
    if not re.fullmatch(r'session_[0-9a-f-]{36}', session):
        raise ValueError('Invalid Kimi desktop session')
    path = '/api/v1/sessions/' + session
    body = None
    if prompt is not None:
        path += '/prompts/' + str(uuid.UUID(key))
        body = json.dumps(dict(delivery='queue', content=[dict(type='text', text=prompt)])).encode()
    with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=4)) as conn:
        conn.connect()
        win.verify_peer(conn.sock, pid)
        token = (kimi_home()/'server.token').read_text(encoding='utf-8').strip()
        conn.request('PUT' if body else 'GET', path, body, {
            'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        response = conn.getresponse()
        if response.status not in (200, 201, 202):
            raise Unavailable('KAP HTTP ' + str(response.status))
        result = json.loads(response.read(2*1024*1024))
        if result.get('code') != 0 or not isinstance(result.get('data'), dict):
            raise Unavailable('Unexpected KAP response')
        return result['data']


def kimi_owner(cwd, session=None):
    instances = {}
    for descriptor in (kimi_home()/'server'/'instances').glob('*.json'):
        try:
            data = json.loads(descriptor.read_text(encoding='utf-8'))
            if (data.get('product') == 'kimi-code-desktop' and data.get('host') == '127.0.0.1'
                    and 0 < int(data['port']) < 65536):
                instances[int(data['pid'])] = int(data['port'])
        except (OSError, KeyError, TypeError, ValueError):
            continue
    owners = {}
    for pid, _, url, _ in app_windows('kimi'):
        match = re.fullmatch(r'app://renderer/sessions/(session_[a-f0-9-]{36})', url)
        if not match or pid not in instances:
            continue
        sid = match[1]
        if session and session not in (sid, sid[8:]):
            continue
        info = kap(pid, instances[pid], sid)
        if (info.get('id') == sid and info.get('client_kind') == 'desktop'
                and info.get('archived') is False and info.get('cwd')
                and Path(info['cwd']).resolve() == Path(cwd).resolve()):
            owners[(pid, sid)] = dict(thread=sid, pid=pid, port=instances[pid],
                                      busy=info.get('activity') != 'idle' or
                                      info.get('pending_interaction') not in (None, 'none'))
    if len(owners) != 1:
        raise Closed('Откройте один нужный диалог Kimi Code в папке проекта')
    return next(iter(owners.values()))


def codex_index():
    home = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')
    stores = list(home.glob('state_[0-9]*.sqlite'))
    if len(stores) != 1:
        raise Unavailable('Cannot identify the Codex thread store')
    return closing(sqlite3.connect(stores[0].resolve().as_uri()+'?mode=ro', uri=True, timeout=1))


def indexed_journal(session, cwd=None):
    """Codex can rotate a thread across dated journals. Never guess by mtime."""
    if str(uuid.UUID(session)) != session:
        raise ValueError('Invalid Codex thread')
    with codex_index() as db:
        rows = db.execute('SELECT rollout_path,cwd FROM threads WHERE id=? AND archived=0',
                          (session,)).fetchall()
    if len(rows) != 1:
        raise Unavailable('No unambiguous journal for this session')
    raw, workspace = rows[0]
    root = Path(os.environ.get('CODEX_HOME') or Path.home()/'.codex')/'sessions'
    candidates = [p for p in root.rglob('*'+session+'*.jsonl') if p.samefile(raw)
                  and root.resolve() in p.resolve().parents]
    if len(candidates) != 1 or (cwd and not Path(workspace).samefile(cwd)):
        raise Unavailable('Codex journal does not belong to this workspace')
    with candidates[0].open(encoding='utf-8') as stream:
        event = json.loads(stream.readline())
    meta = event.get('payload', {})
    if (event.get('type') != 'session_meta' or meta.get('id') != session
            or not meta.get('cwd') or not Path(meta['cwd']).samefile(workspace)):
        raise Unavailable('Mismatched Codex journal header')
    return candidates[0]


def codex_owner(cwd, session=None):
    # The Electron document has no thread URL. Use its exact unique display
    # name only as a presence signal. Never dispatch by name, recency or PID.
    owners = {}
    with codex_index() as db:
        for _, app, url, title in app_windows('codex'):
            if url != 'app://-/index.html' or not title.strip():
                continue
            rows = db.execute("""SELECT id, cwd, originator, archived FROM threads
                               WHERE coalesce(nullif(name,''),title)=? LIMIT 2""", (title,)).fetchall()
            if len(rows) != 1:
                continue
            sid, folder, origin, archived = rows[0]
            if (not archived and origin == 'Codex Desktop' and (not session or session == sid)
                    and str(uuid.UUID(sid)) == sid and Path(folder).samefile(cwd)):
                exe = app.parent/'resources'/'codex.exe'
                if exe.is_file():
                    owners[sid] = dict(thread=sid, exe=exe)
    if len(owners) != 1:
        raise Closed('Откройте нужный диалог Codex с уникальным названием в папке проекта')
    return next(iter(owners.values()))


def owner(kind, cwd, session=None):
    if kind == 'codex':
        return codex_owner(cwd, session)
    if kind == 'kimi':
        return kimi_owner(cwd, session)
    raise ValueError('Unsupported desktop application')


def submit(kind, binding, text, key):
    """Check ownership again immediately before dispatch. Never resume a closed thread."""
    sid = binding['thread']
    try:
        live = owner(kind, binding['cwd'], sid)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise Closed('Desktop no longer available') from exc
    if live['thread'] != sid:
        raise Closed('Desktop binding changed')
    if kind == 'kimi':
        response = kap(live['pid'], live['port'], sid, prompt=text, key=key)
        if response.get('accepted_as') not in ('turn', 'queue'):
            raise Unavailable('Kimi did not accept the prompt')
        return response['accepted_as']
    # Treat command success as enqueued, never as proof of reading or processing.
    result = subprocess.run([str(live['exe']), 'queue', '--thread', sid, '--message', text],
                            cwd=binding['cwd'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                            timeout=12)
    if result.returncode:
        raise Unavailable('Codex queue failed')
    return 'queue'
