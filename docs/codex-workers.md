# Mac Codex에서 직접 코딩·생성·검증 맡기기

`codex-workers`는 **작업할 프로젝트를 미리 지정하는 로컬 stdio 서버**입니다. Mac의 상위 Codex가 이 서버의 도구로 워커를 부르고, 워커마다 별도 `codex exec`가 실제 작업을 수행합니다. 기존 `http`와 `stdio`의 [첨부 질의 도구](multimodal.md)에는 이 권한이 없습니다.

상위 Codex의 기본 모델을 바꾸거나 내장 `spawn_agent` 메뉴에 모델을 추가하지 않습니다. [Codex 서브에이전트](https://learn.chatgpt.com/docs/agent-configuration/subagents)가 상위 제공자 설정을 물려받기 때문에, 별도 프로필에서 [Responses 제공자](https://learn.chatgpt.com/docs/config-file/config-reference)를 지정합니다. 워커는 상위 앱의 모든 MCP·플러그인·전역 훅을 물려받지 않습니다.

## 1. 등록 전 확인

[Mac 설치](../README.md)와 원하는 레인 설정을 마친 뒤, Mac 터미널에서 `command -v codex`와 `codex --version`을 확인합니다. 브릿지 설치는 Codex 자체를 설치하지 않습니다. 개발 중 검증한 CLI 프로토콜은 `0.179.0`입니다. 워커는 `--strict-config`, 이름 있는 권한 프로필, `--no-subagents`, `exec resume`, 사용자 정의 모델 카탈로그를 사용합니다. 다른 버전은 아래 로컬 검사를 먼저 실행하세요.

- 작업할 폴더, 브릿지 설치 폴더, `BRIDGE_MCP_HOME`은 분리합니다. 작업 폴더에 브릿지 상태나 실행 파일을 두지 마세요. 브릿지 저장소나 사용자 홈 전체를 대상으로 지정할 수 없습니다.
- 워커 명령은 승인 요청 없이 **등록된 권한 안에서** 실행됩니다. 상위 앱에서 매 셸 명령마다 확인하는 구조가 아닙니다. 비밀값이나 개인 파일을 뺀 신뢰할 수 있는 프로젝트를 선택하세요. Git 명령을 사용하려면 `.git` 디렉터리가 그 안에 있는 독립 체크아웃을 사용하세요. 연결된 worktree의 외부 Git 저장소에는 읽기 권한을 자동으로 부여하지 않습니다. 이때도 파일 비교는 Git 없이 동작합니다.
- 선택한 모델에 작업 지시, 프로젝트 지침·경로, 지정 첨부, 워커가 읽은 코드 및 명령·이미지 결과가 전달됩니다. 파일 이름 필터는 비밀 검색기가 아닙니다. 모델 호출 한 번으로 끝나지 않으며, 도구를 실행할 때마다 이력이 다시 전송될 수 있습니다.

## 2. 해당 프로젝트에만 연결

아래를 **작업 대상 프로젝트**의 `.codex/config.toml`에 추가합니다. 예시 경로 네 곳을 실제 절대 경로로 바꿉니다. 셸 변수나 `~`에 의존하지 않습니다. 개인 경로가 든 설정을 저장소에 공개하지 마세요. 기존 설정 파일은 덮어쓰지 않습니다.

```toml
[mcp_servers.project_workers]
command = "/bin/bash"
args = [
  "/Users/me/tools/codex-bridge-mcp-mac/scripts/bridge-mac.sh", "codex-workers",
  "--workspace", "/Users/me/src/my-project",
  "--codex", "/opt/homebrew/bin/codex",
  "--allow-write"
]

[mcp_servers.project_workers.env]
BRIDGE_MCP_HOME = "/Users/me/Library/Application Support/Codex Bridge MCP"
```

읽기 전용이면 `"--allow-write"` 줄을 뺍니다. 설정을 검토한 뒤 **신뢰한 프로젝트**에서 Codex를 다시 열고 다음처럼 요청합니다. `worker_status`의 `workspace`가 상위 프로젝트와 다르면 작업을 시작하지 마세요. 프로젝트 로컬 설정을 읽지 않는 클라이언트에서 일반 HTTP 서버 주소로 대체하면 안 됩니다.

> project_workers의 worker_status로 폴더와 레인을 확인해. 일치하면 Dot 워커에 실패 테스트 재현, 최소 수정, 테스트 재실행을 맡겨. 끝나면 작업자가 말한 결론과 실제 명령 종료 코드, 변경 파일, diff를 대조해 줘.

[OpenDesign Go 한도 조회](deepseek.md#opendesign-go-한도-조회)를 연결했다면 `worker_status`에 `{"include_quota":true}`를 전달해 `lanes.opendesign_go.billing`에서 5시간·7일 잔여량과 초기화 시각을 확인할 수 있습니다. 인수 없이 실행하면 로컬 상태만 확인합니다.

## 3. 작업 예시

상위 Codex가 호출할 MCP 인수입니다. `paths`는 등록한 프로젝트 기준 파일 이름으로, 존재하는 자료만 넣습니다. 경로를 프롬프트에 적는 것과 달리 첨부 변환 결과를 첫 모델 입력부터 제공합니다.

```json
{"name":"worker_start","arguments":{"lane":"dot_astra","effort":"high","write":true,"prompt":"요구사항과 화면을 대조해 구현을 고치고 테스트해. 결과 PNG를 생성한 뒤 view_image로 직접 검증해.","paths":["spec.pdf","before.png"]}}
```

- `lane`: `dot_astra`([Dot GPT-6.2 Astra](dot.md)), `opencode_free`([DeepSeek 무료](deepseek.md)), `opendesign_go`(유료). 레인과 추론 수준은 세션에 고정되며 자동 유료 전환이 없습니다. Go는 서버의 전용 키·허용 설정과 **매 지시**의 `confirm_paid: true`가 필요합니다. 한 지시에서 도구 결과를 처리하는 여러 모델 호출이 발생합니다.
- `paths` 다음에 `inline_files`도 받을 수 있습니다. [일반 첨부와 같은 형식·한도](multimodal.md)입니다. PDF는 텍스트와 쪽별 이미지, 동영상은 표본 프레임, 오디오는 로컬 전사입니다. 파일에서 뽑은 이미지는 Codex의 `--image`로 보내며 CLI가 크기나 인코딩을 바꿀 수 있습니다. 이후 워커가 직접 `view_image`를 요청하면 프로젝트 파일을 읽은 Codex가 픽셀을 다음 모델 입력에 넣습니다. 일반 Dot의 `image_tool`과 다릅니다.
- `worker_start`는 `job_id`와 `session_id`를 반환합니다. 최대 네 작업, **한 프로젝트의 쓰기는 한 번에 한 건**입니다. 같은 상태 디렉터리를 사용하는 서버 간에도 쓰기 잠금을 검사합니다. 읽기 작업은 병렬로 가능합니다. 병렬 수정이 필요하면 독립 체크아웃마다 별도 서버를 등록합니다. 자동 병합하지 않습니다.

예시 `job_id`와 `session_id`를 반환된 값으로 바꾸세요.

```json
{"name":"worker_result","arguments":{"job_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","wait_seconds":10,"part":"actions"}}
```

`running`이면 같은 작업을 조회합니다. `part`는 `answer`(기본), `actions`(명령·경로·결과 발췌, 4개씩), `diff`(실제 전후 파일 비교)입니다. 각 부분의 `next_offset`을 다음 `offset`으로 사용합니다. `model_steps`, `last_action`, `files`, `failed_actions`, `nonzero_exits`, `incomplete`도 확인합니다. **`done`은 모델 턴이 끝났다는 뜻입니다.** 실패를 재현한 뒤 고친 경우에도 과거의 실패 기록과 `needs_review`가 남을 수 있습니다. 테스트 통과 여부는 해당 명령과 출력으로 판정하세요.

```json
{"name":"worker_artifact","arguments":{"job_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","index":0}}
```

`files`의 0부터 시작하는 번호로 현재 파일의 크기와 SHA-256을 다시 대조합니다. 실제 생성물은 프로젝트에 있고, 지원하는 정적 PNG/JPEG/WebP는 MCP 이미지 블록도 반환합니다. 임의 경로나 외부 URL을 입력받지 않습니다. 삭제·변경된 파일은 미리보기를 거절합니다. 일반 응답의 인라인 데이터 URL 한도를 적용하지 않습니다.

```json
{"name":"worker_continue","arguments":{"session_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","prompt":"바뀐 기준에 맞게 수정하고 같은 테스트를 다시 실행해.","paths":["revised.png"]}}
```

`worker_continue`는 같은 Codex 스레드를 재개하고 새 `job_id`를 반환합니다. 같은 워커에 진행 중인 작업이 있으면 거절합니다. `worker_close`에 `session_id`를 보내면 진행 중인 작업을 중단하고 전용 프로필을 정리합니다. **이미 쓴 파일은 실패·취소·종료 시에도 자동으로 되돌리지 않습니다.** `error`이면 남은 변경과 도구 결과를 먼저 확인하세요. 지시 한 건의 모델 호출 64회(`step_limit`)·도구 호출 128회(`tool_limit`) 또는 제공자 한도(`rate_limited`, OpenCode 무료의 `free_quota`)에 도달했거나, 잘못된 모델 응답(`invalid_response`) 또는 실행 전 거절된 도구 인수(`invalid_tool`) 때문에 멈춘 경우, 저장된 스레드가 확인되면 `can_continue: true`입니다. 이때만 같은 `session_id`로 **새 지시**를 보낼 수 있습니다. 자동 재시도는 하지 않습니다.

## 권한·기록 범위

- 전용 `CODEX_HOME`과 짧게 열리는 `127.0.0.1` 임의 포트, 턴별 인증값을 사용합니다. 상위 Codex의 인증 파일이나 제공자 키를 작업 셸에 전달하지 않습니다. 네트워크·권한 상승·하위 위임을 요청할 수 없고, 도구는 `exec_command`, `write_stdin`, `view_image` 및 쓰기 모드의 `apply_patch`만 전달합니다. 실제 파일·명령 통제는 설치된 Codex의 OS 샌드박스가 담당합니다. 샌드박스 초기화 거부 시 권한을 풀지 말고 중단합니다.
- 셸의 `HOME`과 `TMPDIR`은 같은 세션 전용 임시 디렉터리입니다. 워커는 이곳의 중간 이미지를 `view_image`로 확인할 수 있습니다. `worker_artifact`로 받을 최종 파일은 프로젝트 안에 저장하세요. `build/`, `dist/`도 비교 대상입니다.
- 세션 최대 16개, 유휴 30분, 완료 기록 최대 64건·30분입니다. `worker_close`, 정상 종료 및 macOS의 SIGTERM·SIGHUP 처리 시 해당 서버가 만든 프로필을 정리합니다. 서버가 강제 종료되거나 전원이 끊기면 전용 상태 폴더에 임시 프로필이 남을 수 있습니다. 상위 서버를 재시작하면 핸들을 재사용할 수 없습니다. 각 모델 단계에서 Dot은 별도 호스팅된 턴을 사용하고 보관 처리합니다. 연속성은 로컬 Codex가 보관한 이력에서 나옵니다. 원격 서비스 보관 정책은 별도입니다.
- 변경 비교는 Git 상태가 아닌 쓰기 작업 전후의 관찰입니다. 동시 수동 편집도 포함될 수 있습니다. `tokens.py`, `env.ts`, `.github/workflows` 같은 프로젝트 코드는 포함합니다. 인증 저장소, 대부분의 숨김 항목, 캐시, 링크 등은 제외하고, `excluded.before`와 `excluded.after`에 전후 스캔에서 제외한 항목 수만 표시합니다. 제외한 디렉터리는 내부를 읽지 않고 한 건으로 셉니다. 루트의 읽기 전용 `.git`, `.codex`, `.agents`와 가상환경·의존성·캐시(`venv`, `.venv`, `node_modules`, `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.DS_Store`)는 비교 대상이 아니므로 개수만 표시합니다. 그 외에 확인하지 못한 항목이 있으면 `incomplete`가 설정됩니다. 스캔 8,192개 항목·64 MiB, 파일 해시 및 미리보기 8 MiB/파일, 목록 128건, 작은 UTF-8 텍스트 위주로 diff를 제공합니다. `incomplete: true`면 누락 가능성이 있어 프로젝트에서도 확인하세요.

## 4. 실제 CLI로 검증

브릿지 폴더에서 아래 검사를 실행합니다. 첫 번째 검사는 실제 stdio·Codex CLI·별도 Dot 프로세스에서 원격 모델의 판단만 고정된 응답으로 대체하고, 잘못된 JSON 응답 뒤 같은 스레드로 이어가는지 확인합니다. 두 번째는 macOS에서 셸의 전용 HOME 및 `git status` 확인 → 실패 테스트 → 코드 패치 → 검사 성공 → 192KB 초과 PNG 생성 → `view_image` → 산출물 대조와 후속 이미지 입력을 확인합니다. `skipped`는 통과가 아닙니다.

```bash
BRIDGE_TEST_CODEX="$(command -v codex)" .venv/bin/python -B -X utf8 -m unittest discover -s tests -p test_codex_process.py -v
```

이 검사와 실제 모델 검증은 다릅니다. 실제 계정은 비공개 내용이 없는 별도 예제 프로젝트에서 허용한 레인별로 3절의 흐름을 실행해 확인합니다. Windows에서 `windows unelevated restricted-token sandbox cannot enforce split filesystem read restrictions`가 발생할 수 있습니다. Windows에서의 메시지 왕복만으로 Apple Silicon의 Seatbelt·TCC·모델 호출을 검증할 수 없습니다.
