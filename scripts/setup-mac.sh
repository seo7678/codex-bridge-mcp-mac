#!/bin/bash
set -euo pipefail
umask 077
CDPATH=

# Resolve the launcher itself, including relative links outside the checkout.
script_path=${BASH_SOURCE[0]}
if [[ $script_path != /* ]]; then
  script_path="$PWD/$script_path"
fi
while [[ -L "$script_path" ]]; do
  link=$(/usr/bin/readlink "$script_path")
  if [[ $link == /* ]]; then
    script_path=$link
  else
    script_path="$(/usr/bin/dirname "$script_path")/$link"
  fi
done
script_dir=$(/usr/bin/dirname "$script_path")
cd -P -- "$script_dir/.."
if [[ ! -f run_mcp.py ]]; then
  echo "저장소에서 run_mcp.py를 찾을 수 없습니다. 실행기 경로를 확인하세요." >&2
  exit 1
fi

if [[ $(/usr/bin/uname -s) != Darwin || $(/usr/bin/uname -m) != arm64 ]]; then
  echo "Apple Silicon용 터미널에서 실행하세요. Rosetta를 꺼 주세요." >&2
  exit 1
fi

if [[ -n ${HOME:-} ]]; then
  for location in "$PWD" "${BRIDGE_MCP_HOME:-}"; do
    case "$location/" in
      "$HOME/Documents/"*|"$HOME/Desktop/"*|"$HOME/Library/Mobile Documents/"*)
        echo "경고: $location 경로는 macOS 접근 제한(TCC)이나 iCloud 동기화로 인해 GUI 앱의 접근이 막히거나 auth.json이 동기화될 수 있습니다." >&2
        ;;
    esac
  done
fi

venv_error() {
  echo "가상환경 오류: $1 기존 .venv는 삭제하지 않았습니다." >&2
  echo "필요한 파일을 백업한 뒤 저장소 루트에서 다시 만드세요: rm -rf .venv && bash scripts/setup-mac.sh" >&2
  exit 1
}

validate_venv() {
  [[ -x .venv/bin/python ]] || venv_error ".venv/bin/python이 없거나 실행할 수 없습니다."
  .venv/bin/python -I -c '
import sys, platform, pip
from pathlib import Path
assert sys.prefix != sys.base_prefix, "가상환경이 아닌 Python입니다."
assert (3,11) <= sys.version_info[:2] <= (3,14), f"지원하지 않는 Python {platform.python_version()}"
assert platform.machine() == "arm64", f"arm64 대신 {platform.machine()} Python으로 실행됐습니다."
assert Path(sys.prefix).samefile(".venv"), f"다른 가상환경을 가리킵니다: {sys.prefix}"
# Standard venv entry points retain absolute paths when a checkout moves.
for line in Path(".venv/pyvenv.cfg").read_text(encoding="utf-8").splitlines():
    if line.startswith("command = ") and " -m venv /" in line:
        original = Path(line.split(" -m venv ", 1)[1])
        assert original.exists() and original.samefile(".venv"), f"가상환경을 만든 경로가 다릅니다: {original}"
' || venv_error "arm64 Python 3.11~3.14, 가상환경 경로와 pip를 확인하세요. pip가 없다면 .venv/bin/python -I -m ensurepip --upgrade 를 시도하세요."
}

if [[ -L .venv ]]; then
  venv_error ".venv 심볼릭 링크는 사용할 수 없습니다."
elif [[ -e .venv ]]; then
  validate_venv
else
  valid_python() {
    [[ -x "$1" ]] && "$1" -I -c 'import sys, platform; assert (3,11) <= sys.version_info[:2] <= (3,14) and platform.machine() == "arm64"' 2>/dev/null
  }

  find_python() {
    local candidate path
    for candidate in "$@"; do
      path=$(command -v "$candidate") || continue
      if valid_python "$path"; then
        python_bin=$path
        return 0
      fi
    done
    return 1
  }

  python_bin=""
  if [[ ${BRIDGE_PYTHON+x} ]]; then
    if [[ $BRIDGE_PYTHON != /* ]] || ! valid_python "$BRIDGE_PYTHON"; then
      echo "BRIDGE_PYTHON에 실행 가능한 arm64 Python 3.11~3.14의 절대 경로를 지정하세요." >&2
      exit 1
    fi
    python_bin=$BRIDGE_PYTHON
  else
    for version in 3.12 3.13 3.14 3.11; do
      if find_python "python$version" "/opt/homebrew/bin/python$version" \
          "/opt/homebrew/opt/python@$version/bin/python$version" \
          "/Library/Frameworks/Python.framework/Versions/$version/bin/python$version" \
          "/usr/local/bin/python$version"; then
        break
      fi
    done
    if [[ -z "$python_bin" ]] && ! find_python python3 /opt/homebrew/bin/python3 /usr/local/bin/python3; then
      echo "arm64 Python 3.11~3.14를 설치하거나 BRIDGE_PYTHON에 절대 경로를 지정하세요." >&2
      exit 1
    fi
  fi

  echo "가상환경 생성: $python_bin"
  "$python_bin" -I -m venv .venv || venv_error "가상환경 생성에 실패했습니다. venv와 ensurepip 지원을 확인하세요."
  if ! .venv/bin/python -I -c 'import pip' 2>/dev/null; then
    .venv/bin/python -I -m ensurepip --upgrade || venv_error "ensurepip로 pip를 설치할 수 없습니다."
  fi
  validate_venv
fi

.venv/bin/python -I -c 'import platform, sys; print(sys.executable, platform.python_version(), platform.machine())'
.venv/bin/python -E -s -m pip install --disable-pip-version-check -r requirements.txt
.venv/bin/python -E -s -m pip check
.venv/bin/python -I -X utf8 -B scripts/install_macos_cli.py
bash scripts/bridge-mac.sh doctor
echo "설치 완료. 시작 명령은 bash scripts/bridge-mac.sh http 입니다."
