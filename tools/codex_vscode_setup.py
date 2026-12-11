"""Install the optional Windows VS Code transport selected in an invitation."""
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile


SETTING = 'chatgpt.cliExecutable'
EXE = 'Telegent.CodexBridge.exe'
TOKENS = re.compile(r'"(?:\\.|[^"\\])*"|//[^\r\n]*|/\*[\s\S]*?\*/|\s+|[{}\[\],:]|[^\s{}\[\],:"/]+|.', re.DOTALL)


def patch_settings(source, executable, managed):
    """Edit one top-level JSONC property, preserving original comments and formatting."""
    tokens = [m for m in TOKENS.finditer(source) if not m[0].isspace() and not m[0].startswith(('//', '/*'))]
    if not tokens:
        return source + '\n' + json.dumps({SETTING: str(executable)}, ensure_ascii=False, indent=2) + '\n'
    normalized = ' '.join(t[0] for i, t in enumerate(tokens)
                          if not (t[0] == ',' and i+1 < len(tokens) and tokens[i+1][0] in ('}', ']')))
    doc = json.loads(normalized)
    if not isinstance(doc, dict):
        raise ValueError('settings.json должен содержать объект')
    depth, locations = 0, []
    for i, t in enumerate(tokens):
        if depth == 1 and t[0].startswith('"') and tokens[i+1][0] == ':' and json.loads(t[0]) == SETTING:
            locations.append(tokens[i+2])
        depth += int(t[0] in ('{', '[')) - int(t[0] in ('}', ']'))
    encoded = json.dumps(str(executable), ensure_ascii=False)
    if locations:
        if len(locations) != 1:
            raise ValueError('в settings.json несколько значений ' + SETTING)
        current = doc[SETTING]
        if current == str(executable):
            return source
        if current not in (None, '') and not (isinstance(current, str) and
                Path(current).parent.parent == managed and Path(current).name == EXE and
                re.fullmatch(r'[0-9a-f]{16}', Path(current).parent.name)):
            raise ValueError('в VS Code уже выбран другой исполняемый файл Codex; его настройка сохранена')
        t = locations[0]
        return source[:t.start()] + encoded + source[t.end():]
    at = tokens[0].end()
    newline = '\r\n' if '\r\n' in source else '\n'
    return source[:at] + newline + '  "' + SETTING + '": ' + encoded + (',' if doc else '') + source[at:]


def private_directory(path):
    # Set the ACL at creation, never rewrite permissions on an existing directory.
    # Pass paths as data, including when a Windows account name contains quotes.
    script = """
$ErrorActionPreference = 'Stop'
$path = $env:TELEGENT_NEW_BRIDGE_DIRECTORY
$sid = [System.Security.Principal.WindowsIdentity]::GetCurrent().User
$acl = New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetAccessRuleProtection($true, $false)
$acl.SetOwner($sid)
$acl.AddAccessRule([System.Security.AccessControl.FileSystemAccessRule]::new(
    $sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow'))
[void][System.IO.Directory]::CreateDirectory($path, $acl)
$actual = Get-Acl -LiteralPath $path
if ($actual.GetOwner([System.Security.Principal.SecurityIdentifier]) -ne $sid -or
    !$actual.AreAccessRulesProtected -or
    @($actual.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]) |
        Where-Object { $_.AccessControlType -eq 'Allow' -and $_.IdentityReference -ne $sid }).Count) {
    throw 'Directory is not private'
}
"""
    powershell = Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    result = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-Command', script],
                            env=dict(os.environ, TELEGENT_NEW_BRIDGE_DIRECTORY=str(path)),
                            capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        raise OSError('не удалось подготовить закрытую папку моста ' + str(path))


