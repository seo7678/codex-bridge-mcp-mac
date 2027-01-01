# DeepSeek 질문·첨부 호출

세 도구 모두 `effort`의 기본값은 `max`다. `low`, `high`, `max`를 선택할 수 있다. OpenCode Free에는 CLI의 `--variant`로, OpenDesign Go에는 요청 본문의 `reasoning_effort`로 전달한다. 자동 전환해도 설정값은 유지된다. 사용자가 보낸 텍스트의 표식으로 강도를 바꾸지 않는다. 실제 지원 범위는 제공자의 모델 업데이트에 따라 달라질 수 있다.

## 기본 도구 deepseek_auto

질문 한 건마다 **OpenCode Free → OpenDesign Go** 순서로 처리한다. 무료 모델이 답하면 바로 종료한다. 무료 제공자가 답변을 시작하기 전에 아래 사유로 거절했고 유료 전환이 활성화되어 있을 때만, 원래 질문 전체를 OpenDesign Go에 한 번 보낸다. OpenCode 유료 서비스는 거치지 않는다.

| 결과의 `fallback_reason` | 전환 조건 |
| --- | --- |
| `free_quota` | CLI가 무료 한도 소진을 명시적으로 알림 |
| `free_outage` | CLI가 `step_start`를 보내기 전에 서비스 중단이나 해당 서버 오류가 확인됨 |
| `free_context` | 모델의 문맥 길이 제한으로 입력 거절 |

`bridge_result`에서 `provider`가 `opencode_free` 또는 `opendesign_go`인지 확인한다. 유료 설정이 없을 때 무료 한도를 넘으면 `fallback_unavailable`로 끝난다. 중단 직전까지의 실제 요청 대상과 실패 사유를 표시한다. 다음 질문은 다시 무료 경로에서 시작한다.

`step_start` 이후 발생한 장애는 답변 텍스트가 아직 없어도 유료 경로로 재전송하지 않는다. 일부 내용이 생성된 경우, 로컬 도구 요청, 로그인 오류, CLI 미설치, 시간 초과, 원인이 불명확한 오류도 재전송하지 않는다. CLI 버전에 따라 오류 문구가 바뀌면 자동 전환이 제한될 수 있다. 전송 전 MCP가 거절한 32,000자 초과 입력은 두 서비스 모두에 보내지 않는다. [첨부와 대화 이어가기](multimodal.md)를 지원한다. Free는 이미지별 임시 파일을 CLI에, Go는 `image_url` 블록을 요청 본문에 전달한다. 이미지를 지원하지 않는 응답은 텍스트 전용으로 다시 보내지 않는다. `keep_session`으로 시작한 대화는 서버 메모리에 이전 질문·첨부·답변을 보관해 **같은 제공자에게만** 다시 보낸다. 기본 상태 조회는 로컬 설정만 확인한다. 별도로 연결한 OpenDesign 한도는 `include_quota: true`를 지정할 때만 조회한다.

## OpenCode Free

무료 전용 도구 `deepseek_free`와 자동 경로의 첫 단계는 공식 OpenCode CLI로 `opencode/deepseek-v4.1-flash-free`를 실행한다. Mac에서는 전용 상태 폴더의 `bin/opencode`를 사용한다. 이 파일이 없을 때 PATH 검색을 허용하려면 신뢰하는 실행 환경에서만 `BRIDGE_MCP_ALLOW_PATH_OPENCODE=1`을 지정한다. Windows에서는 `bin\opencode.exe`를 우선 사용하고 없으면 PATH에서 찾는다. 기존 `.codex-bridge` 안의 실행 파일은 사용하지 않는다.

키 설정은 필요 없다. 복사한 백엔드의 `--pure` 비대화형 실행 모드를 사용한다. 요청마다 별도의 임시 작업 폴더와 홈을 만들고 기존 로그인 환경변수와 프로젝트 설정을 제외한다. 기본 도구 권한은 거부이며 읽기·검색 요청은 비대화형 모드에서 자동 거부된다. 운영체제 수준의 파일 접근 격리는 제공하지 않는다.

CLI의 완료 사유가 `stop`이고 보고 비용이 0일 때만 답변을 반환한다. `deepseek_free`는 한도 초과, 로컬 도구 요청, 시간 초과(120초), 비용 누락 또는 유료 응답이 발생하면 오류로 종료한다. 이 도구는 자동 전환 설정과 무관하게 무료 모델만 사용한다.

## OpenDesign Go

