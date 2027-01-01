"""Direct delivery to an explicitly bound Codex session.
Use the IDE owner or a configured private App Server socket. Unknown outcomes are held.
"""
import json, os, re, struct, subprocess, sys, time, uuid
from pathlib import Path
from contextlib import contextmanager, ExitStack

import codex_app_server


def write_receipt(path, receipt):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.' + str(os.getpid()) + '.tmp')
    tmp.write_text(json.dumps(receipt), encoding='utf-8')
    os.replace(tmp, path)


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


class RpcError(RuntimeError):
    pass


class Owner:
    def __init__(self, stream):
        self.stream = stream
        self.client = 'initializing-client'
        self.client = self.request('initialize', {'clientType': 'telegent-notifier'})['result']['clientId']

    def request(self, method, params, version=0, target=None):
        rid = str(uuid.uuid4())
        packet = {'type': 'request', 'requestId': rid, 'sourceClientId': self.client,
                  'version': version, 'method': method, 'params': params, 'timeoutMs': 20000}
        if target:
            packet['targetClientId'] = target
        raw = json.dumps(packet, ensure_ascii=False).encode('utf-8')
        self.stream.write(struct.pack('<I', len(raw))+raw)
        while True:
            size = struct.unpack('<I', self.read(4))[0]
            if size > 64*1024*1024 or not size:
                raise RpcError('invalid IPC frame')
            response = json.loads(self.read(size))
            if response.get('requestId') == rid:
                if response.get('resultType') != 'success':
                    error = str(response.get('error', ''))
                    # Never expose arbitrary app/server output in logs.
                    if ('SteerTurnInactiveError' in error or 'NoActiveTurn' in error
                            or error == 'no active turn to steer'
                            or re.search(r'Cannot steer conversation \S+ because its active turn already ended', error)
                            or re.search(r'Conversation \S+ is not being streamed\.', error)):
                        raise RpcError('inactive')
                    if error in ('no-client-found', 'client-disconnected', 'request-timeout'):
                        raise RpcError(error)
                    raise RpcError('submission-error')
                return response
            if response.get('type') == 'client-discovery-request':
                raw = json.dumps({'type': 'client-discovery-response',
                                  'requestId': response['requestId'], 'response': {'canHandle': False}}).encode()
                self.stream.write(struct.pack('<I', len(raw))+raw)

    def read(self, size):
        raw = bytearray()
        while len(raw) < size:
            chunk = self.stream.read(size-len(raw))
            if not chunk:
                raise RpcError('IPC disconnected')
            raw.extend(chunk)
        return bytes(raw)


def dispatch_record(binding, path):
    receipt = json.loads(path.read_text()) if path.exists() else {}
    if receipt and receipt.get('thread') != binding['thread']:
        raise RpcError('receipt thread mismatch')
    if receipt.get('status') == 'submitting':
        raise RpcError('submission outcome unknown; inspect before replay')
    return receipt


def dispatch(owner, binding, notice, path):
    receipt = dispatch_record(binding, path)
    if receipt.get('status') == 'accepted':
        return receipt
    target = owner.request('thread-owner-discovery',
                           {'hostId': 'local', 'conversationId': binding['thread']}, 1)['handledByClientId']
    if receipt.get('status') != 'accepted':
        qid, text = notice['id'], notice['text']
        restore = {'id': qid, 'text': text, 'cwd': binding['cwd'], 'createdAt': int(time.time()*1000),
                   'context': {'prompt': text, 'addedFiles': [], 'fileAttachments': [],
                               'imageAttachments': [], 'ideContext': None, 'workspaceRoots': [binding['cwd']]}}
        receipt = {'thread': binding['thread'], 'status': 'submitting', 'attempt_at': time.time()}
        write_receipt(path, receipt)
        receipt['mode'] = 'steer'
        try:
            response = owner.request('thread-follower-steer-turn',
                                     {'conversationId': binding['thread'], 'input': notice['input'],
                                      'restoreMessage': restore, 'clientUserMessageId': qid}, 1, target)
        except RpcError as error:
            if str(error) != 'inactive':
                if str(error) == 'no-client-found':
                    receipt['status'] = 'pending'
                    write_receipt(path, receipt)
                # A timeout/disconnect may follow a successful send: do not duplicate it.
                raise
            receipt['mode'] = 'start'
            context = {'inheritThreadSettings': True, 'restoreMessage': restore}
            response = owner.request('thread-follower-start-turn',
                                     {'conversationId': binding['thread'], 'turnStart': {
                                         'request': {'threadId': binding['thread'], 'input': notice['input'],
                                                     'clientUserMessageId': qid},
                                         'context': context}}, 2, target)
        result = response['result']['result']
        turn = result.get('turnId') or result.get('turn', {}).get('id')
        if not turn:
            raise RpcError('missing turn acknowledgement')
        receipt.update(status='accepted', turn_id=turn, accepted_at=time.time())
        write_receipt(path, receipt)
    return receipt


def app_server_thread(client, binding):
    thread = client.request('thread/read', {'threadId': binding['thread'], 'includeTurns': False})['thread']
    if (thread.get('id') != binding['thread'] or not thread.get('cwd')
            or Path(thread['cwd']).resolve() != Path(binding['cwd']).resolve()):
        raise RpcError('App Server thread or workspace differs from the explicit binding')
    status = thread.get('status', {}).get('type')
    if status not in ('idle', 'active'):
        raise RpcError('Open the bound thread in the configured App Server first')
    return status


