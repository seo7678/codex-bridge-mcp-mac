/bin/bash -s <<'INSTALL_CHATGPT_BRIDGE'
set -euo pipefail
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
unset CDPATH BASH_ENV PYTHONHOME PYTHONPATH BRIDGE_MCP_ALLOW_OPENDESIGN_GO BRIDGE_MCP_OPENDESIGN_KEY
unset BRIDGE_MCP_ALLOW_OPENCODE_GO BRIDGE_MCP_OPENCODE_GO_KEY
fail() { printf '설치 중단: %s\n' "$1" >&2; exit 1; }
[[ $(uname -s) == Darwin && $(uname -m) == arm64 && $EUID != 0 ]] || fail 'Apple Silicon 맥의 일반 사용자 터미널에서 실행하세요.'
[[ ${HOME:-} == /* && -d "$HOME/Library/Application Support" ]] || fail '사용자 홈 폴더를 확인하세요.'

app=''
for candidate in /Applications/ChatGPT.app "$HOME/Applications/ChatGPT.app" /Applications/Codex.app "$HOME/Applications/Codex.app"; do
  info="$candidate/Contents/Info.plist"
  [[ -f $info ]] || continue
  if [[ ${candidate##*/} != ChatGPT.app ]]; then
    name=$(plutil -extract CFBundleDisplayName raw -o - "$info" 2>/dev/null || plutil -extract CFBundleName raw -o - "$info" 2>/dev/null || :)
    [[ $name == ChatGPT ]] || continue
  fi
  identifier=$(plutil -extract CFBundleIdentifier raw -o - "$info" 2>/dev/null || :)
  schemes=$(plutil -extract CFBundleURLTypes json -o - "$info" 2>/dev/null || :)
  [[ $identifier == com.openai.* && $schemes == *'"codex"'* ]] || continue
  codesign --verify --strict -R='anchor apple generic' "$candidate" || fail 'ChatGPT 앱 서명을 확인할 수 없습니다.'
  app=$candidate
  break
done
[[ -n $app ]] || fail '응용 프로그램 폴더에서 로컬 대화(codex://)를 지원하는 ChatGPT를 찾지 못했습니다.'
gui_home=$(launchctl getenv CODEX_HOME 2>/dev/null || :)
export CODEX_HOME="${gui_home:-$HOME/.codex}"
cd -P -- "$HOME/Library/Application Support"
base="$PWD/Codex Bridge Desktop"
[[ -e $base ]] || mkdir -m 700 "$base"
[[ ! -L $base && -d $base && -O $base && $(stat -f '%Lp' "$base") == 700 ]] || fail '전용 설치 폴더의 소유권과 권한(700)을 확인하세요.'
cd -P -- "$base"
stage=''
mkdir .installing 2>/dev/null || {
  if [[ -f .installing/pid ]] && ! kill -0 "$(cat .installing/pid 2>/dev/null)" 2>/dev/null; then
    rm -rf .installing
    mkdir .installing 2>/dev/null || fail '이미 설치 중이거나 이전 설치 잠금이 남았습니다.'
  else
    fail '이미 설치 중이거나 이전 설치 잠금이 남았습니다.'
  fi
}
printf '%s\n' "$$" > .installing/pid
driver="$base/.installing/install.py"
trap 'if [[ -n ${stage:-} && -d $stage ]]; then rm -rf "$stage"; fi; rm -f "$driver" .installing/pid; rmdir .installing 2>/dev/null || true' EXIT

fetch() {
  curl -q -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --max-time 300 --retry 2 -o "$2" "$1"
}
verify() {
  local digest
  digest=$(shasum -a 256 < "$1")
  [[ ${digest%% *} == "$2" ]] || fail '다운로드한 파일의 SHA-256이 기준값과 다릅니다.'
}
printf '[1/5] 전용 Python 확인 중…\n'
runtime="$base/cpython-3.12.16-20261215"
export BRIDGE_PYTHON="$runtime/bin/python3.12"
if [[ ! -e $runtime && ! -L $runtime ]]; then
  stage=$(mktemp -d "$base/.runtime.XXXXXXXX")
  fetch 'https://github.com/astral-sh/python-build-standalone/releases/download/20261215/cpython-3.12.16%2B20261215-aarch64-apple-darwin-install_only.tar.gz' "$stage/python.tar.gz"
  verify "$stage/python.tar.gz" 8f49cf65aeaf5f9e412ba809c8fd298bdd062e51995dcbe68fc566d70495ead4
  tar -xzf "$stage/python.tar.gz" -C "$stage"
  mv "$stage/python" "$runtime"
  unlink "$stage/python.tar.gz"
  rmdir "$stage"
