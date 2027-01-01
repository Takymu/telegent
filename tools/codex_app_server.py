"""JSON-RPC over the local App Server control socket, using Codex's own proxy."""
import base64
import contextlib
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess


MAX_MESSAGE = 8 * 1024 * 1024
WEBSOCKET_GUID = b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


class AppServerError(RuntimeError):
    pass


class ClosedProxy(AppServerError):
    """Local proxy exited before sending any bytes of the handshake."""


class Client:
    def __init__(self, stream_in, stream_out):
        self.stream_in, self.stream_out = stream_in, stream_out
        self.request_id = 0
        key = base64.b64encode(os.urandom(16))
        self.write(b'GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\n'
                   b'Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: '
                   + key + b'\r\n\r\n')
        line = stream_out.readline(8192)
        if not line:
            raise ClosedProxy('App Server proxy closed before handshake')
        status = line.split()
        if status[:2] != [b'HTTP/1.1', b'101']:
            raise AppServerError('App Server control socket refused WebSocket')
        headers = {}
        for _ in range(32):
            line = stream_out.readline(8192)
            if line == b'\r\n':
                break
            name, sep, value = line.partition(b':')
            if not sep or not line.endswith(b'\r\n'):
                raise AppServerError('Invalid App Server handshake')
            headers[name.lower()] = value.strip()
        else:
            raise AppServerError('App Server handshake is too large')
        expected = base64.b64encode(hashlib.sha1(key + WEBSOCKET_GUID).digest())
        if headers.get(b'sec-websocket-accept') != expected:
            raise AppServerError('Invalid App Server handshake key')
        self.request('initialize', {'clientInfo': {'name': 'telegent', 'version': '1'}})
        self.send({'method': 'initialized', 'params': {}})

    def write(self, data):
        self.stream_in.write(data)
        self.stream_in.flush()

    def read(self, length):
        data = self.stream_out.read(length)
        if len(data) != length:
            raise AppServerError('App Server disconnected')
        return data

    def frame(self, opcode, data):
        size = len(data)
        header = bytes([0x80 | opcode])
        if size < 126:
            header += bytes([0x80 | size])
        elif size <= 65535:
            header += b'\xfe' + struct.pack('!H', size)
        else:
            header += b'\xff' + struct.pack('!Q', size)
        mask = os.urandom(4)
        self.write(header + mask + bytes(value ^ mask[i % 4] for i, value in enumerate(data)))

    def send(self, message):
        self.frame(1, json.dumps(message, ensure_ascii=False).encode('utf-8'))

    def receive(self):
        message = bytearray()
        continuation = False
        while True:
            first, second = self.read(2)
            opcode, final = first & 15, bool(first & 0x80)
            if first & 0x70 or second & 0x80:
                raise AppServerError('Invalid App Server WebSocket frame')
            size = second & 127
            if size == 126:
                size = struct.unpack('!H', self.read(2))[0]
            elif size == 127:
                size = struct.unpack('!Q', self.read(8))[0]
            if size > MAX_MESSAGE - len(message) or opcode >= 8 and (not final or size > 125):
                raise AppServerError('Invalid App Server WebSocket frame size')
            data = self.read(size)
            if opcode == 8:
                raise AppServerError('App Server closed the control socket')
            if opcode == 9:
                self.frame(10, data)
                continue
            if opcode == 10:
                continue
            if opcode != (0 if continuation else 1):
                raise AppServerError('Unexpected App Server WebSocket frame')
            message.extend(data)
            if final:
                return json.loads(message.decode('utf-8'))
            continuation = True

    def request(self, method, params):
        self.request_id += 1
        self.send({'id': self.request_id, 'method': method, 'params': params})
        while True:
            message = self.receive()
            # Requests initiated by the server, including approval, belong to the native client.
            if 'method' in message or message.get('id') != self.request_id:
                continue
            if not isinstance(message.get('result'), dict):
                raise AppServerError('App Server RPC rejected: ' + method)
            return message['result']


def registered_vscode_cli(root):
    try:
        extensions = json.loads((Path(root)/'extensions.json').read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return None
    matches = []
    for extension in extensions if isinstance(extensions, list) else ():
        if not isinstance(extension, dict) or not isinstance(extension.get('identifier'), dict):
            continue
        if extension['identifier'].get('id') != 'openai.chatgpt':
            continue
        name = extension.get('relativeLocation')
        if isinstance(name, str) and name.lower().startswith('openai.chatgpt-') and Path(name).name == name:
            path = Path(root)/name/'bin/windows-x86_64/codex.exe'
            if path.is_file():
                matches.append(str(path))
    return matches[0] if len(matches) == 1 else None


@contextlib.contextmanager
def connect(config):
    socket_path = Path(config.get('codex_app_server_socket') or '').expanduser()
    if not socket_path.is_absolute() or socket_path.anchor.startswith('\\\\') or not socket_path.exists():
        raise AppServerError('Configure an existing private local Codex App Server socket')
    root = config.get('codex_vscode_extensions_dir')
    cli = (registered_vscode_cli(root) if root else None) or config.get('codex_app_server_cli')
    if not cli or not Path(cli).is_absolute() or not Path(cli).is_file():
        raise AppServerError('Configure the absolute path to the native Codex CLI')
    if os.name == 'nt' and Path(cli).suffix.lower() != '.exe':
        raise AppServerError('Codex App Server proxy requires the native codex.exe')
    with subprocess.Popen([cli, 'app-server', 'proxy', '--sock', str(socket_path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0) as proxy:
        try:
            yield Client(proxy.stdin, proxy.stdout)
        finally:
            proxy.terminate()
