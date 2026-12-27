#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")/.."
if [[ ! -x .venv/bin/python ]]; then
  echo "먼저 bash scripts/setup-mac.sh 를 실행하세요." >&2
  exit 1
fi
if [[ $# -eq 0 ]]; then
  set -- http
fi
exec .venv/bin/python -B run_mcp.py "$@"