fi
[[ -d $runtime && ! -L $runtime && ! -L $runtime/bin && -f $BRIDGE_PYTHON && ! -L $BRIDGE_PYTHON ]] || fail '전용 Python 경로가 올바르지 않습니다.'
verify "$BRIDGE_PYTHON" 60b92ea380b84edf9c1d5ab1a7c97fbe1e2e65ff39fb4345a8389ca21c1b0350

/bin/cat > "$driver" <<'DESKTOP_PY'
import copy
import hashlib
from html.parser import HTMLParser
import http.client
import io
import json
import os
from pathlib import Path
import platform
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from urllib.parse import quote

REF = '8535625a7f4a973123657d650e295f59794eebdc'
DIGEST = 'bcf4c232da928de5a53a0aea8a603726c045e2bafb251bfc9e070bd1181a0e07'
URL = 'https://codeload.github.com/seo7678/codex-bridge-mcp-mac/tar.gz/' + REF
NAME = 'codex-bridge'
BASE = Path.cwd()
ROOT = BASE / ('codex-bridge-mcp-mac-' + REF)
PORT = 8766
SKINS = {'arcade', 'pendual', 'knit', 'technika2', 'ledger', 'aurora', 'classic'}
MODELS = {
    'bridge-dot-gpt-6.3-astra', 'bridge-dot-gpt-6.2-astra', 'bridge-dot-gpt-6-astra',
    'bridge-dot-gpt-6.2-sol', 'bridge-deepseek-auto', 'bridge-deepseek-free',
    'bridge-opendesign-go', 'bridge-opencode-go',
}


def require(condition, message):
    if not condition:
        raise SystemExit('설치 중단: ' + message)


def source():
    archive = BASE / (REF + '.tar.gz')
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        staged = Path(tmp)
        incoming = staged / 'source.tar.gz'
        require(not archive.is_symlink(), '소스 압축 파일이 심볼릭 링크입니다.')
        chosen = archive
        if not archive.exists():
            subprocess.run(['/usr/bin/curl', '-q', '-fsSL', '--proto', '=https', '--proto-redir', '=https',
                            '--connect-timeout', '15', '--max-time', '120', '--retry', '2',
                            '-o', incoming, URL], check=True)
            chosen = incoming
        require(chosen.is_file() and not chosen.is_symlink(), '소스 압축 파일 경로를 확인하세요.')
        with chosen.open('rb') as stream:
            require(hashlib.file_digest(stream, 'sha256').hexdigest() == DIGEST, '브릿지 소스 SHA-256 불일치')
            if chosen == incoming:
                os.link(incoming, archive)
            stream.seek(0)
            with tarfile.open(fileobj=stream, mode='r:gz') as bundle:
                members = bundle.getmembers()
                require(members, '소스 압축 파일이 비어 있습니다.')
                seen = set()
                for item in members:
                    path = Path(item.name)
                    require(path.parts[:1] == (ROOT.name,) and '..' not in path.parts
                            and path not in seen and (item.isfile() or item.isdir()), '소스 압축 파일 형식 오류')
                    seen.add(path)
                require(not ROOT.is_symlink(), '설치 경로가 심볼릭 링크입니다.')
                if not ROOT.exists():
                    extract = staged / 'extract'
                    extract.mkdir(mode=0o700)
                    bundle.extractall(extract, members=members, filter='data')
                    (extract / ROOT.name).rename(ROOT)
                for item in members:
                    dest = BASE / item.name
                    require(dest.resolve() == dest and not dest.is_symlink(), '설치본에 링크가 있습니다.')
                    if item.isdir():
                        require(dest.is_dir(), '기존 설치 폴더가 변경되었습니다.')
                    else:
                        require(dest.is_file() and dest.stat().st_nlink == 1, '기존 설치 파일의 형식을 확인하세요.')
                        with dest.open('rb') as local, bundle.extractfile(item) as packed:
                            require(hashlib.file_digest(local, 'sha256').digest()
                                    == hashlib.file_digest(packed, 'sha256').digest(), '기존 설치본이 변경되었습니다.')
                for dirpath, dirnames, filenames in os.walk(ROOT, followlinks=False):
                    current = Path(dirpath)
                    rel_dir = current.relative_to(BASE)
                    if rel_dir == Path(ROOT.name) / '.venv':
                        dirnames[:] = []
                        continue
                    for name in list(dirnames):
                        child = current / name
                        rel = child.relative_to(BASE)
                        require(not child.is_symlink(), '설치 폴더에 허용되지 않은 링크가 있습니다.')
                        if rel == Path(ROOT.name) / '.venv' or name == '__pycache__':
                            dirnames.remove(name)
                            continue
                        require(rel in seen, '설치 폴더에 알 수 없는 하위 폴더가 있습니다.')
                    for name in filenames:
                        child = current / name
                        rel = child.relative_to(BASE)
                        require(not child.is_symlink(), '설치 폴더에 허용되지 않은 링크가 있습니다.')
                        if current.name == '__pycache__' and name.endswith('.pyc'):
                            continue
                        require(rel in seen, '설치 폴더에 알 수 없는 파일이 추가되었습니다.')


