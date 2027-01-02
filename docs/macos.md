# Apple Silicon에서 설치하고 실행하기

## ChatGPT 앱 자동 등록

[설치 코드](../scripts/install-chatgpt-mac.sh)를 처음부터 마지막 줄까지 복사해 Apple Silicon 맥 터미널에서 한 번 실행하세요. `/Applications` 또는 `~/Applications`에서 `codex://` 로컬 대화를 지원하는 ChatGPT를 찾습니다. 앱 서명을 확인하지 못하거나 구형 앱만 있으면 설정을 바꾸지 않고 중단합니다.

- `~/Library/Application Support/Codex Bridge Desktop`에 [arm64 CPython 3.12.16](https://github.com/astral-sh/python-build-standalone/releases/tag/20261215)과 [브릿지 8535625](https://github.com/seo7678/codex-bridge-mcp-mac/tree/8535625a7f4a973123657d650e295f59794eebdc)를 SHA-256으로 대조해 설치합니다. 설치기가 저장소 최신판을 임의로 따라가지는 않습니다. 최초에는 GitHub 및 PyPI 접속이 필요합니다.
- MCP 서버(`mcp_servers.codex-bridge`)와 ChatGPT 맥 앱 세션 모델 공급자(`model_providers.codex-bridge`)를 함께 등록하고, `com.codex-bridge-mcp.provider` LaunchAgent를 구성한 뒤 로컬 대시보드(`http://127.0.0.1:8766/`)와 ChatGPT 앱을 엽니다. 구버전(`0800b1c`)에서 업그레이드할 때 기존 Dot 로그인과 OpenDesign 한도 연결을 보존합니다.
- 상태는 기본 `~/Library/Application Support/Codex Bridge MCP` 또는 지정한 `BRIDGE_MCP_HOME`에 둡니다. 기존 설치의 계정 파일을 복사하지 않습니다. 무료 경로를 확인하되 모델을 호출하지 않으며, 유료 전환과 프로젝트 쓰기를 활성화하지 않습니다.
- [로컬 호스트 공용 설정](https://learn.chatgpt.com/docs/extend/mcp)은 기본 `~/.codex/config.toml`입니다. GUI에 `CODEX_HOME`을 지정했다면 그 위치를 사용합니다. 기존 설정은 전용 설치 폴더에 `config-before-*.toml`로 백업합니다. 비공개로 보관하세요. 같은 등록은 중복하지 않고, 이름이 겹치는 다른 설정은 보존하고 중단합니다. 해제할 때는 MCP 서버 목록에서 `codex-bridge`만 제거하세요.
- `bridge_status`까지 통과한 다음 ChatGPT에 [새 로컬 대화](https://learn.chatgpt.com/docs/reference/commands)를 요청합니다. 확인 문장은 입력만 됩니다. 앱에서 보낸 뒤 `bridge_status` 도구 응답이 보여야 앱 연결까지 확인한 것입니다. 이미 실행 중인 앱에서 서버가 보이지 않을 때만 진행 중인 작업을 마친 뒤 ChatGPT를 다시 여세요. 워크스페이스 제한은 그대로 적용됩니다.

## 수동 설치 전 확인

Git과 네이티브 arm64 Python 3.11~3.14를 준비하세요. `uname -m`이 `x86_64`라면 Rosetta를 끄고 터미널을 다시 여세요.

- macOS 15 이상에서 Homebrew를 쓰면 `brew install python@3.12`로 설치할 수 있습니다.
- macOS 14 Sonoma에서는 [python.org의 macOS 설치 파일](https://www.python.org/downloads/macos/)로 Python 3.14를 설치한 뒤 Finder에서 `/Applications/Python 3.14/Install Certificates.command`를 실행하세요.

저장소와 상태 폴더를 `~/Documents`, `~/Desktop`, iCloud Drive(`~/Library/Mobile Documents`)에 두지 마세요. macOS 개인정보 보호 설정(TCC) 때문에 GUI 앱에서 파일을 못 읽거나 `auth.json`이 클라우드로 동기화될 수 있습니다. 다른 컴퓨터의 `.venv`나 로그인 파일을 복사하지 마세요.

```bash
git clone https://github.com/seo7678/codex-bridge-mcp-mac.git
cd codex-bridge-mcp-mac
export BRIDGE_MCP_HOME="$(cd "$HOME/Library/Application Support" && pwd -P)/Codex Bridge MCP"
bash scripts/setup-mac.sh
```

`BRIDGE_MCP_HOME`의 기본값은 저장소의 `.bridge-state`입니다. 위처럼 별도 경로를 쓰면 새 터미널에서도 설치·로그인·실행 전에 같은 값을 지정하세요. 본인 소유인 전용 절대 경로를 사용하세요. 홈 폴더 자체, 심볼릭 링크로 만든 상태 폴더, 그룹이나 다른 사용자가 쓸 수 있는 폴더는 거부합니다.

설치 스크립트는 기존 `.venv`를 먼저 검사해 재사용합니다. 없으면 Python 3.12, 3.13, 3.14, 3.11 순으로 찾습니다. 직접 고르려면 첫 설치 때 아래처럼 실행 파일의 절대 경로를 지정하세요. 지정한 Python이 잘못되면 설치를 중단합니다.

```bash
BRIDGE_PYTHON=/Library/Frameworks/Python.framework/Versions/3.14/bin/python3.14 bash scripts/setup-mac.sh
```

## 실행과 진단

| 작업 | 명령 |
| --- | --- |
| 로컬 대시보드 열기 (7개 스킨) | `bash scripts/bridge-mac.sh dashboard` |
| ChatGPT 맥 앱 MCP·세션 공급자 등록 | `bash scripts/bridge-mac.sh register-chatgpt` |
| 세션 공급자 상태 · 중지 | `bash scripts/bridge-mac.sh provider-status` · `provider-stop` |
| OpenDesign Go · OpenCode Go 키 연결 | `bash scripts/bridge-mac.sh opendesign-key` · `opencode-go-key` |
| 설치 상태 진단 | `bash scripts/bridge-mac.sh doctor` |
| 계정 및 추론 설정 확인 | `bash scripts/bridge-mac.sh status` |
| [OpenDesign 한도 연결](deepseek.md#opendesign-go-한도-조회) | `bash scripts/bridge-mac.sh quota-login` |
| 사용량·잔여 한도·초기화·만료 확인 | `bash scripts/bridge-mac.sh status --quota` |
| 이 MCP의 한도 조회 연결 해제 | `bash scripts/bridge-mac.sh quota-disconnect` |
| [Dot 로그인](dot.md)과 선택 옵션 | `bash scripts/bridge-mac.sh dot-login [--reauth] [--no-browser]` |
| 로컬 HTTP 실행 | `bash scripts/bridge-mac.sh http` |
| OpenDesign 유료 자동 전환 포함 | `bash scripts/bridge-mac.sh http --with-go` |
| 포트 변경 | `bash scripts/bridge-mac.sh http --port 8877` |
| 로컬 표준 입출력 | `bash scripts/bridge-mac.sh stdio` |
| 외부 모델 호출 없이 테스트 | `.venv/bin/python -B -m unittest discover -s tests -v` |

설치 마지막 단계인 `doctor`는 상태 폴더, 워커 시작, 모듈 로딩, CLI와 TLS를 검사해 JSON을 출력합니다. 정상이면 종료 코드가 0이고 문제가 있으면 1입니다. Dot 미로그인과 유료 Go 비활성화는 정상입니다. `status`는 로컬 설정을 보여 줍니다. 실제 계정 권한은 모델을 호출할 때 확인할 수 있습니다.

긴 `max`·`ultra` 요청 중 Mac이 잠들면 경과 시간을 재는 단조 시계도 멈춰 시간 제한이 늦게 적용될 수 있습니다. 터미널을 열어 두고 `caffeinate -i bash scripts/bridge-mac.sh http`로 실행하면 유휴 상태에서 잠자기에 들어가는 것을 방지합니다.

## GUI 앱과 로컬 stdio

저장소에서 `pwd -P`와 `printf '%s\n' "$BRIDGE_MCP_HOME"`으로 실제 경로를 확인하세요. 아래 JSON의 두 경로를 바꾸세요. GUI 클라이언트는 터미널의 환경변수를 상속하지 않을 수 있습니다. `~`나 `$HOME` 대신 절대 경로를 넣으세요.

```json
{
  "mcpServers": {
    "codex-bridge": {
      "command": "/bin/bash",
      "args": ["/Users/yourname/codex-bridge-mcp-mac/scripts/bridge-mac.sh", "stdio"],
      "env": {
        "BRIDGE_MCP_HOME": "/Users/yourname/Library/Application Support/Codex Bridge MCP"
      }
    }
  }
}
```

웹 ChatGPT에 연결할 때는 [HTTPS와 OAuth 설정](chatgpt.md) 또는 [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)을 사용하세요. 로컬 무인증 HTTP 포트를 인터넷에 그대로 열지 마세요.

## 설치가 중단될 때

**가상환경** — pip만 빠졌다면 `.venv/bin/python -I -m ensurepip --upgrade` 후 설치를 다시 실행하세요. 저장소를 옮겼거나 Intel용 Python으로 만든 경우에는 필요한 파일을 백업한 뒤 저장소 루트에서 `rm -rf .venv && bash scripts/setup-mac.sh`를 실행하세요. 스크립트는 기존 환경을 자동 삭제하지 않습니다.

**네트워크와 인증서** — 설치에는 패키지 저장소와 GitHub 릴리스에 대한 HTTPS 접근이 필요합니다. 워커에는 회사 프록시 환경변수가 자동 전달되지 않으므로 외부 서비스에 직접 HTTPS로 연결할 수 있어야 합니다. 사내 인증 기관을 신뢰해야 한다면 관리자가 제공한 CA 묶음 파일을 `SSL_CERT_FILE`에, 또는 해시로 구성된 CA 디렉터리를 `SSL_CERT_DIR`에 절대 경로로 지정하세요. GUI에서는 위 `env`에도 추가하세요. Python 3.13 이상은 X.509 검사가 더 엄격하므로 인증서 체인 오류가 계속되면 관리자가 배포한 인증서를 확인하세요.

**OpenCode** — [공식 1.19.6 릴리스](https://github.com/anomalyco/opencode/releases/tag/v1.19.6)의 ZIP 해시와 실행 파일 형식·버전을 확인한 뒤 상태 폴더의 `bin/opencode`에 설치합니다. 재설치 시 `bin/opencode.manifest.json`과 실행 파일을 대조합니다. 아래 명령은 캐시를 무시하고 다시 검증합니다. 다른 실행 파일이 이미 있으면 보존하고 중단합니다.

```bash
.venv/bin/python -I -X utf8 -B scripts/install_macos_cli.py --force
bash scripts/bridge-mac.sh doctor
```

전용 CLI가 없을 때 신뢰하는 PATH에서 찾도록 허용하려면 실행 환경에 `BRIDGE_MCP_ALLOW_PATH_OPENCODE=1`을 지정하세요. Gatekeeper나 코드 서명 오류가 의심되면 남아 있는 실행 파일의 형식, 서명과 확장 속성을 확인하세요. 설치기는 격리 속성을 제거하거나 파일에 다시 서명하지 않습니다.

```bash
cli="${BRIDGE_MCP_HOME:-$PWD/.bridge-state}/bin/opencode"
/usr/bin/file "$cli"
/usr/bin/codesign --verify --strict --verbose=2 "$cli"
/usr/bin/xattr -l "$cli"
```

## 검증 범위

GitHub Actions는 macOS 15의 Python 3.11~3.14와 macOS 26의 3.12·3.14에서 설치, 재설치, 로컬 프로토콜과 프로세스 종료를 검사합니다. macOS 14에서의 동작, 실제 Dot 로그인, 유료 전환과 원격 모델 호출은 실물 Mac에서 별도로 검증해야 합니다.
