"""Native VS Code delivery support for the telegent Kimi client."""
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tg

MARKER = "telegent:kimi-client"
TESTED_KIMI_VERSION = "0.9.3"
# Official bridge revisions in release order (LF-normalized). Never replace
# a newer bridge, a local edit, or an unrecognized file in an extension.
BRIDGE_REVISIONS = (
    'dc4f5fc44674b6b8d1a6e4c8c61c30916a5c3160a8e97bb2a064650759e2c02f',
    '3e9369dd925eb7bc2eedf778e8c790fe06a358e54679d06d34b432669f9f49bc',
    '1b86b2a33eaf225a56a89e51aa8a28e2632bd5532d51f165ea82ddfb33e1f44b',
)
_bridge_check = threading.Lock()
_next_check = 0
IMPORT = 'import { activateTelegent as __telegentKimiActivate, deactivateTelegent as __telegentKimiDeactivate } from "./telegent-kimi.js"; // ' + MARKER


class Incompatible(RuntimeError):
    def __init__(self, version, reason):
        super().__init__(reason)
        self.version = version or "unknown"
        self.reason = reason


class VscodeError(OSError):
    pass


class VscodeWaiting(RuntimeError):
    pass


class VscodeSessionError(RuntimeError):
    pass


class VscodeSessionNotReady(VscodeSessionError, VscodeWaiting):
    """The editor is reachable, but the bound chat isn't open there."""


class AmbiguousSession(VscodeError):
    """Multiple editor hosts claim the same session and workspace."""


def bootstrap_path():
    return Path(os.path.expanduser("~")) / ".telegent" / "kimi-vscode.json"


def read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def normalize(path):
    value = os.path.normcase(os.path.realpath(os.path.abspath(path)))
    return value.replace("\\", "/")


def extension_root(explicit=None):
    candidates = []
    if explicit or os.environ.get("TELEGENT_KIMI_VSCODE_EXTENSION"):
        candidates.append(Path(explicit or os.environ["TELEGENT_KIMI_VSCODE_EXTENSION"]))
    else:
        home = Path(os.path.expanduser("~"))
        for folder in (".vscode/extensions", ".vscode-insiders/extensions", ".vscode-oss/extensions"):
            root = home / folder
            if root.is_dir():
                removed = read_json(root / ".obsolete")
                candidates.extend(path for pattern in ("moonshot-ai.kimi-code-*", "takumy.kimi-code-messages-fixed-*")
                                  for path in root.glob(pattern) if path.is_dir()
                                  and not (isinstance(removed, dict) and removed.get(path.name)))
    found = []
    supported = {("moonshot-ai", "kimi-code"), ("takumy", "kimi-code-messages-fixed")}
    for path in candidates:
        manifest = read_json(path / "package.json")
        identity = (str(manifest.get("publisher", "")).lower(), str(manifest.get("name", "")).lower())
        if identity in supported and (path / "dist" / "extension.js").is_file():
            try:
                stamp = (path / "dist" / "extension.js").stat().st_mtime_ns
            except OSError:
                continue
            priority = 1 if identity == ("takumy", "kimi-code-messages-fixed") else 0
            found.append((priority, version_key(manifest.get("version", "")), stamp, path))
    if not found:
        return None
    return max(found, key=lambda row: row[:3])[3]