def editor_paths():
    # The cache belongs to the running instance, including --user-data-dir and Insiders.
    # Avoid guessing the user's default settings when the active instance is ambiguous.
    cache = Path(os.environ.get('VSCODE_CODE_CACHE_PATH', ''))
    if not cache.is_absolute() or cache.parent.name.lower() != 'cacheddata':
        raise ValueError('не удалось определить настройки текущего экземпляра VS Code')
    settings = cache.parent.parent/'User/settings.json'
    # A stock installation does not require adding the bundled CLI to PATH.
    from codex_app_server import registered_vscode_cli
    extension_dir = os.environ.get('VSCODE_EXTENSIONS')
    if not extension_dir and os.environ.get('VSCODE_PORTABLE'):
        extension_dir = Path(os.environ['VSCODE_PORTABLE'])/'extensions'
    if not extension_dir:
        channel = {'code': '.vscode', 'code - insiders': '.vscode-insiders'}.get(cache.parent.parent.name.lower())
        if channel:
            extension_dir = Path.home()/channel/'extensions'
    if extension_dir:
        registered = registered_vscode_cli(extension_dir)
        if registered:
            return settings, Path(registered).resolve()
    cli = Path(shutil.which('codex.exe') or '')
    if cli.is_file() and len(cli.parents) >= 3 and cli.parents[1].name == 'bin':
        manifest = cli.parents[2]/'package.json'
        if manifest.is_file():
            ext = json.loads(manifest.read_text(encoding='utf-8'))
            if (ext.get('publisher'), ext.get('name')) == ('openai', 'chatgpt'):
                return settings, cli.resolve()
    raise ValueError('не найден штатный codex.exe запущенного расширения VS Code')


def atomic_bytes(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def prepare(config):
    import tg
    settings, native = editor_paths()
    machine = platform.machine().lower()
    if machine not in ('amd64', 'x86_64'):
        raise ValueError('нет сборки моста для ' + machine)
    source = Path(__file__).parent/'codex-vscode'/'win-x64'/EXE
    if not source.is_file():
        raise OSError('в этом клиенте нет сборки моста; используй полный актуальный клон Telegent')
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    local = Path(os.environ['LOCALAPPDATA'])
    # Independent Code installations can use different versions of the native CLI.
    profile = hashlib.sha256(os.path.normcase(str(settings.resolve())).encode()).hexdigest()[:10]
    root = local/'tg-cdx'
    private_directory(root)
    managed = root/profile
    endpoints = managed/'s'
    if len(os.fsencode(str(endpoints/'tg-0000000000000000.sock'))) > 103:
        raise ValueError('путь локального профиля слишком длинный для сокета Codex')
    with tg.quota_lock(root/'setup.lock', wait=30):
        managed.mkdir(exist_ok=True)
        private_directory(endpoints)
        exe = managed/digest[:16]/EXE
        before = settings.read_bytes() if settings.exists() else None
        bom = b'\xef\xbb\xbf' if before and before.startswith(b'\xef\xbb\xbf') else b''
        source_text = before.decode('utf-8-sig') if before else '{}\n'
        updated = patch_settings(source_text, exe, managed)
        exe.parent.mkdir(exist_ok=True)
        if not exe.exists():
            atomic_bytes(exe, data)
        elif hashlib.sha256(exe.read_bytes()).hexdigest() != digest:
            raise ValueError('установленная копия моста изменена')
        fields = {'codex_app_server_cli': str(native), 'codex_vscode_bridge_dir': str(endpoints),
                  'codex_vscode_extensions_dir': str(native.parents[3])}
        tg.write_json_atomic(exe.parent/'telegent-bridge.json', fields)
        if updated != source_text:
            settings.parent.mkdir(parents=True, exist_ok=True)
            if (settings.read_bytes() if settings.exists() else None) != before:
                raise ValueError('настройки VS Code изменились во время установки; повтори connect')
            atomic_bytes(settings, bom + updated.encode('utf-8'))
        saved = json.loads(config.read_text(encoding='utf-8-sig'))
        if any(saved.get(key) != value for key, value in fields.items()):
            tg.write_json_atomic(config, dict(saved, **fields))
