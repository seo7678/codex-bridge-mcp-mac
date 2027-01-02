# Dot 모델 (GPT-6.3/6.2/6 Astra · GPT-6.2 Sol)

ChatGPT 맥 앱 세션 모델 공급자에서는 **Dot GPT-6.3 Astra (`bridge-dot-gpt-6.3-astra`)**, **Dot GPT-6.2 Astra (`bridge-dot-gpt-6.2-astra`)**, **Dot GPT-6 Astra (`bridge-dot-gpt-6-astra`)**, **Dot GPT-6.2 Sol (`bridge-dot-gpt-6.2-sol`)** 4종을 선택할 수 있습니다. MCP 도구 `dot_astra`·`dot_astra_parallel`은 기존 호환성을 유지해 기본 모델로 `gpt-6.2-astra`를 사용합니다. 추론 수준은 `low`, `medium`, `high`, `xhigh`, `max`, `ultra` 중에서 선택할 수 있으며 기본값 `middle`은 `medium`으로 전송됩니다. 로컬 대시보드(`http://127.0.0.1:8766/`)의 **Dot** 탭에서도 로그인·재인증을 바로 진행할 수 있습니다.

Dot 호출은 원본 브릿지의 Hosted Dot 클라이언트를 사용합니다. 제공자의 공개 API로 호환성이 보장되는 기능은 아니며, 계정 권한이나 원격 서비스 변경에 따라 호출이 거절될 수 있습니다.

## 처음 로그인하기

1. MCP 서버를 실행할 계정과 같은 환경에서 프로젝트 루트로 이동합니다. 서버에 `BRIDGE_MCP_HOME`을 지정했다면 같은 값을 사용하세요.
2. Mac에서는 `bash scripts/bridge-mac.sh dot-login`을 실행합니다. Windows의 가상환경에서는 다음 명령을 실행합니다.

   ```powershell
   .\.venv\Scripts\python.exe -m bridge_mcp dot-login
   ```

3. 열린 브라우저에서 Dot을 사용할 수 있는 ChatGPT 계정으로 5분 안에 로그인합니다. 브라우저에 표시된 계정을 확인하세요. 로그인 응답을 받으려면 로컬 포트 1455가 비어 있어야 합니다.

인증 파일과 계정 확인 값은 MCP 전용 상태 폴더 아래 `dot/login`에 저장됩니다. 이 폴더를 공유하거나 버전 관리에 포함하지 마세요. 기존 브리지 로그인이나 Codex 인증 파일을 옮길 필요가 없습니다. 로그인 갱신 시 같은 계정인지 확인하며, 다른 계정이나 모델로 자동 전환하지 않습니다.

## 로그인 복구

상태 조회의 `configured`는 로컬 설정을 보여 줍니다. 갱신 가능 여부와 실제 Dot 접근 권한은 호출할 때 확인합니다.

- 만료 전이라도 토큰이 취소됐거나 갱신이 실패했다면 `bash scripts/bridge-mac.sh dot-login --reauth`로 같은 계정에 다시 로그인하세요.
- 브라우저가 자동으로 열리지 않으면 대화형 터미널에서 `bash scripts/bridge-mac.sh dot-login --no-browser`를 실행하세요. 터미널에 표시된 URL을 같은 Mac의 브라우저에서 직접 여세요. URL은 공유하지 마세요. 두 옵션은 함께 쓸 수 있습니다.
- 다른 계정을 선택하면 기존 인증 정보를 보존하고 로그인을 중단합니다. `BRIDGE_MCP_HOME`이 설치 때와 같은지 확인하고 올바른 계정을 선택해 `--reauth`로 다시 시도하세요. `auth.json`이나 `account.sha256`을 임의로 바꾸지 마세요.

로그인이 끝나면 `bash scripts/bridge-mac.sh status`로 설정을 확인하세요. Windows에서도 위 PowerShell 명령의 `dot-login` 뒤에 같은 옵션을 붙일 수 있습니다.

## 호출과 보관

복사본의 `backends.otorii.hosted.Client`가 Dot 서비스에 직접 요청합니다. 요청에는 별도의 게이트웨이와 Claude Code 실행 과정이 없으며, Dot 계정의 사용 한도가 적용될 수 있습니다. 응답은 해당 턴의 마지막 텍스트입니다. 일회성 작업은 완료 또는 오류 후에, 유지한 세션은 최종 질문(`end_session=true`), 전송 실패, 유휴 30분 만료 또는 정상 종료 시에 스레드 보관을 시도합니다. 보관은 삭제와 다릅니다. 서버 종료 시 전체 보관 작업을 기다리는 시간은 일반 `stdio`가 0.75초, `http`가 2초입니다. 그 안에 처리가 끝나지 않거나 강제 종료·연결 장애가 발생하면 일부 스레드가 보관되지 않을 수 있습니다. 응답을 받지 못했어도 서버에서 요청이 처리됐을 수 있으므로 자동으로 다시 보내지 않습니다.

오프라인 테스트에서는 로그인과 네트워크 전송을 모의 처리했습니다. 실제 계정 권한, 로그인과 원격 서비스 호환성은 검증하지 않았습니다.
