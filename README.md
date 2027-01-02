# Codex Bridge MCP · Apple Silicon & Windows

Mac에서 Codex에 프로젝트 작업을 맡기거나 ChatGPT에서 자료 분석을 요청하는 1인용 MCP입니다. 두 실행 방식은 권한이 다릅니다. Claude Code나 기존 게이트웨이를 켜지 않아도 됩니다.

- **[Mac Codex에서 코딩·생성 워커 사용](docs/codex-workers.md)** — `codex-workers` 전용 stdio로 Dot GPT-6.2 Astra 또는 DeepSeek에 일을 맡깁니다. 실제 Codex CLI가 지정한 프로젝트에서 명령·패치·이미지 확인을 담당합니다. 작업 진행, 변경 파일, diff, 명령 결과를 조회하고 같은 워커로 이어갑니다. 별도 Codex CLI가 필요합니다.
- **[ChatGPT에서 멀티모달 위임](docs/multimodal.md)** — `http` 또는 기존 `stdio`로 첨부를 전송합니다. Dot 최대 네 명에게 공통·개별 자료를 나눠 주고 같은 작업자에게 수정본을 보낼 수 있습니다. 프로젝트 파일 접근·셸 실행 권한은 없습니다.

## 맥의 ChatGPT 앱에 한 번에 연결하기 (세션 모델 + MCP + 로컬 대시보드)

Apple Silicon 맥에 **새 로컬 대화를 지원하는 ChatGPT**가 설치되어 있다면 [터미널 설치 코드](scripts/install-chatgpt-mac.sh) 전체를 복사해 터미널에 한 번 붙여 넣고 실행하세요. Git, Homebrew, 시스템 Python, 별도 Codex CLI나 관리자 암호가 필요하지 않습니다. 구버전(`0800b1c`)에서 실행하면 기존 로그인과 상태 폴더를 보존한 채 바로 패치됩니다.