**비용이 발생할 수 있다.** Mac에서는 `bash scripts/bridge-mac.sh http --with-go`, Windows 가상환경에서는 `python -m bridge_mcp http --with-go`로 실행하고 키를 입력하면 해당 프로세스에서 자동 전환이 켜진다. 환경변수로 설정할 때는 서버 실행 전에 아래 두 값을 지정한다. `bridge_status`의 `deepseek_auto.fallback_enabled`가 `true`인지 확인한다. 키가 실제로 유효한지는 첫 유료 호출에서 확인된다.

`deepseek_auto`는 첨부 없는 새 질문의 전환은 매번 확인하지 않는다. 첨부가 있으면 이번 요청에 대한 명시적 동의(`allow_paid_files=true`)가 필요하다. 이미 Go에 고정된 자동 세션도 과거 첨부를 재전송하는 턴이면 같은 동의가 필요하다. OpenDesign에 바로 보내는 별도 도구 `opendesign_go`는 이번 호출을 사용자가 승인한 경우에만 `confirm_paid=true`로 요청한다. 유료 `opendesign_go` 호출의 시간 제한은 600초다.

| 환경변수 | 설정 |
| --- | --- |
| `BRIDGE_MCP_ALLOW_OPENDESIGN_GO` | 정확히 `1`을 지정한다. 다른 값이거나 생략하면 비활성화된다. |
| `BRIDGE_MCP_OPENDESIGN_KEY` | OpenDesign Go 전용 키를 비밀 관리 도구로 전달한다. |

키를 채팅, 코드, 공유 설정 파일에 기록하지 않는다. 설정을 바꾼 뒤 MCP 서버를 재시작한다. 기존 브리지의 키 저장소를 열거나 새 모델 호출 키를 디스크에 저장하지 않는다. 복사한 `backends/opendesign.py`가 `https://amr-link.open-design.ai/v1/chat/completions`에 `deepseek-v4.1-flash-1214` 모델로 한 번만 요청한다. 실패 시 재시도하지 않는다.

## OpenDesign Go 한도 조회

모델 호출용 키와 한도 조회용 인증은 별개다. 아래 명령은 유료 호출을 켜지 않는다. MCP를 실행할 때와 같은 `BRIDGE_MCP_HOME`을 사용한다.

```bash
bash scripts/bridge-mac.sh quota-login
bash scripts/bridge-mac.sh status --quota
```

첫 명령이 대화형 터미널에 표시하는 OpenDesign 주소를 열고 **사용량을 볼 워크스페이스**에서 승인한다. 제어 키는 이 MCP의 전용 상태 폴더에 저장한다. Windows에서는 `python -m bridge_mcp quota-login`, `python -m bridge_mcp status --quota`를 사용한다. 다른 PC의 브릿지 인증을 가져오지 않는다.

ChatGPT에서는 도구 목록을 새로 고친 뒤 `bridge_status`에 `{"include_quota":true}`를 전달한다. `lanes.opendesign_go.billing`은 승인한 워크스페이스의 정보다. 모델 호출 키를 교체해도 조회 대상은 바뀌지 않는다. 서버에 접근할 수 있는 클라이언트는 이 정보를 조회할 수 있지만 연결·해제는 할 수 없다.

- `state: ok`일 때 `windows`의 `session`(5시간), `weekly`(7일)마다 사용량 `used_credits`, 잔여량 `remaining_credits`, 한도 `limit_credits`, 초기화 `reset_at`을 확인한다. `eligible: false`는 활성 구독이 없는 상태다.
- `period_end_at`은 구독 기간 종료, `balance_usd`는 지갑 잔액, `balance_expires_at`은 잔액 만료다. 시각은 UTC(`Z`)로 표시하고 제공되지 않은 값은 추정하지 않는다. 지갑 잔액은 구독 크레딧과 합산하지 않는다.
- `unlinked`는 미연결, `auth`는 재승인 필요, `expired`는 초기화 이후 갱신 대기, `error`는 조회 실패다. 한도 조회 실패는 유료 호출 설정이나 자동 전환 순서를 바꾸지 않는다.

`bash scripts/bridge-mac.sh quota-disconnect`로 이 MCP의 조회용 인증만 지운다. 워크스페이스를 바꾸려면 해제 후 다시 연결한다. 원격 권한을 철회하려면 OpenDesign에서 별도로 관리한다. 기본 `status`, 인수 없는 `bridge_status`와 `doctor`는 결제 API를 호출하지 않는다.

## 오프라인 검사

프로젝트 최상위 디렉터리에서 다음 명령을 실행한다. CLI와 HTTP 전송을 모의 처리하므로 실제 키, 실행 파일, 유료 호출이 필요 없다.

```bash
.venv/bin/python -B -m unittest discover -s tests -p test_deepseek.py -v
```

```powershell
python -B -m unittest discover -s tests -p test_deepseek.py -v
```
