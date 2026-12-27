# Apple Silicon에서 설치하고 실행하기

공유받은 사람은 저장소만 복제하고 각자 본인의 계정으로 로그인합니다. `.bridge-state`나 `.venv`를 다른 컴퓨터에서 복사하지 마세요. 작업 폴더는 클라우드 동기화 폴더를 피하고 본인만 접근할 수 있는 곳을 선택하세요.

## 설치 전 확인

```bash
uname -m
git --version
python3.12 -c 'import platform; print(platform.machine())'
```

첫 줄과 마지막 줄은 `arm64`여야 합니다. `x86_64`가 나오면 터미널을 Rosetta 없이 다시 열고 Apple Silicon용 Python을 사용하세요. Python 3.12를 권장합니다. 설치 스크립트는 Python 3.11~3.14에서 네이티브 인터프리터를 찾습니다.

GitHub의 비공개 저장소에서는 초대받은 계정으로 인증해야 합니다. GitHub CLI를 이미 사용한다면 `gh repo clone seo7678/codex-bridge-mcp-mac`으로 복제할 수도 있습니다.

## 자주 쓰는 명령

저장소 최상위에서 실행하세요.

| 작업 | 명령 |
| --- | --- |
| 최초 설치 | `bash scripts/setup-mac.sh` |
| 계정 및 추론 설정 확인 | `bash scripts/bridge-mac.sh status` |
| Dot 전용 로그인 | `bash scripts/bridge-mac.sh dot-login` |
| 로컬 HTTP 실행 | `bash scripts/bridge-mac.sh http` |
| OpenDesign 유료 자동 전환 포함 | `bash scripts/bridge-mac.sh http --with-go` |
| 포트 변경 | `bash scripts/bridge-mac.sh http --port 8877` |
| 외부 모델 호출 없이 테스트 | `.venv/bin/python -B -m unittest discover -s tests -v` |

설치 시 [공식 릴리스](https://github.com/anomalyco/opencode/releases/tag/v1.19.6)에서 `opencode-darwin-arm64.zip`을 받습니다. 다운로드 파일의 해시가 다르거나 설치 위치에 다른 실행 파일이 있으면 중지합니다. 실행 파일은 `.bridge-state/bin/opencode`에 저장됩니다. 환경변수 `BRIDGE_MCP_HOME`을 쓰려면 설치와 실행 모두 동일한 전용 절대 경로를 지정하세요. 다른 브릿지의 상태 경로를 재사용하지 마세요.

## 로컬 stdio 클라이언트

클라이언트 설정에는 실제 저장소 경로를 입력하세요. `pwd -P`로 절대 경로를 확인할 수 있습니다. 이 실행기는 별도 터미널 활성화나 셸 프로필에 의존하지 않습니다.

```json
{
  "mcpServers": {
    "codex-bridge": {
      "command": "/bin/bash",
      "args": ["/Users/yourname/codex-bridge-mcp-mac/scripts/bridge-mac.sh", "stdio"]
    }
  }
}
```

ChatGPT에 연결할 때는 [HTTPS와 OAuth 설정](chatgpt.md) 또는 [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)을 사용하세요. 로컬 무인증 HTTP 포트를 인터넷에 그대로 열지 마세요.

## 확인해야 할 사항

- 로그인은 이 Mac에서 직접 진행합니다. 브라우저가 열리면 Dot 사용 권한이 있는 계정을 선택하세요. 로그인 중에는 포트 1455가 필요합니다.
- `status`는 파일과 설정만 검사합니다. 로그인 성공이나 모델 사용 가능 여부를 보장하지 않습니다. `bridge_result`의 `provider`와 `effort`에서 실제로 요청한 대상과 추론 수준을 확인하세요.
- Mac이 잠자기에 들어가거나 터미널을 닫으면 연결이 중단될 수 있습니다. 작업 중에는 서버를 실행한 터미널을 열어 두세요.
- 저장소에서 수동 실행하는 GitHub Actions 검사는 [GitHub 호스팅 macOS ARM64 실행기](https://docs.github.com/en/actions/reference/runners/github-hosted-runners)에서 설치와 로컬 프로토콜을 확인합니다. 로그인, 결제, 원격 모델 호출은 수행하지 않습니다.
