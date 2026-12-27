#!/bin/bash
# Compatible with Apple's Bash 3.2. Does not modify login shell files.
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
  echo "Apple Silicon용 터미널에서 실행하세요. Rosetta를 꺼 주세요." >&2
  exit 1
fi

python_bin=""
for candidate in python3.12 /opt/homebrew/bin/python3.12 python3 /opt/homebrew/bin/python3; do
  if command -v "$candidate" >/dev/null 2>&1 &&
    "$candidate" -I -c 'import sys,platform; sys.exit(not ((3,11) <= sys.version_info[:2] <= (3,14) and platform.machine() == "arm64"))' 2>/dev/null; then
    python_bin="$candidate"
    break
  fi
done
if [[ -z "$python_bin" ]]; then
  echo "Apple Silicon용 Python 3.12를 설치한 뒤 다시 실행하세요. Homebrew 사용 시 brew install python@3.12" >&2
  exit 1
fi
if [[ -L .venv || ( -e .venv && ! -x .venv/bin/python ) ]]; then
  echo ".venv 폴더를 확인하세요. 다른 운영체제의 가상환경은 사용할 수 없습니다." >&2
  exit 1
fi
if [[ ! -x .venv/bin/python ]]; then
  "$python_bin" -m venv .venv
fi
.venv/bin/python -I -c 'import sys, platform; assert sys.prefix != sys.base_prefix and (3,11) <= sys.version_info[:2] <= (3,14) and platform.machine() == "arm64", "Use an arm64 Python virtual environment"'
.venv/bin/python -m pip install --disable-pip-version-check -r requirements.txt
.venv/bin/python -m pip check
.venv/bin/python -I -B scripts/install_macos_cli.py
bash scripts/bridge-mac.sh status
echo "설치 완료. 시작 명령은 bash scripts/bridge-mac.sh http 입니다."