설치기는 전용 Python과 고정 버전의 브릿지를 확인하고, MCP 도구 7개·세션 모델 공급자(`127.0.0.1:8766`)·8개 모델 카탈로그·7개 테마 로컬 대시보드를 모두 검증한 뒤 같은 Mac의 [로컬 MCP·공급자 설정](https://learn.chatgpt.com/docs/extend/mcp)에 `codex-bridge`를 등록하고 LaunchAgent를 활성화합니다.

- **ChatGPT 맥 앱에서 세션 모델로 선택하기**: 앱의 **Settings → Model Providers → Codex Bridge**로 전환한 뒤 새 로컬 대화를 열면 모델 선택기에서 **Dot(GPT-6.3/6.2/6 Astra, GPT-6.2 Sol)** 4종과 **DeepSeek(Auto·Free·OpenDesign Go·OpenCode Go)** 4종을 세션 모델과 추론 수준별로 바로 고를 수 있습니다. 기본 OpenAI 공급자도 그대로 유지되어 언제든 돌아갈 수 있습니다.
- **로컬 대시보드 (`http://127.0.0.1:8766/`)**: 설치 후 브라우저로 자동 열리며, 7개 스킨(`아케이드 · 핑크`, `메탈 · 다이얼`, `패널 · 옐로`, `펄 · 프리즘`, `모던 · 뉴트럴`, `모던 · 오로라`, `클래식`)과 밝음/어두움 모드를 그대로 지원합니다. 대시보드에서 OpenDesign Go·OpenCode Go 키 연결과 실응답 검증, 5시간·7일 크레딧 한도 페어링, Dot 로그인, 실시간 요청 활동을 바로 관리할 수 있습니다.

이 설정은 로컬 Codex 호스트를 공유하는 클라이언트에 적용됩니다. 웹·클라우드 대화에 플러그인을 등록하지 않습니다. 유료 키 연결과 Dot 로그인은 선택 사항입니다. [설치 위치·설정 보존·문제 해결](docs/macos.md#chatgpt-앱-자동-등록)

## MacBook Air M2에서 수동으로 시작하기

Git과 Apple Silicon 네이티브 Python 3.11~3.14가 필요합니다. macOS 15 이상에서는 Homebrew로 `brew install python@3.12`를 실행할 수 있습니다. macOS 14 Sonoma에서는 [python.org](https://www.python.org/downloads/macos/)의 Python 3.14를 설치한 뒤 `/Applications/Python 3.14/Install Certificates.command`를 실행하세요. 터미널에서 `uname -m`이 `arm64`인지 확인하세요.

저장소와 상태 폴더는 `~/Documents`, `~/Desktop`, iCloud Drive 밖에 두세요. macOS 개인정보 보호 설정(TCC)이 GUI 클라이언트의 접근을 막거나 iCloud에 `auth.json`이 동기화될 수 있습니다. 아래 예시는 `~/Library/Application Support/Codex Bridge MCP`를 사용합니다.

```bash
git clone https://github.com/seo7678/codex-bridge-mcp-mac.git
cd codex-bridge-mcp-mac
export BRIDGE_MCP_HOME="$(cd "$HOME/Library/Application Support" && pwd -P)/Codex Bridge MCP"
bash scripts/setup-mac.sh
bash scripts/bridge-mac.sh doctor
bash scripts/bridge-mac.sh http
```

새 터미널에서도 같은 `BRIDGE_MCP_HOME`을 지정하세요. 설치 시 기존 `.venv`를 먼저 확인합니다. 처음에 Python을 직접 선택하려면 `BRIDGE_PYTHON=/opt/homebrew/bin/python3.12 bash scripts/setup-mac.sh`처럼 절대 경로를 넘기세요. `doctor`는 상태 폴더, 워커, 모듈, CLI와 TLS를 검사합니다. Dot 로그인과 유료 Go 설정은 선택 사항입니다.

무료 DeepSeek 서버는 `127.0.0.1:8765`에서 대기합니다. [Dot 로그인](docs/dot.md)은 `bash scripts/bridge-mac.sh dot-login [--reauth] [--no-browser]`으로 진행합니다. 대괄호 안은 선택 사항입니다. 유료 자동 전환을 허용하려면 `bash scripts/bridge-mac.sh http --with-go`로 시작해 전용 키를 입력하세요. 긴 `max`·`ultra` 작업 중 잠자기로 시간 제한 계산이 멈추지 않게 하려면 `caffeinate -i bash scripts/bridge-mac.sh http`를 사용하세요.

### Mac 설치 문제 해결

- 워커는 외부 서비스에 직접 HTTPS로 연결해야 합니다. 회사 프록시 환경변수는 자동으로 전달되지 않습니다. 사내 CA가 필요하면 `SSL_CERT_FILE` 또는 `SSL_CERT_DIR`을 설정하세요. Python 3.13 이상은 X.509 인증서 체인을 더 엄격하게 검사합니다.
- [OpenCode 1.19.6](https://github.com/anomalyco/opencode/releases/tag/v1.19.6)은 ZIP 해시, Mach-O arm64 형식과 버전을 검사한 뒤 전용 폴더에 설치합니다. 다시 받으려면 `.venv/bin/python -I -X utf8 -B scripts/install_macos_cli.py --force`를 실행하세요. 다른 실행 파일은 덮어쓰지 않습니다. Mac에서 전용 CLI가 없을 때 신뢰하는 PATH를 검색하려면 `BRIDGE_MCP_ALLOW_PATH_OPENCODE=1`을 명시하세요.
- Gatekeeper가 실행을 막으면 아래 명령으로 형식, 서명과 확장 속성을 확인하세요. `.venv`가 손상되거나 저장소를 옮겼다면 필요한 파일을 백업한 뒤 저장소 루트에서 `rm -rf .venv && bash scripts/setup-mac.sh`로 복구하세요. [Mac 진단 절차](docs/macos.md)

```bash
cli="${BRIDGE_MCP_HOME:-$PWD/.bridge-state}/bin/opencode"
/usr/bin/file "$cli"
/usr/bin/codesign --verify --strict --verbose=2 "$cli"
/usr/bin/xattr -l "$cli"
```

## 추론 수준 선택

| 대상 | `effort` 기본값 | 선택값 |
| --- | --- | --- |
| DeepSeek 자동·무료·OpenCode Go·OpenDesign Go | `max` | `low`, `high`, `max` |
| Dot(GPT-6.3/6.2/6 Astra · GPT-6.2 Sol) 세션·MCP | `middle` | `low`, `middle` 또는 `medium`, `high`, `xhigh`, `max`, `ultra` |

Dot의 `middle`은 요청할 때 `medium`으로 바뀝니다. DeepSeek는 자동 전환 후에도 같은 수준을 사용합니다. `bridge_result`의 `effort`는 서버가 요청한 값입니다. 제공자가 내부적으로 사용한 연산량을 측정하지는 않습니다.

ChatGPT에서 “딥시크 자동으로 high 수준에서 이 글을 요약해 줘” 또는 “Dot 6.2로 네 관점에서 병렬 검토해 줘. 각 수준은 low, middle, high, max로 해 줘”처럼 요청하세요. 아래는 `dot_astra_parallel`에 넘길 인수 예시입니다.

```json
{
  "prompts": ["비용을 검토해 줘", "일정을 검토해 줘", "품질을 검토해 줘", "위험을 검토해 줘"],
  "effort": ["low", "middle", "high", "max"]
}
```

모두 같은 수준으로 실행할 때는 `"effort": "high"`처럼 값 하나만 지정하세요. 목록의 길이가 질문 수와 다르면 전체를 보내지 않습니다.

## Mac Codex에서 프로젝트에 직접 작업하기

위 설치 후 [워크스페이스 등록과 검증](docs/codex-workers.md)을 따르세요. `http`를 시작할 필요는 없습니다. **Codex에서 연 프로젝트**의 `.codex/config.toml`에 브릿지 실행기, 프로젝트, Codex CLI의 절대 경로를 등록합니다. `worker_status`로 폴더를 확인하고, 예를 들어 “Dot 워커로 실패 테스트를 재현하고 수정한 뒤 다시 실행해. 실제 diff와 실행 결과를 보여 줘”라고 요청합니다. 쓰기 권한은 서버의 `--allow-write`와 요청의 `write: true`가 모두 필요합니다.

## ChatGPT·일반 stdio 도구

| 도구 | 동작 |
| --- | --- |
| `deepseek_auto` | 기본 경로입니다. OpenCode Free를 먼저 시도하고, 전환 조건과 설정이 맞으면 OpenDesign Go로 같은 질문을 한 번 보냅니다. |
| `deepseek_free` | 무료 레인만 씁니다. 실패하면 종료합니다. |
| `opendesign_go` | OpenDesign Go에 직접 보냅니다. 유료 사용을 허용한 서버에서 `confirm_paid: true`가 필요합니다. |
| `dot_astra` | 새 스레드 또는 지정한 `session_id`의 Dot 작업자에게 한 건을 보냅니다. |
| `dot_astra_parallel` | 서로 독립적인 질문 2~4개를 각기 다른 Dot 스레드에서 동시에 처리합니다. |
| `bridge_status` | 로컬 설정, 자동 전환 여부, 현재 작업 수를 확인합니다. `include_quota: true`로 [OpenDesign Go의 5시간·7일 사용량과 잔여 한도](docs/deepseek.md#opendesign-go-한도-조회)를 함께 조회합니다. |
| `bridge_result` | 작업 ID로 상태와 답변을 조회합니다. 모델을 다시 호출하지 않습니다. |

## Windows에서 시작하기

PowerShell에서 새 저장소의 루트로 이동합니다. 아래 예시는 Python 3.12 기준입니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m bridge_mcp status
```

1. **OpenCode Free**는 [공식 OpenCode CLI 1.19.6](https://github.com/anomalyco/opencode/releases/tag/v1.19.6)이 필요합니다. 독립 실행 파일을 `.bridge-state\bin\opencode.exe`에 두거나 PATH에 설치합니다. 원본 브릿지 폴더에는 연결하지 않습니다. Git에는 실행 파일을 포함하지 않습니다.
2. **Dot Astra**를 쓰려면 `.\.venv\Scripts\python.exe -m bridge_mcp dot-login`을 실행해 별도 브라우저에서 직접 로그인합니다. [계정과 원격 스레드 처리](docs/dot.md)를 먼저 확인하세요.
3. **DeepSeek 자동 전환**을 쓰려면 다음 명령으로 시작합니다. 키는 터미널의 가려진 입력창에 한 번 입력합니다. 서버를 종료하면 다시 입력해야 합니다.

```powershell
.\.venv\Scripts\python.exe -m bridge_mcp http --with-go
```

`--with-go`는 OpenDesign Go 구독량이나 충전 잔액의 사용을 허용합니다. **텍스트만 있는 새 요청은 자동 전환 시 매번 확인하지 않고 질문 전체를 OpenDesign에도 보냅니다.** 첨부나 첨부 이력을 유료로 보내려면 그 요청에 `allow_paid_files: true`가 필요합니다. 무료 사용만 원하면 관련 환경변수를 설정하지 않은 상태로 `http`만 실행합니다. 자세한 조건과 무인 실행 방법은 [DeepSeek 설정](docs/deepseek.md)에 있습니다.

## 웹 ChatGPT 및 다른 클라이언트 연결

HTTP 모드의 기본 주소는 `http://127.0.0.1:8765/mcp`입니다. 이 주소는 PC 안에서만 열립니다. 신뢰하는 사용자 혼자 쓰는 컴퓨터에서 실행하세요. 기본 HTTP 모드는 로컬 프로그램을 인증하지 않으므로 다른 사용자와 공유하는 PC에서 유료 레인을 켜지 마세요.

- **공개 HTTPS로 직접 연결**하려면 [OAuth와 HTTPS 설정](docs/chatgpt.md)을 따르세요. 단일 소유자와 지정 클라이언트만 허용합니다. 설정을 마친 뒤 [ChatGPT 플러그인](https://chatgpt.com/plugins)에서 `+ → Add custom MCP server`로 들어가 `https://내도메인/mcp`를 등록합니다. 로컬 무인증 주소를 인터넷으로 포워딩하면 안 됩니다.
- **공개 주소 없이 연결**하려면 [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)을 사용할 수 있습니다. 개인 전용 터널에 `tunnel-client`를 연결하고, 로컬 대상으로 위 HTTP 주소를 지정합니다. 터널 사용 권한이 있는 계정은 이 서버의 모델도 사용할 수 있으므로 공유 터널을 사용하지 마세요. ChatGPT에서 연결 방식으로 `Tunnel`을 선택합니다. 전용 터널과 런타임 자격 증명은 직접 준비해야 합니다.
- **로컬 stdio 클라이언트**에서는 아래 예시의 절대 경로를 바꿉니다. 이 구성은 로컬에서 실행되는 클라이언트용입니다. ChatGPT의 서버 URL 칸에 붙여 넣지 마세요.

Mac에서는 `bash scripts/bridge-mac.sh stdio`를 사용합니다. GUI 앱에는 저장소에서 `pwd -P`로 확인한 실제 경로와 설치 때의 `BRIDGE_MCP_HOME`을 입력하세요. JSON 안에서는 `~`와 `$HOME`을 직접 풀어 써야 합니다.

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

Windows에서는 `.\.venv\Scripts\python.exe -B run_mcp.py stdio`를 사용합니다.

```json
{
  "mcpServers": {
    "codex-bridge": {
      "command": "C:/path/to/codex-bridge-mcp/.venv/Scripts/python.exe",
      "args": ["C:/path/to/codex-bridge-mcp/run_mcp.py", "stdio"]
    }
  }
}
```

[공식 연결 가이드](https://developers.openai.com/plugins/deploy/connect-chatgpt)를 참고하세요. 등록 후 도구 7개가 표시되는지 확인하고 새 대화에서 먼저 “브릿지 상태만 확인해 줘”라고 요청합니다. 이후 “DeepSeek 자동으로 이 문장을 요약해 줘” 또는 “Dot Astra 4병렬로 이 제안을 비용, 일정, 품질, 운영 관점에서 각각 검토해 줘”처럼 요청합니다.

## ChatGPT·일반 stdio 호출 규칙

- 한 질문은 최대 32,000자입니다. [첨부·후속 질문·파일 반환](docs/multimodal.md)은 기존 7개 도구의 선택 인수로 사용합니다. ChatGPT에서는 도구 목록을 새로 고치세요. 임의의 로컬 경로, 명령, 계정 변경이나 다른 대화 열람은 지원하지 않습니다. 질문과 첨부에 자격 증명을 포함하지 마세요.
- 제출 결과의 `job_ids` 순서는 입력 순서와 같습니다. 각 ID를 `bridge_result`의 `job_id`로 전달합니다. `running`이면 같은 ID로 다시 조회합니다. 한 번에 0~15초 동안 기다릴 수 있습니다.
- 완료 결과에서 `provider`로 실제 사용한 경로를, `fallback_reason`으로 전환 사유를 확인합니다. 12,000자보다 긴 답변은 `next_offset`이 `null`일 때까지 해당 값을 다음 요청의 `offset`에 넣습니다.
- 한 프로세스가 동시에 최대 4건을 실행합니다. 한도를 넘으면 일괄 요청 전체를 거절합니다. 프로세스 메모리에 최대 64건을 보관하고 완료 후 30분이 지나거나 서버를 재시작하면 사라집니다. HTTP는 한 프로세스로 실행하세요. 원격 서비스의 보관 정책은 별도입니다.
- 전용 상태 폴더의 기본값은 저장소 아래 `.bridge-state`입니다. 별도 위치를 쓰려면 `BRIDGE_MCP_HOME`에 새 절대 경로를 지정합니다. 상태 폴더에는 로그인 정보와 CLI 캐시가 생길 수 있습니다. 공유하거나 Git에 추가하지 마세요.

## 검증과 출처

Mac에서는 저장소 루트에서 다음 명령을 실행합니다.

```bash
.venv/bin/python -B -m unittest discover -s tests -v
```

Windows PowerShell에서도 같은 테스트를 실행할 수 있습니다.

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
```

테스트는 외부 계정 없이 로컬 stdio와 Streamable HTTP, OAuth 검증, 자동 전환, 병렬 처리, 제공자 응답 해석을 확인합니다. CI는 macOS 15에서 Python 3.11~3.14, macOS 26에서 3.12와 3.14를 검사합니다. 두 OS의 3.12 작업에는 [실제 Codex CLI 검사](docs/codex-workers.md)도 있습니다. 원격 모델의 응답만 고정하고 프로젝트 수정·명령·이미지·이어하기는 로컬에서 실행합니다. macOS 14 호환성, 실제 계정 로그인과 원격 호출은 실물 Mac에서 별도로 확인해야 합니다.

`vendor/bridge`는 원본 `85448d05` 당시 작업 트리에서 OpenDesign 구현을 포함해 필요한 파일 50개를 복사한 뒤 이 저장소에서 Dot 모델과 추론 수준 처리 부분을 수정한 것입니다. 이후 번들 Codex 계정 풀에 우선순위 `99`를 최후순위로 처리하는 규칙을 반영했습니다. `codex-workers`는 이 풀에 개인 계정을 등록하거나 자동으로 가져오지 않습니다. 원본 Git 이력, 연구 자료, 개인 터널 설정, 인증 저장소와 실행 기록은 배포하지 않습니다. [복사본의 제3자 고지](vendor/bridge/THIRD_PARTY_NOTICES.md)를 참고하세요.