def _managed_launcher(value):
    if not isinstance(value, str):
        return False
    path = Path(value)
    if not path.is_absolute() or not path.is_relative_to(BASE):
        return False
    parts = path.relative_to(BASE).parts
    return (len(parts) == 3 and parts[1:] == ('scripts', 'bridge-mac.sh')
            and bool(re.fullmatch(r'codex-bridge-mcp-mac-[0-9a-fA-F]{40}', parts[0])))


def is_managed_mcp(existing):
    if not isinstance(existing, dict) or existing.get('command') != '/bin/bash':
        return False
    args = existing.get('args')
    return isinstance(args, list) and len(args) == 2 and args[1:] == ['stdio'] and _managed_launcher(args[0])


def is_managed_provider(existing):
    auth = existing.get('auth') if isinstance(existing, dict) else None
    if not isinstance(auth, dict) or auth.get('command') != '/bin/bash':
        return False
    args = auth.get('args')
    return isinstance(args, list) and bool(args) and _managed_launcher(args[0])


def settings(state):
    require(state.is_absolute() and '..' not in state.parts, 'BRIDGE_MCP_HOME은 절대 경로여야 합니다.')
    return {'command': '/bin/bash', 'args': [str(ROOT / 'scripts/bridge-mac.sh'), 'stdio'],
            'env': {'BRIDGE_MCP_HOME': str(state)}, 'startup_timeout_sec': 30}


def provider_settings(entry, port=PORT):
    url = f'http://127.0.0.1:{port}/v1'
    state = entry['env']['BRIDGE_MCP_HOME']
    return {
        'name': 'Codex Bridge', 'base_url': url, 'model_catalog_url': url + '/models',
        'wire_api': 'responses', 'requires_openai_auth': False, 'supports_websockets': False,
        'stream_idle_timeout_ms': 1080000,
        'auth': {'command': '/bin/bash', 'args': [entry['args'][0], 'provider-auth', '--home', state,
                                                  '--port', str(port)],
                 'timeout_ms': 15000, 'refresh_interval_ms': 300000},
    }


def snapshot(config):
    folder = config.parent
    require(folder.is_absolute() and '..' not in folder.parts and not folder.is_symlink(), 'Codex 설정 경로를 확인하세요.')
    if folder.exists():
        info = folder.stat()
        require(stat.S_ISDIR(info.st_mode) and (os.name != 'posix' or
                (info.st_uid == os.getuid() and not info.st_mode & 0o022)), 'Codex 폴더의 소유권과 권한을 확인하세요.')
    try:
        original = config.lstat()
    except FileNotFoundError:
        return None

    def safe(info):
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (os.name != 'posix' or
               (info.st_uid == os.getuid() and info.st_mode & 0o200 and not info.st_mode & 0o022))

    require(safe(original), '기존 설정 파일의 소유권·권한·링크를 확인하세요.')
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)
    with os.fdopen(os.open(config, flags), 'rb') as stream:
        opened = os.fstat(stream.fileno())
        require(safe(opened) and os.path.samestat(original, opened), '읽는 도중 설정 파일이 교체되었습니다.')
        data = stream.read()
        final = config.lstat()
        require(safe(final) and os.path.samestat(opened, final) and opened.st_mtime_ns == final.st_mtime_ns
                and len(data) == final.st_size, '읽는 도중 설정이 바뀌었습니다.')
        return data


