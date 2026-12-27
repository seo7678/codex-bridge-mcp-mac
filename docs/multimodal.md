# 첨부를 보내고 같은 작업자에게 후속 질문하기

일반 MCP 서버는 **질문과 배정한 자료를 외부 모델에 보내고 답변을 받습니다.** 작업자가 내 PC의 경로를 열거나 명령을 실행하지 않습니다. 코드·파일을 직접 만들고 실행하는 별도 로컬 권한 모드는 [Codex 작업자](codex-workers.md)를 보세요.

먼저 `bridge_status`로 레인 설정과 `attachments`를 확인하세요. 상태 조회는 모델 호출이나 로그인·잔여량·이미지 이해 능력 검사가 아닙니다. 아래 JSON은 MCP `tools/call`의 **`params`** 입니다.

## 파일을 보내는 두 방법

- **[ChatGPT 첨부](chatgpt.md)**: 도구 목록을 새로 고친 뒤 클라이언트가 최상위 `files`에 업로드 참조를 넣어야 합니다. `file_id`, `download_url`은 필수이고 `mime_type`, `file_name`은 선택입니다. 채팅에 올리기만 하거나 질문에 경로·링크를 적으면 첨부되지 않습니다. 서버는 기본적으로 `files.oaiusercontent.com`의 HTTPS 주소에서만 내려받습니다. 추가 호스트는 `BRIDGE_MCP_FILE_HOSTS`에 정확한 호스트명으로 쉼표 구분해 설정합니다. 서명 URL을 질문에 붙이지 마세요.
- **직접 연동한 클라이언트**: `inline_files`에 `name`, `mime_type`, `data`를 넣습니다. `data`는 `data:` 접두사와 줄바꿈이 없는 표준 Base64입니다. 아래 CSV에는 A 2개, B 5개가 들어 있습니다.

```json
{"name":"deepseek_free","arguments":{"prompt":"count 열의 합을 알려 줘.","inline_files":[{"name":"items.csv","mime_type":"text/csv","data":"aXRlbSxjb3VudApBLDIKQiw1Cg=="}]}}
```

질문당 1~32,000자, 서버 전체 동시 4건입니다. 한 번에 두 배열 합계 **16개**, 원본 합계와 변환 후 전송 블록 합계가 **각각 32 MiB** 이하여야 합니다. HTTP 요청 본문은 Base64·JSON을 포함해 **1 MiB**까지이므로 큰 파일은 `files`를 쓰세요. 파일 검증·변환이나 배정에 실패하면 일괄 요청 전체를 모델에 보내지 않습니다.

## Dot에 공통 자료와 개인 자료 나누기

아래는 첫 작업자에게 PDF와 빨간 PNG를, 둘째에게 PDF만 보냅니다. `file_id`와 `download_url`은 설명용이며 실제 호출에서는 클라이언트가 발급받은 값으로 바꿉니다.

```json
{
  "name": "dot_astra_parallel",
  "arguments": {
    "prompts": ["PDF 첫 쪽과 별도 PNG의 색을 비교해 줘.", "PDF의 쪽별 핵심을 정리해 줘."],
    "effort": ["high", "middle"],
    "files": [{"file_id":"file-demo","download_url":"https://files.oaiusercontent.com/demo/report.pdf?sig=example","file_name":"report.pdf","mime_type":"application/pdf"}],
    "inline_files": [{"name":"red.png","mime_type":"image/png","data":"iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2AAAAIUlEQVR4nGP8z0AaYCJRPcOoBmIAE1GqkMCoBmIAyaEEAEAuAR9UPEsJAAAAAElFTkSuQmCC"}],
    "file_indices": [[0,1],[0]],
    "image_tool": true,
    "keep_session": true
  }
}
```

- `prompts`는 2~4개입니다. **`file_indices`를 생략하면 전원에게 모든 파일이 갑니다.** `files` 다음 `inline_files` 순서로 0부터 세고, 질문마다 번호 목록 하나를 둡니다. `[]`는 미배정입니다. 같은 파일을 여러 작업자에게 공유할 수 있지만 한 목록에서 중복하거나 어느 쪽에도 배정하지 않을 수는 없습니다. 같은 `file_id`는 한 번만 넣습니다.
- [Dot](dot.md)의 `image_tool`은 기본 꺼짐입니다. 켜면 모델이 `read_attached_image`로 **이번 턴에 자신에게 전달된 이미지**만 다시 읽을 수 있습니다. PDF 각 쪽과 영상 표본도 포함해 이미지 순서로 0부터 셉니다. 파일 번호와 다릅니다. 턴당 최대 32회, 반복을 포함한 이미지 데이터 URL 합계 32 MiB입니다. 세션에서는 처음에만 켤 수 있습니다.

## 결과 조회와 이어 보내기

제출 결과의 `job_ids`는 질문 순서입니다. 아래 `job_id`를 실제 값 하나로 바꿔 각각 조회하세요. `running`이면 다시 제출하지 말고 같은 ID로 조회합니다. `wait_seconds`는 0~15초입니다.

```json
{"name":"bridge_result","arguments":{"job_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","wait_seconds":10,"offset":0,"output":"text"}}
```

첫 `content`의 텍스트에서 JSON을 읽습니다. `done`이면 `provider`, 전환 시 `fallback_reason`, 첨부별 `attachments`의 `index`·`mode`·`images`를 확인하세요. 실제 전달 여부는 **각 결과의 배정 번호와 이미지 수**를 대조하고 원본을 봐야만 답할 수 있는 색·문구로 확인합니다. `error`이면 `code`와 `message`를 확인하세요. 잘못된 인수는 MCP 도구 오류로도 반환됩니다.