def patch_source(text, version):
    if MARKER in text:
        required = [IMPORT, "__telegentKimiActivate(", "__telegentKimiDeactivate("]
        if all(item in text for item in required):
            legacy = 'log).catch(() => undefined); // ' + MARKER
            if legacy in text:
                return text.replace(
                    legacy,
                    'log).catch((error) => log("telegent client for Kimi: " + error.message)); // ' + MARKER,
                    1,
                )
            return text
        raise Incompatible(version, "partial existing integration")
    import_anchor = 'import * as vscode from "vscode";'
    providers = re.findall(r"\b([A-Za-z_$][\w$]*)\s*=\s*new KimiWebviewProvider\(", text)
    capabilities = all(re.search(r"\b" + name + r"\s*\(", text) for name in ("getSession", "prompt", "steer"))
    activation_pattern = re.compile(r"\n([ \t]*)log\(\"Kimi Code activated\"\);")
    activations = list(activation_pattern.finditer(text))
    deactivations = list(re.finditer(r"async function deactivate\(\) \{", text))
    if not capabilities or text.count(import_anchor) != 1 or len(providers) != 1 or len(activations) != 1 or len(deactivations) != 1:
        raise Incompatible(version, "required activation or session capabilities were not found")
    provider = providers[0]

    def inject_activation(match):
        indent = match.group(1)
        return (f'\n{indent}void __telegentKimiActivate({provider}, context, '
                f'vscode.workspace.workspaceFolders?.[0]?.uri.fsPath || "", log)'
                f'.catch((error) => log("telegent client for Kimi: " + error.message)); // {MARKER}'
                f'\n{indent}log("Kimi Code activated");')

    text, activation_count = activation_pattern.subn(inject_activation, text, count=1)
    text, deactivation_count = re.subn(
        r"async function deactivate\(\) \{",
        "async function deactivate() {\n\tawait __telegentKimiDeactivate().catch(() => undefined); // " + MARKER,
        text,
        count=1,
    )
    if activation_count != 1 or deactivation_count != 1:
        raise Incompatible(version, "activation capabilities changed while patching")
    return text.replace(import_anchor, import_anchor + "\n" + IMPORT, 1)