def dispatch_app_server(client, binding, notice, path):
    receipt = dispatch_record(binding, path)
    if receipt.get('status') == 'accepted':
        return receipt
    thread = binding['thread']
    params = {'threadId': thread, 'input': notice['input']}
    if app_server_thread(client, binding) == 'active':
        response = client.request('thread/turns/list', {
            'threadId': thread, 'limit': 1, 'sortDirection': 'desc', 'itemsView': 'notLoaded'})
        turns = response.get('data', [])
        if not turns or turns[0].get('status') != 'inProgress' or not turns[0].get('id'):
            raise RpcError('App Server active turn is not available yet')
        mode = 'steer'
        params['expectedTurnId'] = turns[0]['id']
    else:
        mode = 'start'
    receipt = {'thread': thread, 'status': 'submitting', 'attempt_at': time.time(),
               'mode': mode, 'transport': 'app_server'}
    write_receipt(path, receipt)
    result = client.request('turn/' + mode, params)
    turn = result.get('turnId') if mode == 'steer' else result.get('turn', {}).get('id')
    if not turn or mode == 'steer' and turn != params['expectedTurnId']:
        raise RpcError('App Server did not acknowledge the expected turn')
    receipt.update(status='accepted', turn_id=turn, accepted_at=time.time())
    write_receipt(path, receipt)
    return receipt


def open_owner_pipe():
    try:
        if os.name == 'nt':
            return open(r'\\.\pipe\codex-ipc', 'r+b', buffering=0)
    except FileNotFoundError:
        return None


def has_loaded_thread(client, thread):
    cursor = None
    seen = set()
    while True:
        page = client.request('thread/loaded/list', {'limit': 100, 'cursor': cursor})
        if not isinstance(page.get('data'), list):
            raise RpcError('Invalid App Server loaded-thread response')
        if thread in page['data']:
            return True
        cursor = page.get('nextCursor')
        if not cursor:
            return False
        if cursor in seen:
            raise RpcError('Invalid App Server loaded-thread cursor')
        seen.add(cursor)


@contextmanager
def vscode_owner(config, binding):
    directory = Path(config['codex_vscode_bridge_dir'])
    if not directory.is_absolute() or directory.anchor.startswith('\\\\') or not directory.is_dir():
        raise RpcError('Configure an existing private local VS Code bridge directory')
    with ExitStack() as owner:
        selected = None
        for marker in directory.glob('tg-*.ready'):
            if not re.fullmatch(r'tg-[0-9a-f]{16}\.ready', marker.name):
                continue
            endpoint = dict(config, codex_app_server_socket=str(marker.with_suffix('.sock')))
            try:
                with ExitStack() as candidate:
                    try:
                        client = candidate.enter_context(codex_app_server.connect(endpoint))
                    except codex_app_server.ClosedProxy:
                        # A .ready marker can outlive the proxy. This endpoint
                        # never established a connection or received a request.
                        # Still inspect every live window for duplicate owners.
                        continue
                    if has_loaded_thread(client, binding['thread']):
                        if selected is not None:
                            raise RpcError('The bound conversation is open in multiple VS Code windows')
                        selected = client
                        owner.enter_context(candidate.pop_all())
            except (OSError, codex_app_server.AppServerError):
                if marker.exists():
                    raise
        if selected is None:
            raise RpcError('Open the bound conversation in a bridged VS Code window')
        app_server_thread(selected, binding)
        yield selected


@contextmanager
def transport(binding):
    config = load_json(binding['config']) if binding.get('config') else {}
    if config.get('codex_vscode_bridge_dir'):
        with vscode_owner(config, binding) as client:
            yield 'app_server', client
        return
    pipe = open_owner_pipe()
    if pipe is not None:
        with pipe:
            yield 'owner_ipc', Owner(pipe)
        return
    if not config.get('codex_app_server_socket'):
        raise RpcError('No IDE owner socket or configured Codex App Server socket')
    with codex_app_server.connect(config) as client:
        yield 'app_server', client


def deliver(binding, text, qid, path):
    receipt = dispatch_record(binding, path)
    if receipt.get('status') == 'accepted':
        return receipt
    # Isolate blocking Windows pipe I/O. A timeout leaves a durable ambiguous receipt.
    result = subprocess.run([sys.executable, '-X', 'utf8', str(Path(__file__).resolve())],
                            input=json.dumps({'binding': binding, 'notice': {'id': qid, 'text': text,
                                'input': [{'type': 'text', 'text': text, 'text_elements': []}]}, 'path': str(path)}),
                            capture_output=True, text=True, encoding='utf-8', timeout=50,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if result.returncode:
        raise RpcError('Owner delivery pending; inspect local receipt')
    return load_json(path)


def check_owner(binding):
    result = subprocess.run([sys.executable, '-X', 'utf8', str(Path(__file__).resolve())],
                            input=json.dumps({'binding': binding, 'probe': True}), capture_output=True,
                            text=True, encoding='utf-8', timeout=25,
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if result.returncode:
        raise RpcError('session owner unavailable')
    return result.stdout.strip()


if __name__ == '__main__':
    try:
        request = json.load(sys.stdin)
        with transport(request['binding']) as (kind, client):
            if request.get('probe'):
                if kind == 'app_server':
                    app_server_thread(client, request['binding'])
                else:
                    client.request('thread-owner-discovery', {'hostId': 'local',
                                   'conversationId': request['binding']['thread']}, 1)
                print(kind)
            else:
                submit = dispatch_app_server if kind == 'app_server' else dispatch
                submit(client, request['binding'], request['notice'], Path(request['path']))
    except Exception as error:
        print(type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
