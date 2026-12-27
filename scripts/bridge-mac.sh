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

if [[ -L .venv || ! -x .venv/bin/python ]]; then
  echo "먼저 bash scripts/setup-mac.sh 를 실행하세요." >&2
  exit 1
fi
if [[ $# -eq 0 ]]; then
  set -- http
fi
exec .venv/bin/python -I -X utf8 -B run_mcp.py "$@"