| `output` | 같은 작업을 다시 실행하지 않고 받는 내용 |
|---|---|
| `text` (기본) | 한 번에 12,000자. `next_offset`이 `null`일 때까지 그 값을 다음 `offset`으로 지정합니다. |
| `markdown` | `offset: 0`에서 전체 답변을 Markdown 파일로 추가합니다. |
| `media` | `offset: 0`에서 답변에 이미 있는 Base64 데이터 URL을 최대 8개까지 추출합니다. 단독 줄 또는 Markdown 링크·이미지 형태의 정적 PNG/JPEG/WebP와 UTF-8 TXT/Markdown만 지원합니다. |

파일 결과는 JSON 뒤에 MCP `resource` 또는 `image` 블록으로 옵니다. 일반 URL이나 경로를 열지 않습니다. 지원되는 첨부물이 없거나 안전성 검사를 통과하지 못하면 `invalid_artifact`가 될 수 있습니다. **이미지·음악·동영상을 생성하는 엔드포인트가 아닙니다.**

첫 제출에 `keep_session: true`를 넣으면 `session_ids`도 질문 순서로 옵니다. 이전 작업이 끝난 뒤 같은 도구에 `session_id`를 넘깁니다. 병렬 후속 질문은 질문마다 서로 다른 `session_ids`를 지정하거나 아래처럼 하나만 `dot_astra`로 이어갑니다. 예시 ID를 실제 첫 세션 ID로 바꾸세요. `end_session: true`는 이 답변을 받고 세션을 닫습니다.

```json
{"name":"dot_astra","arguments":{"session_id":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","prompt":"방금 비교한 차이를 한 줄로 줄여 줘.","end_session":true}}
```

서버 재시작 시 ID는 만료됩니다. 완료 작업은 최대 30분 보관하며 총 64건을 넘기면 오래된 완료 건부터 지웁니다. 세션은 최대 16개, 유휴 30분입니다. Dot은 원격 스레드를 이어 쓰며 종료 시 보관 처리를 시도합니다. 원격 삭제를 뜻하지 않습니다. DeepSeek은 서버 메모리에 이전 질문·첨부·답변을 보관해 같은 제공자에게 다시 보냅니다(세션당 40 MiB, 전체 128 MiB 한도).

## 외부 모델에 전달되는 내용

다운로드 URL·파일 ID·로컬 경로 대신 질문과 변환한 자료를 보냅니다. 단독 이미지를 제외한 첨부에는 정리한 표시 이름도 들어갑니다. Dot은 호스팅된 GPT-6.2 Astra, [DeepSeek](deepseek.md)의 `deepseek_free`는 OpenCode Free, `opendesign_go`는 유료 OpenDesign Go로 보냅니다. 직접 유료 호출은 요청마다 사용자 동의 후 `confirm_paid: true`가 필요합니다.

`deepseek_auto`는 무료로 시작합니다. 새 요청에서 답변 시작 전 한도·장애·문맥 초과로 유료 전환이 가능한 경우에도 첨부는 사용자가 이번 요청에 `allow_paid_files: true`로 승인해야 Go로 보냅니다. 기존 세션은 제공자를 바꾸지 않습니다. Go에 고정된 자동 세션에서 **이전 첨부를 재전송할 때도** 같은 승인이 필요합니다.

| 입력 | 전달 내용과 주요 한도 |
|---|---|
| 정적 PNG/JPEG/WebP/GIF | 원본 바이트 그대로(메타데이터 포함). 최대 18 MiB, 한 변 8,000px, 2,400만 픽셀. 애니메이션은 거절합니다. |
| PDF | 최대 32쪽. 쪽마다 `[page N]`과 추출 텍스트, 렌더링한 JPEG를 순서대로 보냅니다. 스캔도 이미지로 보내며 별도 OCR은 하지 않습니다. 긴 변 목표 1,568px, JPEG 합계 18 MiB, 추출 텍스트 합계 20만 자입니다. |
| UTF-8 텍스트·소스·CSV·JSON | 최대 20만 자. Office 문서·압축 파일·암호화 PDF는 지원하지 않습니다. |
| 오디오·동영상 | 원본을 직접 듣거나 재생하는 방식이 아닙니다. 음성은 시간 표시가 있는 로컬 자동 전사(`transcript`), 영상은 시간순 JPEG 최대 8장(`sampled_frames`), 둘 다 있으면 `sampled_frames+transcript`입니다. 짧은 장면이나 비언어적 소리는 빠질 수 있습니다. |

### 오디오·동영상 선택 설치

서버 가상환경에서 `python -m pip install -r requirements-av.txt`로 PyAV·NumPy·faster-whisper를 설치하세요. **음성 모델은 포함되지 않습니다.** 오디오 트랙이 있으면 서버 시작 전에 `BRIDGE_MCP_WHISPER_MODEL`을 `model.bin`, `config.json`, `tokenizer.json`이 있는 완전한 로컬 faster-whisper 모델 폴더의 절대 경로로 설정합니다. 모델 이름이나 URL이 아닙니다. 자동 다운로드하지 않으며 모델이 없거나 전사할 음성을 찾지 못하면 영상만 보내지 않고 거절합니다. 오디오 트랙 없는 영상은 모델 없이 처리합니다.

영상·오디오 트랙은 각각 최대 하나이며 다른 트랙은 지원하지 않습니다. 최대 180초, 영상 5,400프레임, 한 변 4,096px·프레임당 3,686,400픽셀·누적 80억 픽셀, 전사 512구간·64,000자입니다. `bridge_status.attachments`의 `video_decoder_installed`와 `local_speech_configured`는 설치·설정 표시이며 실제 디코딩·전사 성공 여부는 첨부 처리 시 확인합니다.
