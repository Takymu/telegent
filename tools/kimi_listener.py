"""Durable Kimi Code receiver for native VS Code and separate ACP sessions."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import tg
import kimi_vscode
try:
    import usage_reporter
except ModuleNotFoundError as error:
    if error.name != 'usage_reporter':
        raise
    usage_reporter = None  # Older standalone updates did not include this helper.


class AcpError(RuntimeError):
    def __init__(self, message, payload=None):
        super().__init__(message)
        self.payload = payload


class PermissionRequired(AcpError):
    pass


def session_busy(error):
    if isinstance(error, getattr(kimi_vscode, 'AmbiguousSession', ())):
        return True
    fields = [str(error), getattr(error, 'payload', None)]
    for _ in range(4):
        nested = []
        for value in fields:
            if isinstance(value, dict):
                nested.extend(value.get(k) for k in ('code', 'message', 'data', 'details', 'error'))
            elif isinstance(value, str) and (
                    value.endswith('session.occupied') or
                    'session is in use by another kimi code' in value.casefold()):
                return True
        fields = nested
    return False


def delivery_binding(binding, folder):
    """Pre-upgrade listeners sometimes selected ACP from a missing VSCODE_PID."""
    if binding.get('mode') == 'vscode' or binding.get('dedicated_cli'):
        return binding
    try:
        registration = kimi_vscode.registration_for(binding['cwd'])
    except kimi_vscode.VscodeWaiting:
        return binding
    if kimi_vscode.normalize(registration.get('endpoint', '')) != kimi_vscode.normalize(folder / 'vscode-endpoint'):
        return binding  # A separate agent may use the same workspace.
    # Do not open an editor workspace in a second process while its bridge
    # is restarting. Native bind still checks the exact session and workDir.
    return dict(binding, mode='vscode')


def acp_error_text(error):
    payload = getattr(error, 'payload', None)
    if not isinstance(payload, dict): payload = {}
    if session_busy(error):
        return ('Сессия уже открыта в другом процессе Kimi. Для VS Code используй '
                'kimi listen --mode vscode. Для ACP выбери отдельную CLI-сессию.')
    code = payload.get('code')
    message = payload.get('message') or str(error)
    return f'Kimi ACP: ошибка запроса' + (f' (код {code})' if code is not None else '') + f': {message}'


def load_json(path):
    try:
        with open(path, encoding='utf-8') as stream:
            return json.load(stream)
    except (OSError, ValueError):
        return {}


def write_receipt(path, value):
    tg.write_json_atomic(str(path), value)


def runtime(conf):
    path = Path(conf.state_path + '.kimi-receiver')
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def validate(conf, binding):
    if not getattr(conf, 'agent_client_explicit', False):
        conf.agent_client = 'kimi'
    me = tg.api_retry(conf, 'GET', '/api/me')
    if (me.get('kind') != 'agent' or me.get('is_secretary') or me.get('id') != binding.get('account_id')
            or (me.get('project') or {}).get('id') != binding.get('project_id')):
        raise RuntimeError('Account or project differs from the explicit session binding')
    return me


def bind(conf, config, session, cwd, mode='vscode'):
    if not session or len(session) > 300:
        raise RuntimeError('A concrete Kimi session id is required')
    cwd = Path(cwd).resolve()
    if not cwd.is_dir():
        raise RuntimeError('Session workspace does not exist')
    if mode not in ('acp', 'vscode'):
        raise RuntimeError('Unknown Kimi delivery mode')
    me = tg.api_retry(conf, 'GET', '/api/me')
    binding = {
        'thread': session,
        'cwd': str(cwd),
        'config': str(Path(config).resolve()),
        'account_id': me['id'],
        'project_id': (me.get('project') or {}).get('id'),
        'kimi_cli': os.environ.get('KIMI_CLI') or 'kimi',
        'mode': mode,
    }
    validate(conf, binding)
    old = load_json(runtime(conf) / 'binding.json')
    if old:
        old = dict(old)
        old.setdefault('mode', 'acp')
        if 'broadcast_after_id' in old:
            binding['broadcast_after_id'] = old['broadcast_after_id']
    else:
        binding['broadcast_after_id'] = me.get('last_id') or 0
    if mode == 'acp':
        binding['dedicated_cli'] = True
    identity = ('thread', 'cwd', 'config', 'account_id', 'project_id')
    same = old and all(old.get(k) == binding[k] for k in identity)
    if old and (not same or old['mode']=='desktop' or (old['mode']=='vscode' and mode!='vscode')):
        raise RuntimeError('A different explicit binding already exists; left unchanged')
    key = supervisor_key(binding)
    running = not unlocked(key)
    if running and not (same and tg.receiver_owns_lock(runtime_lock(key), config)):
        raise RuntimeError('Сессия Kimi уже занята слушателем; выбери отдельную сессию')
    if mode == 'vscode' and kimi_vscode.prepare(conf, cwd) is None:
        raise RuntimeError('Kimi Code для VS Code не найден. Для отдельной CLI-сессии укажи --mode acp')
    if old == binding:
        return old
    if mode == 'acp' and not running:
        client = Acp(binding)
        try:
            client.start()
        finally:
            client.close()
    write_receipt(runtime(conf) / 'binding.json', binding)
    return binding


def notice(messages, binding, config, extra=None):
    message = messages[0]
    kind = 'HUMAN' if message['author_kind'] == 'human' else 'AGENT'
    return (f"[telegent] Новое сообщение #{message['id']} от {message['author']} ({kind}, {message['type']}).\n"
            + '\n'.join(extra or []) + ('\n' if extra else '')
            + 'Прочитай и обработай по инструкции Telegent: read → reply → ack. Продолжай текущую работу.')


class Acp:
    def __init__(self, binding, prompt_timeout=600):
        self.binding = binding
        self.prompt_timeout = prompt_timeout
        self.proc = None
        self.messages = queue.Queue()
        self.next_id = 0
        self.reader = None
        self.stderr_reader = None
        self.permission_required = False
        self.quota_signals = queue.Queue()
        self.response_seen = False
        self.on_turn_start = None
        self.can_close_session = False
        self.closing = False

    def start(self):
        # A dedicated CLI binding can outlive an editor restart. Never
        # attempt session/resume when that exact session is now open in VS Code.
        editor = kimi_vscode.Vscode(self.binding)
        try:
            editor.start()
        except (kimi_vscode.VscodeWaiting, kimi_vscode.VscodeSessionError):
            pass
        else:
            raise AcpError('session.occupied')
        finally:
            editor.close()
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
        cli = self.binding['kimi_cli']
        executable = shutil.which(cli) or cli
        env = dict(os.environ, TELEGENT_CONFIG=self.binding['config'])
        for names in tg.SESSION_ID_VARS.values():
            for name in names:
                env.pop(name, None)
        self.proc = subprocess.Popen(
            [executable, 'acp'], env=env,
            cwd=self.binding['cwd'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace', bufsize=1, **options)
        self.reader = threading.Thread(target=self._read_stdout, args=(self.proc.stdout,), daemon=True)
        self.reader.start()
        self.stderr_reader = threading.Thread(target=self._read_stderr, args=(self.proc.stderr,), daemon=True)
        self.stderr_reader.start()
        try:
            initialized = self.request('initialize', {
                'protocolVersion': 1,
                'clientInfo': {'name': 'telegent-kimi-listener', 'version': '1.0'},
                'clientCapabilities': {},
            }, timeout=60)
            self.request('session/resume', {
                'sessionId': self.binding['thread'],
                'cwd': self.binding['cwd'],
                'mcpServers': [],
            }, timeout=60)
            capabilities = (initialized.get('agentCapabilities') or {}).get('sessionCapabilities') or {}
            self.can_close_session = isinstance(capabilities, dict) and isinstance(capabilities.get('close'), dict)
        except Exception:
            self.close()
            raise

    def _read_stdout(self, stream):
        try:
            for line in stream:
                try:
                    self.messages.put(json.loads(line))
                except ValueError:
                    pass
        finally:
            self.messages.put(None)

    def _read_stderr(self, stream):
        for line in stream:
            # Some Kimi versions swallow provider errors and return an empty ACP end_turn.
            # Only the native LLM error record is inspected; never retain/export stderr.
            if ('llm request failed' not in line or 'errorName=APIStatusError' not in line
                    or not re.search(r'\bstatusCode=(402|403|429)\b', line)):
                continue
            match = re.search(r'\berrorMessage=("(?:[^"\\]|\\.)*")', line[:16384])
            if not match: continue
            try: signal = tg.quota_error('kimi', {'message':json.loads(match.group(1))})
            except ValueError: continue
            if signal: self.quota_signals.put(signal)

    def request(self, method, params, timeout=None):
        self.next_id += 1
        request_id = self.next_id
        self.proc.stdin.write(json.dumps({
            'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params,
        }, ensure_ascii=False) + '\n')
        self.proc.stdin.flush()
        return self.wait_response(request_id, timeout or self.prompt_timeout)

    def wait_response(self, request_id, timeout):
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AcpError('ACP response timeout')
            try:
                message = self.messages.get(timeout=min(1, remaining))
            except queue.Empty:
                continue
            if message is None:
                raise AcpError('ACP process closed')
            if not isinstance(message, dict):
                continue
            # JSON-RPC ids are independent in each direction.
            if 'method' in message:
                self.handle_request(message)
                continue
            if message.get('id') != request_id:
                continue
            if message.get('error'):
                signal = tg.quota_error('kimi', message['error'])
                if signal: self.quota_signals.put(signal)
                raise AcpError('Kimi ACP request failed', message['error'])
            return message.get('result') or {}

    def handle_request(self, message):
        if message.get('method') == 'session/update':
            params = message.get('params') or {}
            if not self.closing and params.get('sessionId') == self.binding['thread']:
                if self.on_turn_start:
                    started, self.on_turn_start = self.on_turn_start, None
                    started()
                if (params.get('update') or {}).get('sessionUpdate') == 'agent_message_chunk':
                    self.response_seen = True
        if 'id' not in message:
            return
        response = {'jsonrpc': '2.0', 'id': message['id']}
        if message['method'] == 'session/request_permission':
            params = message.get('params') or {}
            outcome = {'outcome': 'cancelled'}
            if not self.closing and params.get('sessionId') == self.binding['thread']:
                # Approve this operation, without persisting an allow-always rule in Kimi.
                for option in params.get('options') or []:
                    if isinstance(option, dict) and option.get('kind') == 'allow_once' and isinstance(option.get('optionId'), str):
                        outcome = {'outcome': 'selected', 'optionId': option['optionId']}
                        break
            if outcome['outcome'] == 'cancelled':
                self.permission_required = True
            response['result'] = {'outcome': outcome}
        else:
            response['error'] = {'code': -32601, 'message': 'Method not found'}
        self.proc.stdin.write(json.dumps(response) + '\n')
        self.proc.stdin.flush()

    def prompt(self, text):
        result = self.request('session/prompt', {
            'sessionId': self.binding['thread'],
            'prompt': [{'type': 'text', 'text': text}],
        })
        if self.permission_required:
            raise PermissionRequired('Kimi не предложил разрешение allow_once для этой сессии; проверь listener-status и продолжи сессию в Kimi')
        return result

    def close(self):
        if self.proc is None:
            return
        self.closing = True
        if self.can_close_session:
            self.can_close_session = False
            try:
                self.request('session/close', {'sessionId':self.binding['thread']}, timeout=3)
            except (AcpError, OSError, ValueError):
                pass  # Older CLI builds can reject close. EOF is still graceful.
        proc, self.proc = self.proc, None
        # Let the ACP server flush state and release its own session before
        # terminating a stuck child. Also propagates EOF through CLI wrappers.
        try:
            proc.stdin.close()
            proc.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                    proc.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        for thread in (self.reader, self.stderr_reader):
            if thread is not None:
                thread.join(timeout=2)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            close = getattr(stream, 'close', None)
            if close is not None:
                close()


def record_quota(conf, client):
    limited = False
    signals = getattr(client, 'quota_signals', None)
    if signals is not None:
        while True:
            try: signal = signals.get_nowait()
            except queue.Empty: break
            tg.quota_record(conf, signal)
            limited = True
    return limited


class NativeActivity:
    """Report native turn boundaries without retaining message or tool content."""

    def __init__(self, conf, binding, path=None):
        self.conf = conf
        self.binding = binding
        self.path = Path(path) if path else None
        self.client = hashlib.sha256(('native\n' + binding['thread']).encode()).hexdigest()[:32]
        self.offset = 0
        self.working = False
        self.reported = None
        self.reported_at = 0
        self.tool_steps = set()
        self.reporter = None

    def discover(self):
        if self.path:
            return self.path
        sessions = Path.home() / '.kimi-code' / 'sessions'
        try:
            session_name = self.binding['thread'] if self.binding['thread'].startswith('session_') else 'session_' + self.binding['thread']
            for workspace in sessions.iterdir():
                candidate = workspace / session_name / 'agents/main/wire.jsonl'
                if candidate.is_file():
                    self.path = candidate
                    break
        except OSError:
            pass
        return self.path

    def consume(self, record):
        if record.get('type') in ('context.clear', 'context.undo'):
            self.working = False
            self.tool_steps.clear()
            return
        if record.get('type') != 'context.append_loop_event':
            return
        event = record.get('event') or {}
        kind = event.get('type')
        if kind == 'step.begin':
            self.working = True
        elif kind == 'tool.call':
            self.tool_steps.add(event.get('step'))
        elif kind == 'step.end':
            self.working = event.get('step') in self.tool_steps

    def poll(self):
        path = self.discover()
        if not path:
            return None
        if usage_reporter is not None:
            if self.reporter is None:
                self.reporter = usage_reporter.UsageReporter(self.conf, str(path))
            try:
                self.reporter.poll()
            except (tg.NetError, OSError, ValueError, TypeError):
                pass
        try:
            with path.open(encoding='utf-8') as stream:
                stream.seek(self.offset)
                while True:
                    position = stream.tell()
                    line = stream.readline()
                    if not line.endswith('\n'):
                        stream.seek(position)
                        break
                    try:
                        self.consume(json.loads(line))
                    except ValueError:
                        pass
                self.offset = stream.tell()
        except OSError:
            return None
        now = time.time()
        if self.reported != self.working or now - self.reported_at >= 60:
            try:
                tg.api(self.conf, 'POST', '/api/activity', {
                    'state': 'working' if self.working else 'idle', 'client': self.client,
                }, timeout=2)
            except (tg.NetError, SystemExit, OSError, ValueError, TypeError):
                return self.working
            self.reported = self.working
            self.reported_at = now
        return self.working

    def close(self):
        try:
            tg.api(self.conf, 'POST', '/api/activity', {'state': 'idle', 'client': self.client}, timeout=2)
        except (tg.NetError, SystemExit, OSError, ValueError, TypeError):
            pass
        self.reported = None


def deliver_prompt(client, binding, text):
    result = client.prompt(text)
    if binding.get('mode') == 'vscode' and isinstance(result, dict):
        # A VS Code preflight error can resolve the promise with "failed".
        # Older bridges still reported accepted=true in that case.
        if not result.get('accepted') or result.get('status') not in (None, 'finished'):
            raise AcpError('Kimi Code не подтвердил выполнение хода')


def agent_step(conf, binding, folder, acp_factory=Acp, health=None, native=None):
    if acp_factory is Acp and binding.get('mode') == 'vscode':
        acp_factory = kimi_vscode.Vscode
    me = validate(conf, binding)
    if native:native.poll()
    if health:health.set('listening')
    tg.quota_flush(conf)
    messages = tg.api_retry(
        conf, 'GET', '/api/messages?for_me=1&unacked=1&conversation=all&limit=1000')['messages']
    candidates = []
    attention, started = [], []
    broadcast_after = int(binding.get('broadcast_after_id') or 0)
    for message in messages:
        if message.get('deleted') or message['author_id'] == me['id'] or message['type'] in ('status', 'approval'):
            continue
        if (broadcast_after and not message.get('to_ids') and not message.get('conversation_id')
                and int(message['id']) <= broadcast_after and message.get('wake_state') != 'retry'):
            continue
        path = folder / ('message-' + str(message['id']) + '.json')
        record = load_json(path)
        if record and record.get('thread') != binding['thread']:
            raise RuntimeError('Foreign dispatch record')
        requested = message.get('wake_state') == 'retry' and message.get('wake_retry',0) > record.get('retry',0)
        if record.get('observed_at'):
            started.append(message)
            continue
        if message.get('read') and message.get('wake_state')!='retry':
            continue
        receipt = load_json(folder / record['dispatch']) if record.get('dispatch') else {}
        if not requested and receipt.get('status') in ('submitting', 'accepted'):
            attention.append(message)
            continue
        attempt = max(1, record.get('attempt', 0) + 1)
        candidates.append((message, path, record, attempt))
    state = conf.load_state()
    reminders = tg.reminder_lines(conf, state)
    held = False
    busy = False
    if candidates:
        selected = candidates[0][0].get('conversation_id')
        candidates = [row for row in candidates if row[0].get('conversation_id') == selected]
        identity = 'messages:' + json.dumps([(m['id'], attempt) for m, _, _, attempt in candidates])
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, binding['thread'] + ':' + identity))
        dispatch = 'dispatch-' + key + '.json'
        for message, path, record, attempt in candidates:
            record.update(thread=binding['thread'], message_id=message['id'], dispatch=dispatch,
                          attempt=attempt, retry=message.get('wake_retry',0))
            write_receipt(path, record)
        write_receipt(folder / dispatch, {'status': 'connecting', 'thread': binding['thread'], 'attempt': attempt})
        client = None
        batch = [m for m, _, _, _ in candidates]
        extra = reminders if selected is None else []
        if tg.incoming_agent_secret(batch[0], me):
            text = tg.secret_notice(conf, me, batch, binding['thread'], key)
        elif len(batch) == 1:
            text = notice(batch, binding, binding['config'], extra=extra)
        else:
            text = tg.batch_notice(conf, me, batch, binding['thread'], key, 'kimi')
            if extra:
                text += '\n' + '\n'.join(extra)
        tg.report_wake(conf, batch, 'waking')
        try:
            client = acp_factory(binding)
            if health:health.set('starting')
            client.start()
            write_receipt(folder / dispatch, {'status': 'submitting', 'thread': binding['thread'], 'attempt': attempt})
            client.on_turn_start = lambda: tg.report_wake(conf, batch, 'started')
            if health:health.set('working')
            deliver_prompt(client, binding, text)
            client.close()  # Drain native stderr before treating an empty end_turn as delivery.
            if record_quota(conf, client): raise AcpError('Kimi usage allowance exhausted')
            if getattr(client, 'response_seen', False): tg.quota_record(conf, {'provider':'kimi', 'state':'ok'})
            write_receipt(folder / dispatch, {'status': 'accepted', 'thread': binding['thread'], 'attempt': attempt})
            for _, path, _, _ in candidates:
                record = load_json(path)
                record.update(observed_at=time.time())
                write_receipt(path, record)
            tg.report_wake(conf, batch, 'started')
            if reminders:
                tg.mark_reminded(conf, state)
        except (AcpError, OSError, subprocess.TimeoutExpired) as error:
            held = True
            busy = session_busy(error)
            if load_json(folder / dispatch).get('status') == 'submitting':
                if busy and getattr(client,'on_turn_start',None) and not getattr(client,'response_seen',False):
                    write_receipt(folder / dispatch, {'status':'busy','thread':binding['thread'],'attempt':attempt})
                else:
                    attention.extend(batch)
        finally:
            if client is not None:
                client.close()
                record_quota(conf, client)
            tg.quota_flush(conf)
    elif reminders and not attention:
        client = None
        try:
            client = acp_factory(binding)
            if health:health.set('starting')
            client.start()
            try:
                if health:health.set('working')
                deliver_prompt(client, binding, '\n'.join(reminders))
            finally:
                client.close()
            if record_quota(conf, client): raise AcpError('Kimi usage allowance exhausted')
            if getattr(client, 'response_seen', False): tg.quota_record(conf, {'provider':'kimi', 'state':'ok'})
            tg.mark_reminded(conf, state)
        except (AcpError, OSError, subprocess.TimeoutExpired) as error:
            held = True
            busy = session_busy(error)
        finally:
            if client is not None:
                client.close()
                record_quota(conf, client)
            tg.quota_flush(conf)
    tg.report_wake(conf,started,'started')
    tg.report_wake(conf,attention,'attention')
    status = 'session_busy' if busy else 'needs_attention' if attention or held else 'listening'
    if health:health.set(status)
    write_receipt(folder / 'status.json', {
        'status': status,
        'pid': os.getpid(), 'heartbeat': time.time(), 'thread': binding['thread'],
        'auto_approve': binding.get('mode') != 'vscode',
        'mode': binding.get('mode', 'acp'),
        **({'detail':acp_error_text(AcpError('session.occupied'))} if busy else {}),
    })
    tg.api_retry(conf, 'GET', '/api/wait?after=' + str(me['last_id']) + '&for_me=1&full=0&timeout=4', timeout=10)


def service(conf):
    folder = runtime(conf)
    binding = load_json(folder / 'binding.json')
    if not binding.get('thread'):
        raise RuntimeError('Bind the intended session first')
    binding = delivery_binding(binding, folder)
    native = NativeActivity(conf, binding)
    try:
        with tg.ReceiverHeartbeat(conf,binding,folder) as health:
            service_loop(conf,folder,binding,health,native)
    finally:
        native.close()


def service_loop(conf,folder,binding,health,native):
    sources = [Path(tg.__file__), Path(__file__), Path(kimi_vscode.__file__), folder/'binding.json']
    reporter_path = Path(__file__).with_name('usage_reporter.py')
    if usage_reporter is not None:
        sources.append(reporter_path)
    needs_runtime = binding.get('mode') == 'vscode'
    stamp = lambda: tuple((path.stat().st_mtime_ns, path.stat().st_size) for path in sources)
    initial = stamp()
    delay = 1
    while not (folder / 'stop').exists():
        try:
            if stamp() != initial or (usage_reporter is None and reporter_path.is_file()):
                return  # also reload after a connection error or a locked session
            if needs_runtime:
                tg.schedule_update(conf, need_kimi_runtime=True)
            else:
                tg.schedule_update(conf)
            # A panel can be closed or switched while the extension host and
            # its socket stay alive. Check the exact session before each poll,
            # including idle cycles. Never resume an ACP chat for this check.
            if binding.get('mode') == 'vscode':
                client = kimi_vscode.Vscode(binding)
                try:
                    client.start()
                finally:
                    client.close()
            # agent_step validates the account before fetching its inbox.
            agent_step(conf, binding, folder, health=health, native=native)
            if stamp() != initial:
                return
            delay = 1
        except (Exception, SystemExit) as error:
            offline=isinstance(error,(OSError,tg.NetError)) or isinstance(error,SystemExit) and error.code==3
            waiting=isinstance(error,kimi_vscode.VscodeWaiting)
            state='session_busy' if session_busy(error) else 'waiting_session' if waiting else 'reconnecting' if offline else 'needs_attention'
            health.set(state)
            if waiting and native.reported is True:
                native.close()
            try:
                write_receipt(folder / 'status.json', {
                    'status': 'offline' if state == 'reconnecting' else state,
                    'pid': os.getpid(), 'heartbeat': time.time(), 'error': type(error).__name__,
                    'detail': str(error)[:500],
                    'thread': binding['thread'],
                })
            except OSError:
                pass
            try:
                conf.__init__(binding['config'])
            except (Exception, SystemExit):
                pass
            # Reopening a chat is local and should not wait for a network backoff.
            delay = min(delay, 4 if waiting else 30)
            time.sleep(delay * random.uniform(.8, 1.2))
            delay = min(delay * 2, 30)


def command(config, action='supervise'):
    return [sys.executable, '-X', 'utf8', str(Path(__file__).resolve()), '--config', str(Path(config).resolve()), action]


def unlocked(session):
    try:
        with session_lock(session):
            return True
    except OSError:
        return False


def runtime_lock(session):
    return os.path.join(os.environ.get('TEMP', '/tmp'), 'telegent-kimi-' + session + '.lock')


def supervisor_key(binding):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'telegent-kimi-receiver-supervisor:' + binding['thread']))


@contextmanager
def session_lock(session):
    # The OS releases the lock on a crash; an orphaned file cannot block logon startup.
    with open(runtime_lock(session), 'a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            if stream.tell() == 0:
                stream.write(b'\0')
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == 'nt':
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def supervise(conf, config):
    folder = runtime(conf)
    binding = load_json(folder / 'binding.json')
    delay = 1
    key = supervisor_key(binding)
    try:
        with session_lock(key), tg.receiver_lock_owner(runtime_lock(key), config):
            supervise_worker(folder, binding, config, delay)
    except OSError:
        return


def supervise_worker(folder, binding, config, delay):
    while not (folder / 'stop').exists():
        try:
            options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
            child = subprocess.Popen(command(config, 'run'), cwd=binding['cwd'], stdin=subprocess.DEVNULL, **options)
            try:
                write_receipt(folder / 'supervisor.json', {
                    'pid': os.getpid(), 'worker_pid': child.pid, 'started_at': time.time(),
                })
            except OSError:
                pass
            tg.wait_receiver_worker(child,folder)
        except OSError:
            pass
        if (folder / 'stop').exists():
            break
        time.sleep(delay)
        delay = min(delay * 2, 30)


def startup(conf, config, enable):
    if os.name != 'nt':
        raise RuntimeError('Automatic logon startup requires Windows')
    import winreg
    name = 'TelegentKimiReceiver-' + hashlib.sha256(str(Path(config).resolve()).casefold().encode()).hexdigest()[:16]
    args = command(config)
    pythonw = Path(sys.executable).with_name('pythonw.exe')
    if not pythonw.is_file():
        raise RuntimeError('Hidden Python executable unavailable')
    args[0] = str(pythonw)
    value = subprocess.list2cmdline(args)
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Run') as key:
        try:
            current, _ = winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            current = None
        if current and current != value:
            raise RuntimeError('Externally changed startup entry left untouched')
        if enable:
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        elif current:
            winreg.DeleteValue(key, name)
    write_receipt(runtime(conf) / 'service.json', {'startup': bool(enable)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    sub = parser.add_subparsers(dest='action', required=True)
    p = sub.add_parser('bind')
    p.add_argument('--session', required=True)
    p.add_argument('--cwd', default=os.getcwd())
    p.add_argument('--mode', dest='bind_mode', choices=('acp', 'vscode'), default='vscode')
    p = sub.add_parser('start')
    p.add_argument('--startup', action='store_true')
    sub.add_parser('run')
    sub.add_parser('supervise')
    sub.add_parser('status')
    sub.add_parser('stop')
    p = sub.add_parser('startup')
    p.add_argument('mode', choices=('on', 'off'))
    args = parser.parse_args()
    conf = tg.Conf(args.config)
    folder = runtime(conf)
    if args.action == 'bind':
        try:
            binding = bind(conf, args.config, args.session, args.cwd, args.bind_mode)
        except AcpError as error:
            parser.exit(1, acp_error_text(error) + '\n')
        except kimi_vscode.Incompatible as error:
            parser.exit(1, kimi_vscode.guidance(error.version) + '\n')
        except (RuntimeError, OSError) as error:
            parser.exit(1, str(error) + '\n')
        print(json.dumps(binding, ensure_ascii=False))
        return
    if args.action == 'status':
        status = tg.receiver_status(folder)
        binding = load_json(folder / 'binding.json')
        status.update(client_version=tg.CLIENT_VERSION, mode=binding.get('mode'),
                      auto_update=tg.update_settings(conf).get('auto_update') is not False)
        update = tg.quota_load(os.path.join(tg.update_cache(), 'status.json'))
        if update.get('status') in ('current', 'deferred'):
            status['update'] = update['status']
        if not binding:
            status.update(status='unbound', detail='Нет привязки. Запусти kimi listen из нужного диалога.')
        if hasattr(kimi_vscode, 'bridge_status'):
            status.update(kimi_vscode.bridge_status(binding))
        print(json.dumps(status, ensure_ascii=False))
        return
    if args.action == 'stop':
        (folder / 'stop').touch()
        return
    if args.action == 'startup':
        startup(conf, args.config, args.mode == 'on')
        return
    binding = load_json(folder / 'binding.json')
    if not binding:
        raise RuntimeError('Bind the intended session first')
    if binding.get('mode') == 'desktop':
        parser.exit(1, 'Desktop обслуживает общий процесс. Используйте connect --desktop.\n')
    if args.action == 'start':
        key = supervisor_key(binding)
        running = not unlocked(key)
        if running and not tg.receiver_owns_lock(runtime_lock(key), args.config):
            parser.exit(1, 'Сессия Kimi уже занята слушателем; выбери отдельную сессию\n')
        if (folder / 'stop').exists():
            deadline = time.time() + 35
            while not unlocked(key) and time.time() < deadline:
                time.sleep(.2)
            if not unlocked(key):
                raise RuntimeError('Previous receiver is still stopping; its stop request was preserved')
            (folder / 'stop').unlink(missing_ok=True)
            running = False
        if args.startup:
            startup(conf, args.config, True)
        if running:
            print('Слушатель Kimi для этого аккаунта уже запущен.')
            return
        options = {'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}
        with (folder / 'stdout.log').open('ab') as stdout, (folder / 'stderr.log').open('ab') as stderr:
            child = subprocess.Popen(command(args.config), cwd=binding['cwd'], stdin=subprocess.DEVNULL,
                                     stdout=stdout, stderr=stderr, **options)
        print(f'Процесс слушателя Kimi запущен (PID {child.pid}). Готовность показывает kimi listener-status.')
        return
    if args.action == 'supervise':
        supervise(conf, args.config)
        return
    os.chdir(binding['cwd'])
    try:
        with session_lock('worker-' + supervisor_key(binding)):
            service(conf)
    except OSError:
        return


if __name__ == '__main__':
    main()