def document(data):
    try:
        return tomllib.loads((data or b'').decode('utf-8'))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise SystemExit('기존 설정 형식을 보존할 수 없어 수정하지 않았습니다.') from None


def _group(doc, name):
    group = doc.get(name, {})
    require(isinstance(group, dict), f'{name} 설정 형식을 확인하세요.')
    return group


def state_for(old):
    doc = document(old)
    mcp = _group(doc, 'mcp_servers').get(NAME)
    provider = _group(doc, 'model_providers').get(NAME)
    candidates = []
    if is_managed_mcp(mcp) and isinstance(mcp.get('env'), dict):
        candidates.append(mcp['env'].get('BRIDGE_MCP_HOME'))
    if is_managed_provider(provider):
        args = provider['auth']['args']
        if '--home' in args and args.index('--home') + 1 < len(args):
            candidates.append(args[args.index('--home') + 1])
    homes = {Path(value) for value in candidates if isinstance(value, str) and value}
    if value := os.environ.get('BRIDGE_MCP_HOME'):
        chosen = Path(value)
        if len(homes) == 1 and chosen not in homes:
            require(False, '기존 등록된 상태 폴더와 BRIDGE_MCP_HOME이 다릅니다. 기존 로그인을 유지하려면 BRIDGE_MCP_HOME을 비우고 다시 실행하세요.')
        return chosen
    require(len(homes) <= 1, '기존 공급자와 MCP의 상태 폴더가 다릅니다. BRIDGE_MCP_HOME을 지정하세요.')
    return next(iter(homes), BASE.parent / 'Codex Bridge MCP')


