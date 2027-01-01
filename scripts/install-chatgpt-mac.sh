/bin/bash -s <<'INSTALL_CHATGPT_BRIDGE'
set -euo pipefail
umask 077
export PATH=/usr/bin:/bin:/usr/sbin:/sbin
unset CDPATH BASH_ENV PYTHONHOME PYTHONPATH BRIDGE_MCP_ALLOW_OPENDESIGN_GO BRIDGE_MCP_OPENDESIGN_KEY
fail() { printf '설치 중단: %s\n' "$1" >&2; exit 1; }
[[ $(uname -s) == Darwin && $(uname -m) == arm64 && $EUID != 0 ]] || fail 'Apple Silicon 맥의 일반 사용자 터미널에서 실행하세요.'
[[ ${HOME:-} == /* && -d "$HOME/Library/Application Support" ]] || fail '사용자 홈 폴더를 확인하세요.'

# 새 로컬 대화 링크를 처리하는 ChatGPT만 연다. 다른 URL 처리기로 보내지 않는다.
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
[[ -n $app ]] || fail '응용 프로그램 폴더에서 로컬 대화(codex://)를 지원하는 ChatGPT를 찾지 못했습니다. 설정을 바꾸지 않았습니다.'
gui_home=$(launchctl getenv CODEX_HOME 2>/dev/null || :)
export CODEX_HOME="${gui_home:-$HOME/.codex}"
cd -P -- "$HOME/Library/Application Support"
export BRIDGE_MCP_HOME="${BRIDGE_MCP_HOME:-$PWD/Codex Bridge MCP}"
base="$PWD/Codex Bridge Desktop"
[[ -e $base ]] || mkdir -m 700 "$base"
[[ ! -L $base && -d $base && -O $base && $(stat -f '%Lp' "$base") == 700 ]] || fail '전용 설치 폴더의 소유권과 권한(700)을 확인하세요.'
cd -P -- "$base"
mkdir .installing 2>/dev/null || fail '이미 설치 중이거나 이전 설치 잠금이 남았습니다.'
trap 'rmdir .installing' EXIT

# 시스템 Python, Homebrew, Git, 관리자 권한에 의존하지 않는다.
fetch() {
  curl -q -fsSL --proto '=https' --proto-redir '=https' --connect-timeout 15 --max-time 300 --retry 2 -o "$2" "$1"
}
verify() {
  local digest
  digest=$(shasum -a 256 < "$1")
  [[ ${digest%% *} == "$2" ]] || fail '다운로드한 파일의 SHA-256이 기준값과 다릅니다.'
}
runtime="$base/cpython-3.12.16-20261215"
export BRIDGE_PYTHON="$runtime/bin/python3.12"
if [[ ! -e $runtime && ! -L $runtime ]]; then
  printf '[1/4] 전용 Python 준비 중…\n'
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
"$BRIDGE_PYTHON" -I -B -X utf8 - "$app" <<'DESKTOP_PY'
import hashlib
import json
import os
import platform
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from urllib.parse import quote

REF = 'fd9923f9a85f87999e8fe0f94ce3ad1d07df8658'
DIGEST = 'dde1c7c1ede870c158faa3bd19e5668a025dafd7036c8de8304be8e6474eeabd'
URL = 'https://codeload.github.com/seo7678/codex-bridge-mcp-mac/tar.gz/' + REF
NAME = 'codex-bridge'
BASE = Path.cwd()
ROOT = BASE / ('codex-bridge-mcp-mac-' + REF)


def require(condition, message):
    if not condition:
        raise SystemExit('설치 중단: ' + message)


def source():
    archive = BASE / (REF + '.tar.gz')
    with tempfile.TemporaryDirectory(dir=BASE) as tmp:
        incoming = Path(tmp) / 'source.tar.gz'
        if not archive.exists():
            subprocess.run(['/usr/bin/curl', '-q', '-fsSL', '--proto', '=https', '--proto-redir', '=https',
                            '--connect-timeout', '15', '--max-time', '120', '--retry', '2', '-o', incoming, URL], check=True)
            archive_to_read = incoming
        else:
            archive_to_read = archive
        require(not archive_to_read.is_symlink() and archive_to_read.is_file()
                and hashlib.sha256(archive_to_read.read_bytes()).hexdigest() == DIGEST, '브릿지 소스 SHA-256 불일치')
        if archive_to_read == incoming:
            os.link(incoming, archive)
        with tarfile.open(archive, 'r:gz') as bundle:
            for item in bundle:
                path = Path(item.name)
                require(path.parts[:1] == (ROOT.name,) and '..' not in path.parts and (item.isfile() or item.isdir()),
                        '소스 압축 파일 형식 오류')
            require(not ROOT.is_symlink(), '설치 경로가 심볼릭 링크입니다.')
            if not ROOT.exists():
                bundle.extractall(tmp, filter='data')
                (Path(tmp) / ROOT.name).rename(ROOT)
            for item in bundle:
                dest = BASE / item.name
                require(not dest.is_symlink() and (dest.is_dir() if item.isdir() else
                        dest.is_file() and dest.read_bytes() == bundle.extractfile(item).read()), '기존 설치본이 변경되었습니다.')


def settings(state):
    require(state.is_absolute() and '..' not in state.parts, 'BRIDGE_MCP_HOME은 절대 경로여야 합니다.')
    return {'command': '/bin/bash', 'args': [str(ROOT / 'scripts/bridge-mac.sh'), 'stdio'],
            'env': {'BRIDGE_MCP_HOME': str(state), 'BRIDGE_MCP_ALLOW_OPENDESIGN_GO': '0'}, 'startup_timeout_sec': 30}


def snapshot(config):
    folder = config.parent
    require(folder.is_absolute() and '..' not in folder.parts and not folder.is_symlink(), 'Codex 설정 경로를 확인하세요.')
    if folder.exists():
        info = folder.stat()
        require(folder.is_dir() and (os.name != 'posix' or (info.st_uid == os.getuid() and not info.st_mode & 0o022)),
                'Codex 폴더의 소유권과 쓰기 권한을 확인하세요.')
    if not config.exists() and not config.is_symlink():
        return None
    info = config.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and (os.name != 'posix' or
            (info.st_uid == os.getuid() and info.st_mode & 0o200 and not info.st_mode & 0o022)), '기존 설정 파일은 수정하지 않았습니다.')
    return config.read_bytes()


def change(old, entry):
    data = old or b''
    try:
        original = tomllib.loads(data.decode('utf-8'))
        servers = original.setdefault('mcp_servers', {})
        require(isinstance(servers, dict), 'MCP 설정 형식을 확인하세요.')
        if NAME in servers:
            require(servers[NAME] == entry, '같은 이름의 다른 MCP 설정이 있어 덮어쓰지 않았습니다.')
            return None
        servers[NAME] = entry
        text = f'\n[mcp_servers.{NAME}]\n'
        for key, value in entry.items():
            if key != 'env':
                text += f'{key} = {json.dumps(value, ensure_ascii=False)}\n'
        text += f'\n[mcp_servers.{NAME}.env]\n'
        for key, value in entry['env'].items():
            text += f'{key} = {json.dumps(value, ensure_ascii=False)}\n'
        updated = data + text.encode('utf-8')
        require(tomllib.loads(updated.decode('utf-8')) == original, '다른 설정이 변경될 수 있어 중단했습니다.')
        return updated
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise SystemExit('기존 설정 형식을 보존할 수 없어 수정하지 않았습니다.') from None


def save(config, old, new):
    config.parent.mkdir(mode=0o700, exist_ok=True)
    require(snapshot(config) == old, '설치 도중 설정이 바뀌어 덮어쓰지 않았습니다.')
    if new is None:
        return
    with tempfile.TemporaryDirectory(dir=config.parent) as tmp:
        pending = Path(tmp) / 'config.toml'
        with os.fdopen(os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
            stream.write(new)
            stream.flush()
            os.fsync(stream.fileno())
        if old is None:
            os.link(pending, config)
        else:
            with tempfile.NamedTemporaryFile(dir=BASE, prefix='config-before-', suffix='.toml', delete=False) as backup:
                backup.write(old)
                backup.flush()
                os.fsync(backup.fileno())
            print('원본 설정 백업:', backup.name)
            require(snapshot(config) == old, '기존 설정이 바뀌어 중단했습니다.')
            os.replace(pending, config)
    require(snapshot(config) == new, '설정 저장 결과를 확인하세요.')


# 설치한 SDK로 실제 실행기와 통신한다. 공급자 요청이나 로그인은 보내지 않는다.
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
        if len(tools) != 7 or {t.name for t in tools} != expected:
            raise SystemExit('MCP 도구 목록 불일치')
        reply = await client.call_tool('bridge_status', {})
        if reply.is_error:
            raise SystemExit('브릿지 상태 확인 실패')
        report = reply.structured_content or json.loads(reply.content[0].text)
        if report['lanes']['opencode_free']['configured'] is not True or report['deepseek_auto']['fallback_enabled'] is not False:
            raise SystemExit('무료 경로 또는 유료 전환 설정 확인 실패')
    print('MCP 도구 7개 확인 · bridge_status 응답 정상 · 유료 자동 전환 꺼짐')

asyncio.run(probe())
'''


def install(app):
    require(sys.platform == 'darwin' and platform.machine() == 'arm64', '네이티브 Apple Silicon Python이 필요합니다.')
    config = Path(os.environ['CODEX_HOME']) / 'config.toml'
    entry = settings(Path(os.environ['BRIDGE_MCP_HOME']))
    old = snapshot(config)
    new = change(old, entry)
    print('[2/4] 브릿지 설치와 진단 중…', flush=True)
    source()
    # 수동 설치기의 HTTP 시작 안내는 이 경로에 해당하지 않는다.
    setup = subprocess.run(['/bin/bash', 'scripts/setup-mac.sh'], cwd=ROOT, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, env=dict(os.environ, PIP_NO_INPUT='1'))
    if setup.returncode:
        sys.stderr.buffer.write(setup.stdout)
        raise SystemExit('브릿지 설치 또는 진단에 실패했습니다. MCP 설정을 변경하지 않았습니다.')
    print('[3/4] 로컬 MCP 연결 검사 중…', flush=True)
    subprocess.run([ROOT / '.venv/bin/python', '-I', '-X', 'utf8', '-B', '-c', PROBE, json.dumps(entry)],
                   check=True, timeout=60, stdin=subprocess.DEVNULL)
    save(config, old, new)
    print('[4/4] 로컬 등록 확인. HTTP 서버를 따로 실행할 필요가 없습니다.', flush=True)
    prompt = 'codex-bridge의 bridge_status 도구만 호출해 연결 상태를 알려 줘. 모델 위임이나 한도 조회는 하지 마.'
    url = 'codex://threads/new?prompt=' + quote(prompt, safe='')
    if subprocess.run(['/usr/bin/open', '-a', app, url]).returncode:
        raise SystemExit('로컬 등록은 됐지만 ChatGPT 새 대화를 열지 못했습니다.')
    print('ChatGPT에 새 로컬 대화 열기를 요청했습니다. 확인 문장은 자동 전송되지 않습니다.')


if __name__ == '__main__':
    install(sys.argv[1])
DESKTOP_PY
INSTALL_CHATGPT_BRIDGE