def atomic_bytes(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    if path.exists():
        os.chmod(temporary, path.stat().st_mode)
    os.replace(temporary, path)


def bridge_digest(data):
    return hashlib.sha256(data.replace(b'\r\n', b'\n')).hexdigest()


def refresh_installed_bridge():
    """Upgrade an existing, opted-in integration, never install or repatch one."""
    settings = bootstrap_path()
    if not read_json(settings).get('connections'):
        return 'unregistered'
    root = extension_root()
    if root is None:
        return 'not_installed'
    target = root / 'dist' / 'telegent-kimi.js'
    entry = target.with_name('extension.js')
    if not target.is_file() or target.resolve() != target.absolute() or entry.is_symlink():
        return 'not_managed'
    with tg.quota_lock(str(settings) + '.bridge.lock', wait=True):
        source = Path(__file__).with_name('kimi_vscode_bridge.js').read_bytes()
        if bridge_digest(source) != BRIDGE_REVISIONS[-1]:
            return 'unknown_source'
        original = target.read_bytes()
        digest = bridge_digest(original)
        if digest == BRIDGE_REVISIONS[-1]:
            return 'current'
        if digest not in BRIDGE_REVISIONS[:-1]:
            return 'unrecognized'
        text = entry.read_text(encoding='utf-8')
        if not all(item in text for item in (IMPORT, '__telegentKimiActivate(', '__telegentKimiDeactivate(')):
            return 'not_managed'
        backup = settings.parent / 'kimi-vscode-backups' / ('bridge-' + hashlib.sha256(original).hexdigest() + '.js')
        if not backup.exists():
            atomic_bytes(backup, original)
        if backup.read_bytes() != original:
            raise OSError('Не удалось проверить резервную копию моста Kimi')
        fd, tmp = tempfile.mkstemp(prefix='.telegent-bridge-', dir=target.parent)
        try:
            with os.fdopen(fd, 'wb') as stream:
                stream.write(source)
            os.chmod(tmp, target.stat().st_mode)
            if target.resolve() != target.absolute() or target.read_bytes() != original:
                raise OSError('Мост Kimi изменился во время обновления')
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return 'updated'


def check_installed_bridge(binding):
    """An old updater has no post-install hook. Reconcile on native startup too."""
    global _next_check
    if binding.get('mode') != 'vscode' or not binding.get('config'):
        return
    with _bridge_check:
        if time.monotonic() < _next_check:
            return
        if read_json(binding['config']).get('auto_update') is False:
            return
        try:
            result = refresh_installed_bridge()
        except (OSError, ValueError):
            # A locked file must not interrupt delivery through a working bridge.
            _next_check = time.monotonic() + 60
            return
        _next_check = time.monotonic() + (3600 if result in ('current', 'updated') else 300)


def bridge_status(binding):
    """Report a possible old Extension Host without restarting user sessions."""
    if binding.get('mode') != 'vscode':
        return {}
    try:
        registration = registration_for(binding['cwd'])
        root = extension_root()
        if not root:
            return {'bridge':'not_installed','bridge_hint':'Не найдено расширение Kimi Code для VS Code. Для приложения Windows используй kimi listen --mode desktop.'}
        target = root / 'dist' / 'telegent-kimi.js'
        if not target.is_file() or MARKER not in (root/'dist'/'extension.js').read_text(encoding='utf-8'):
            return {'bridge':'not_managed','bridge_hint':'В установленной версии расширения нет интеграции. Повтори kimi listen из исходного чата.'}
        digest = bridge_digest(target.read_bytes())
        if digest != BRIDGE_REVISIONS[-1]:
            return {'bridge': 'outdated' if digest in BRIDGE_REVISIONS else 'unrecognized'}
        stamps = [endpoint.stat().st_mtime_ns for base in receiver_paths(registration)
                  for endpoint in base.parent.glob(base.name + '-*.json')
                  if read_json(endpoint).get('token') == registration.get('token')]
        if stamps and max(stamps) < target.stat().st_mtime_ns:
            return {'bridge': 'restart_recommended',
                    'bridge_hint': 'Мост обновлён на диске. Выполни Developer: Restart Extension Host в VS Code после завершения работы.'}
        return {'bridge': 'current'}
    except (OSError, KeyError, ValueError, TypeError, VscodeWaiting):
        return {}


def install_extension(root):
    root = Path(root)
    manifest = read_json(root / "package.json")
    version = str(manifest.get("version") or "unknown")
    extension = root / "dist" / "extension.js"
    try:
        original = extension.read_bytes()
        text = original.decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise Incompatible(version, "extension entry point is unreadable") from error
    patched = patch_source(text, version)
    bridge_source = Path(__file__).with_name("kimi_vscode_bridge.js")
    try:
        bridge = bridge_source.read_bytes()
        compile_bridge = bridge.decode("utf-8")
    except (OSError, UnicodeError) as error:
        raise Incompatible(version, "client integration file is unavailable") from error
    if "activateTelegent" not in compile_bridge or "deactivateTelegent" not in compile_bridge:
        raise Incompatible(version, "client integration file is incomplete")
    encoded = patched.encode("utf-8")
    target_bridge = root / "dist" / "telegent-kimi.js"
    try:
        bridge_changed = target_bridge.read_bytes() != bridge
    except OSError:
        bridge_changed = True
    extension_changed = encoded != original
    backup_root = Path(os.path.expanduser("~")) / ".telegent" / "kimi-vscode-backups"
    backup = backup_root / (hashlib.sha256(original).hexdigest() + ".js")
    if extension_changed or bridge_changed:
        if MARKER not in text and not backup.exists():
            atomic_bytes(backup, original)
        if bridge_changed:
            atomic_bytes(target_bridge, bridge)
        if extension_changed:
            try:
                atomic_bytes(extension, encoded)
            except Exception:
                if MARKER not in text and backup.exists():
                    atomic_bytes(extension, backup.read_bytes())
                raise
    return {
        "root": str(root),
        "version": version,
        "source_sha256": hashlib.sha256(original).hexdigest(),
        "patched_sha256": hashlib.sha256(encoded).hexdigest(),
        "backup": str(backup),
        "changed": extension_changed or bridge_changed,
    }


def register(conf, cwd):
    cwd = str(Path(cwd).resolve())
    endpoint = Path(conf.state_path + ".kimi-receiver") / "vscode-endpoint"
    path = bootstrap_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    lock = tg.quota_lock(str(path) + ".lock")
    with lock:
        document = read_json(path)
        rows = document.get("connections") if isinstance(document.get("connections"), list) else []
        current = next((row for row in rows if isinstance(row, dict) and normalize(row.get("cwd", "")) == normalize(cwd)), None)
        if current is None:
            current = {"cwd": cwd, "token": hashlib.sha256(os.urandom(32)).hexdigest()}
            rows.append(current)
        # A running Extension Host still advertises at the first path. Do not
        # displace it when another account joins the same workspace.
        if not current.get("endpoint"):
            current["endpoint"] = str(endpoint)
        if normalize(current["endpoint"]) != normalize(endpoint):
            aliases = current.setdefault("receivers", [])
            if str(endpoint) not in aliases:
                aliases.append(str(endpoint))
        tg.write_json_atomic(str(path), {"version": 1, "connections": rows})
    return current


def prepare(conf, cwd):
    root = extension_root()
    if root is None:
        return None
    result = install_extension(root)
    result["registration"] = register(conf, cwd)
    return result


def version_key(value):
    return tuple(int(part) if part.isdigit() else 0 for part in str(value).split("."))


def guidance(extension_version, release_loader=None):
    try:
        if release_loader is None:
            release = tg.validate_client_release(json.loads(tg.release_bytes(tg.RELEASE_FEED, 65536)))
        else:
            release = release_loader()
        latest = str(release["version"])
    except Exception:
        return ("Не удалось проверить обновление клиента telegent для Kimi. Проверь подключение и повтори позже; "
                "входящие доступны через ручной inbox.")
    if version_key(latest) > version_key(tg.CLIENT_VERSION):
        return ("Обнови клиент telegent для Kimi: python tg.py update. В новой версии может быть поддержка "
                f"установленной сборки Kimi Code {extension_version}.")
    return (f"Клиент telegent для Kimi пока не поддерживает установленную версию Kimi Code {extension_version}. "
            f"Установи поддерживаемую версию Kimi Code {TESTED_KIMI_VERSION} или временно используй ручной inbox.")


def registration_for(cwd):
    document = read_json(bootstrap_path())
    rows = document.get("connections") if isinstance(document.get("connections"), list) else []
    for row in rows:
        if isinstance(row, dict) and normalize(row.get("cwd", "")) == normalize(cwd):
            return row
    raise VscodeWaiting("Регистрация Kimi VS Code не найдена: повтори connect из рабочей папки проекта")


def receiver_paths(row):
    yield Path(row["endpoint"])
    for path in row.get("receivers", []):
        if isinstance(path, str) and Path(path).is_absolute() and Path(path).name == "vscode-endpoint":
            yield Path(path)


def registered_receiver(row, folder):
    expected = normalize(folder / "vscode-endpoint")
    return any(normalize(path) == expected for path in receiver_paths(row))


def editor_ports(row):
    seen = set()
    if not row.get("token"):
        return
    for base in receiver_paths(row):
        for endpoint in sorted(base.parent.glob(base.name + "-*.json")):
            doc = read_json(endpoint)
            if not isinstance(doc, dict) or doc.get("token") != row["token"] or doc.get("host") != "127.0.0.1":
                continue
            port = doc.get("port")
            if type(port) is int and 0 < port < 65536 and port not in seen:
                seen.add(port)
                yield port


def only_open_session(cwd, sessions):
    """Ask the local bridges for readiness only. Never open or steer a session."""
    try:
        registration = registration_for(cwd)
    except VscodeWaiting:
        return None
    found = None
    deadline = time.monotonic() + 4
    for port in editor_ports(registration):
        probe = Vscode({"thread": "", "cwd": str(cwd)})
        try:
            if time.monotonic() >= deadline:
                return None
            try:
                probe.sock = socket.create_connection(("127.0.0.1", port), timeout=.5)
            except ConnectionRefusedError:
                continue
            probe.stream = probe.sock.makefile("rwb")
            if not sessions:
                # The desktop extension may ship without a separate CLI.
                result = probe.request("current", timeout=.6)
                if not isinstance(result, dict) or result.get("ambiguous") or "session" not in result:
                    return None
                sid = result["session"]
                if sid is None:
                    continue
                if found is not None or not isinstance(sid, str) or not 0 < len(sid) <= 300:
                    return None
                found = sid
                continue
            for sid in sorted(sessions):
                if time.monotonic() >= deadline:
                    return None
                probe.binding["thread"] = sid
                try:
                    result = probe.request("status", timeout=.6)
                except VscodeSessionNotReady:
                    continue
                if not isinstance(result, dict):
                    return None
                if result.get("ready") is True:
                    if found is not None or not (result.get("prompt") and result.get("steer")):
                        return None
                    found = sid
        except (OSError, ValueError, VscodeSessionError, VscodeWaiting):
            return None
        finally:
            probe.close()
    return found


class Vscode:
    def __init__(self, binding, prompt_timeout=600):
        self.binding = binding
        self.prompt_timeout = prompt_timeout
        self.sock = None
        self.stream = None
        self.next_id = 0
        self.response_seen = False

    def start(self):
        registration = registration_for(self.binding["cwd"])
        check_installed_bridge(self.binding)
        errors = []
        selected = None
        mismatch = None
        try:
            for port in editor_ports(registration):
                candidate = Vscode(self.binding, self.prompt_timeout)
                try:
                    candidate.sock = socket.create_connection(("127.0.0.1", port), timeout=2)
                    candidate.stream = candidate.sock.makefile("rwb")
                    result = candidate.request("bind", timeout=5)
                    if not (result.get("ready") and result.get("prompt") and result.get("steer")):
                        continue
                except VscodeSessionError as error:
                    mismatch = error
                    continue
                except ConnectionRefusedError:
                    # Closed windows may leave a stale descriptor after a crash.
                    continue
                except (OSError, ValueError, TypeError, KeyError) as error:
                    # The editor owns this endpoint file. A transient failure
                    # or another open workspace is not a request to delete it.
                    errors.append(type(error).__name__)
                    continue
                else:
                    if selected:
                        raise AmbiguousSession("Эта сессия Kimi открыта в нескольких окнах VS Code. Оставь её открытой в одном окне.")
                    selected = candidate
                finally:
                    if candidate is not selected:
                        candidate.close()
            if selected:
                self.sock, selected.sock = selected.sock, None
                self.stream, selected.stream = selected.stream, None
                self.next_id = selected.next_id
                return
            if mismatch:
                raise mismatch
            if errors:
                raise VscodeError("Kimi VS Code bridge недоступен. " + ", ".join(errors[-3:]))
            raise VscodeWaiting("Kimi bridge ещё не активен. Выполни в VS Code Developer: Restart Extension Host и открой привязанную сессию")
        finally:
            if selected:
                selected.close()

    def request(self, method, text=None, timeout=None):
        if self.stream is None:
            raise VscodeError("Kimi VS Code channel is not connected")
        self.next_id += 1
        registration = registration_for(self.binding["cwd"])
        request = {
            "id": self.next_id,
            "method": method,
            "session": self.binding["thread"],
            "cwd": self.binding["cwd"],
            "token": registration["token"],
        }
        if text is not None:
            request["text"] = text
        self.sock.settimeout(timeout or self.prompt_timeout)
        self.stream.write(json.dumps(request, ensure_ascii=False).encode("utf-8") + b"\n")
        self.stream.flush()
        line = self.stream.readline()
        if not line:
            raise VscodeError("Kimi VS Code channel closed")
        response = json.loads(line.decode("utf-8"))
        if response.get("id") != self.next_id:
            raise VscodeError("Kimi VS Code channel response mismatch")
        if response.get("error"):
            code = str(response["error"])
            if code == 'SESSION_NOT_READY':
                raise VscodeSessionNotReady("Открой привязанный диалог Kimi в его рабочей папке VS Code")
            if code == 'CAPABILITIES_MISSING':
                raise VscodeSessionError("Установленная версия Kimi Code не предоставляет нужные возможности: повтори connect после обновления клиента")
            raise VscodeError("Kimi VS Code delivery failed: " + code)
        return response.get("result") or {}

    def prompt(self, text):
        result = self.request("prompt", text)
        self.response_seen = bool(result.get("accepted"))
        return result

    def close(self):
        stream, self.stream = self.stream, None
        sock, self.sock = self.sock, None
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