def identical(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(identical(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(identical(a, b) for a, b in zip(left, right))
    if isinstance(left, float):
        return left.hex() == right.hex()
    return left == right


def _header(line):
    node = tomllib.loads(line)
    parts = []
    while node:
        key, node = next(iter(node.items()))
        parts.append(key)
        if isinstance(node, list):
            node = node[0]
    return tuple(parts)


def _strip_tables(text, owned):
    # The entire document has already passed tomllib. Track lexical boundaries
    # so header-shaped lines and '#' inside TOML strings are never interpreted.
    result = []
    delimiter = None
    depth = 0
    removing = False
    for line in io.StringIO(text):
        if delimiter is None and not depth and line.lstrip(' \t').startswith('['):
            removing = _header(line) in owned
        i = 0
        comment = None
        while i < len(line):
            ch = line[i]
            if delimiter:
                if delimiter[0] == '"' and ch == '\\':
                    i += 2
                    continue
                if line.startswith(delimiter, i):
                    i += len(delimiter)
                    if len(delimiter) == 3:
                        while i < len(line) and line[i] == delimiter[0]:
                            i += 1
                    delimiter = None
                    continue
            elif ch == '#':
                comment = i
                break
            elif ch in ("'", '"'):
                delimiter = ch * 3 if line.startswith(ch * 3, i) else ch
                i += len(delimiter)
                continue
            elif ch in '[{':
                depth += 1
            elif ch in ']}':
                depth -= 1
            i += 1
        if not removing or not line.strip():
            result.append(line)
        elif comment is not None:
            while comment and line[comment - 1] in ' \t':
                comment -= 1
            result.append(line[comment:])
    return ''.join(result)


def _tables(path, values):
    lines = ['[' + '.'.join(path) + ']']
    for key, value in values.items():
        if not isinstance(value, dict):
            encoded = json.dumps(value, ensure_ascii=False).replace('\x7f', r'\u007f')
            lines.append(f'{key} = {encoded}')
    for key, value in values.items():
        if isinstance(value, dict):
            lines.append('')
            lines.extend(_tables((*path, key), value))
    return lines


def _merge(table, additions):
    for key, value in additions.items():
        if key not in table:
            table[key] = copy.deepcopy(value)
        elif isinstance(value, dict) and isinstance(table[key], dict):
            _merge(table[key], value)
        else:
            require(False, '관리 항목을 별도로 정의한 설정이 있어 덮어쓰지 않았습니다.')


def change(old, entry):
    original = document(old)
    desired = {'mcp_servers': entry, 'model_providers': provider_settings(entry)}
    managed = {'mcp_servers': is_managed_mcp, 'model_providers': is_managed_provider}
    changes = {}
    for group, row in desired.items():
        existing = _group(original, group)
        if NAME in existing:
            require(managed[group](existing[NAME]), f'같은 이름의 다른 {group} 설정이 있어 덮어쓰지 않았습니다.')
            # Preserve extra user keys on our managed MCP/provider table (e.g. enabled, disabled_tools).
            merged = copy.deepcopy(existing[NAME])
            for k, v in row.items():
                if k == 'env' and isinstance(v, dict) and isinstance(merged.get('env'), dict):
                    env_copy = {ek: ev for ek, ev in merged['env'].items() if ek != 'BRIDGE_MCP_ALLOW_OPENDESIGN_GO'}
                    env_copy.update(v)
                    merged['env'] = env_copy
                else:
                    merged[k] = copy.deepcopy(v)
            if identical(existing[NAME], merged):
                continue
            changes[group] = merged
        else:
            changes[group] = row
    if not changes:
        return None
    text = (old or b'').decode('utf-8')
    owned = set()
    for group, row in changes.items():
        owned.add((group, NAME))
        owned.update((group, NAME, key) for key, value in row.items() if isinstance(value, dict))
    stripped = _strip_tables(text, owned)
    remaining = document(stripped.encode('utf-8'))
    expected = copy.deepcopy(original)
    nl = '\r\n' if '\r\n' in text else '\n'
    updated = stripped
    if updated and not updated.endswith('\n'):
        updated += nl
    for group, row in changes.items():
        # Preserve separately declared children such as per-tool overrides.
        rest = copy.deepcopy(_group(remaining, group).get(NAME, {}))
        require(isinstance(rest, dict), '기존 관리 항목을 보존할 수 없습니다.')
        _merge(rest, row)
        expected.setdefault(group, {})[NAME] = rest
        updated += nl + nl.join(_tables((group, NAME), row)) + nl
    result = updated.encode('utf-8')
    require(identical(document(result), expected), '다른 설정이 변경될 수 있어 중단했습니다.')
    return None if identical(original, expected) else result


def _swap_macos(first, second):
    import ctypes
    swap = ctypes.CDLL(None, use_errno=True).renamex_np
    swap.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
    swap.restype = ctypes.c_int
    if swap(os.fsencode(first), os.fsencode(second), 2):  # RENAME_SWAP
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(second))


def save(config, old, new):
    config.parent.mkdir(mode=0o700, exist_ok=True)
    require(snapshot(config) == old, '설치 도중 설정이 바뀌어 덮어쓰지 않았습니다.')
    if new is None:
        return
    document(new)
    fd, name = tempfile.mkstemp(dir=config.parent, prefix='.codex-bridge-', suffix='.toml')
    pending = Path(name)
    remove_pending = True
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(new)
            stream.flush()
            os.fsync(stream.fileno())
        if old is None:
            os.link(pending, config)
            pending.unlink()
        else:
            with tempfile.NamedTemporaryFile(dir=BASE, prefix='config-before-', suffix='.toml', delete=False) as backup:
                backup.write(old)
                backup.flush()
                os.fsync(backup.fileno())
            print('원본 설정 백업:', backup.name)
            require(snapshot(config) == old, '기존 설정이 바뀌어 중단했습니다.')
            if sys.platform == 'darwin':
                # A plain check followed by replace can discard the editor's
                # last rename. Exchange leaves the displaced inode accessible.
                own = pending.stat()
                _swap_macos(pending, config)
                remove_pending = False
                try:
                    matched = snapshot(pending) == old
                except (OSError, SystemExit):
                    matched = False
                if not matched:
                    if config.exists() and os.path.samestat(own, config.lstat()) and snapshot(config) == new:
                        _swap_macos(pending, config)
                        remove_pending = os.path.samestat(own, pending.lstat()) and snapshot(pending) == new
                    require(False, f'저장 순간 다른 편집을 감지했습니다. 백업 위치: {backup.name}'
                            + ('' if remove_pending else f' · 교체 당시 파일: {pending}'))
                # Keep the displaced inode as the backup on the normal APFS
                # installation, including writes from an editor with an open fd.
                if pending.stat().st_dev == Path(backup.name).stat().st_dev:
                    pending.chmod(0o600)
                    os.replace(pending, backup.name)
                remove_pending = True
            else:
                os.replace(pending, config)
        require(snapshot(config) == new, '설정 저장 직후 다른 편집을 감지했습니다.')
    finally:
        if remove_pending:
            pending.unlink(missing_ok=True)


PROBE = '''
import asyncio, json, sys
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

async def probe():
    entry = json.loads(sys.argv[1])
    params = StdioServerParameters(command=entry['command'], args=entry['args'], env=entry['env'])
    async with asyncio.timeout(45), Client(params) as client:
        tools = (await client.list_tools()).tools
        expected = {'bridge_status', 'bridge_result', 'deepseek_auto', 'deepseek_free',
                    'opendesign_go', 'dot_astra', 'dot_astra_parallel'}
        if len(tools) != 7 or {tool.name for tool in tools} != expected:
            raise SystemExit('MCP 도구 목록 불일치')
        reply = await client.call_tool('bridge_status', {})
        if reply.is_error:
            raise SystemExit('bridge_status 응답 오류')
        report = reply.structured_content or json.loads(reply.content[0].text)
        fallback = report['deepseek_auto']['fallback_enabled']
        if report['lanes']['opencode_free']['configured'] is not True or not isinstance(fallback, bool):
            raise SystemExit('OpenCode Free 또는 유료 전환 상태 확인 실패')
        return fallback

print(json.dumps(asyncio.run(probe())))
'''


def probe_stdio(entry):
    run = subprocess.run([ROOT / '.venv/bin/python', '-I', '-X', 'utf8', '-B', '-c', PROBE, json.dumps(entry)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=60, check=True)
    value = json.loads(run.stdout)
    require(type(value) is bool, 'MCP 상태 응답의 형식을 확인하세요.')
    return value


class SkinOptions(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_selector = False
        self.values = set()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == 'select':
            self.in_selector = attributes.get('id') in ('skin-select', 'pref-skin')
        elif self.in_selector and tag == 'option':
            self.values.add(attributes.get('value'))

    def handle_endtag(self, tag):
        if tag == 'select':
            self.in_selector = False


def _get(conn, path, headers=None):
    conn.request('GET', path, headers=headers or {})
    response = conn.getresponse()
    require(response.status == 200, f'{path} 응답 HTTP {response.status}')
    return response.read()


def probe_provider(entry, port=PORT):
    from bridge_mcp.provider_daemon import health_instance

    auth = provider_settings(entry, port)['auth']
    reply = subprocess.run([auth['command'], *auth['args']], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           timeout=20, check=True)
    require(re.fullmatch(rb'[A-Za-z0-9._~+/-]+=*\n', reply.stdout), 'provider-auth는 토큰 한 줄만 출력해야 합니다.')
    token = reply.stdout[:-1].decode('ascii')
    # A direct connection has no environment proxy or redirect handler.
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=8)
    try:
        conn.connect()
        conn.auto_open = False
        health = json.loads(_get(conn, '/health'))
        require(health.get('service') == 'codex-bridge-session-provider' and health.get('port') == port
                and health.get('instance') == health_instance(token), '공급자 소유권을 확인할 수 없습니다.')
        models = json.loads(_get(conn, '/v1/models?client_version=0.179.0', {'Authorization': 'Bearer ' + token}))
        rows = models.get('models')
        require(isinstance(rows, list) and len(rows) == len(MODELS)
                and all(isinstance(row, dict) for row in rows)
                and {row.get('slug') for row in rows} == MODELS, '세션 모델 8종 목록이 일치하지 않습니다.')
    finally:
        conn.close()

    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=8)
    try:
        html = _get(conn, '/').decode('utf-8')
        require(not re.search(r'__[A-Z][A-Z0-9_]*__', html), '대시보드에 치환되지 않은 템플릿이 있습니다.')
        skins = SkinOptions()
        skins.feed(html)
        skins.close()
        require(SKINS <= skins.values, '대시보드 스킨 선택기에서 7개 테마를 확인할 수 없습니다.')
        require(_get(conn, '/dashboard-pretendard.woff2').startswith(b'wOF2'), '대시보드 글꼴 응답이 올바르지 않습니다.')
    finally:
        conn.close()


def open_apps(app):
    prompt = 'codex-bridge의 bridge_status 도구만 호출해 연결 상태를 알려 줘. 모델 위임이나 한도 조회는 하지 마.'
    url = 'codex://threads/new?prompt=' + quote(prompt, safe='')
    failed = []
    for title, args in [('대시보드', [f'http://127.0.0.1:{PORT}/']), ('ChatGPT', ['-a', app, url])]:
        try:
            opened = subprocess.run(['/usr/bin/open', *args], stdin=subprocess.DEVNULL, timeout=15)
            if opened.returncode:
                failed.append(title)
        except (OSError, subprocess.TimeoutExpired):
            failed.append(title)
    if failed:
        raise SystemExit('설정은 저장됐습니다. 직접 열어 주세요: ' + ', '.join(failed)
                         + f' · 대시보드 http://127.0.0.1:{PORT}/')
    print(f'[5/5] 설치 완료 · 대시보드 http://127.0.0.1:{PORT}/ · OpenDesign Go 키 연결·한도 조회·Dot 로그인·7개 테마')
    print('ChatGPT 맥 앱: 설정(Settings) → Model Providers → Codex Bridge 전환 → 새 대화 → 모델 선택기에서 Dot / DeepSeek 선택')
    print('ChatGPT가 이미 열려 있었다면 앱을 완전히 종료한 뒤 다시 열어 주세요.')


def finish(app, old):
    # Only the verified checkout is added, and only inside its installed venv.
    sys.path.insert(0, str(ROOT))
    from bridge_mcp import runner
    from bridge_mcp.macos_agent import replacing_agent

    config = Path(os.environ['CODEX_HOME']) / 'config.toml'
    home = runner.ensure_state_dir()
    entry = settings(Path(os.environ['BRIDGE_MCP_HOME']))
    require(snapshot(config) == old, '설치 준비 중 설정이 바뀌었습니다.')
    new = change(old, entry)
    prior = _group(document(old), 'model_providers').get(NAME)
    launcher = prior['auth']['args'][0] if is_managed_provider(prior) else None
    print('[3/5] MCP 도구 7개·공급자 인증·모델 8종·테마 7개·글꼴 검사 중…', flush=True)
    probe_stdio(entry)
    with replacing_agent(home, PORT, previous_script=launcher) as service:
        probe_provider(entry)
        print(f"[4/5] 로컬 연결 확인 · {service['mode']} · ChatGPT 설정 저장 중…", flush=True)
        save(config, old, new)
    open_apps(app)


def install(app):
    require(sys.platform == 'darwin' and platform.machine() == 'arm64', '네이티브 Apple Silicon Python이 필요합니다.')
    require(re.fullmatch('[0-9a-f]{40}', REF) and re.fullmatch('[0-9a-f]{64}', DIGEST), '배포판의 소스 핀이 비어 있습니다.')
    config = Path(os.environ['CODEX_HOME']) / 'config.toml'
    old = snapshot(config)
    state = state_for(old)
    change(old, settings(state))
    env = dict(os.environ, BRIDGE_MCP_HOME=str(state), PIP_NO_INPUT='1')
    print('[2/5] 브릿지 소스 확인·설치·진단 중…', flush=True)
    source()
    setup = subprocess.run(['/bin/bash', 'scripts/setup-mac.sh'], cwd=ROOT, env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    if setup.returncode:
        sys.stderr.buffer.write(setup.stdout)
        raise SystemExit('브릿지 설치 또는 진단에 실패했습니다. ChatGPT 설정을 변경하지 않았습니다.')
    # A config can contain credentials. Its preflight snapshot travels by pipe,
    # never through argv, an environment variable, or the console.
    done = subprocess.run([ROOT / '.venv/bin/python', '-I', '-B', '-X', 'utf8', __file__,
                           '--finish', app, 'absent' if old is None else 'present'],
                          cwd=BASE, env=env, input=old or b'')
    if done.returncode:
        raise SystemExit(done.returncode)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--finish']:
        payload = sys.stdin.buffer.read()
        finish(sys.argv[2], None if sys.argv[3] == 'absent' else payload)
    else:
        install(sys.argv[1])
DESKTOP_PY
"$BRIDGE_PYTHON" -I -B -X utf8 "$driver" "$app"
INSTALL_CHATGPT_BRIDGE
