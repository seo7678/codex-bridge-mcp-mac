# ChatGPT에서 개인용 MCP 연결하기

맥의 ChatGPT에서 **새 로컬 대화**를 쓸 때는 [터미널 자동 등록](macos.md#chatgpt-앱-자동-등록)을 사용한다. 로컬 stdio 방식에는 도메인, HTTP 서버나 별도 터널이 필요하지 않다.

아래 안내서는 **웹에서 공개 HTTPS 주소와 외부 OAuth 발급자**를 쓰는 구성이다.
서버는 Mac 또는 Windows PC의 127.0.0.1에서만 실행된다. ChatGPT에서 직접 연결하려면
유효한 인증서가 있는 도메인, 이 PC의 역방향 프록시, OAuth 앱 등록과
ChatGPT 계정의 사용자 지정 MCP 추가 권한이 필요하다. 이 패키지는 계정 생성,
터널 개설, 도메인 설정, ChatGPT 등록을 자동으로 하지 않는다.
[OpenAI 연결 가이드](https://developers.openai.com/plugins/deploy/connect-chatgpt)는
Secure MCP Tunnel도 소개한다. 이 문서의 설정과 테스트 범위는 HTTPS 방식이다.

## 1. OAuth 발급자 준비

1. 전용 도메인을 정한다. 예시는 `https://mcp.example.com/mcp`이다.
   OAuth 제공자에 이 주소 전체를 API 식별자(audience)로 등록하고
   `bridge:use` 권한을 만든다. 소유자 계정에만 이 권한을 부여한다.
2. Authorization Code와 PKCE S256을 지원하는 ChatGPT 전용 클라이언트를
   미리 등록한다. 로그인 사용자를 소유자로 제한하고 MFA를 켠다.
   발급자의 OAuth 또는 OIDC 검색 문서에서 `issuer`, `jwks_uri`,
   인증·토큰 엔드포인트, `code_challenge_methods_supported`의 `S256`을 확인한다.
   ChatGPT가 보내는 `resource`가 액세스 토큰의 `aud`에 반영되어야 한다.
3. 서명 방식은 RS256, 액세스 토큰 프로필은 RFC 9068로 정한다.
   헤더에 `kid`, `typ=at+jwt` 또는 `application/at+jwt`가 필요하다.
   토큰에는 `iss`, `aud`, `sub`, `client_id`, `iat`, `exp` 및 공백으로 구분한
   `scope`가 있어야 한다. ID 토큰, 불투명 토큰, `azp`만 있는 기본 JWT는 거절된다.
   발급된 토큰은 만료까지 유효할 수 있으므로 수명을 짧게 설정한다.
4. Auth0 사용 시 [RFC 9068 프로필](https://auth0.com/docs/secure/tokens/access-tokens/access-token-profiles)을
   선택하고 [Resource Parameter Compatibility Profile](https://support.auth0.com/center/s/article/mcp-audience-error-with-auth0)
   설정을 확인한다. 공용 테넌트 설정을 바꾸면 다른 서비스에도 영향을 줄 수 있다.

## 2. 서버 실행과 프록시

Mac의 터미널에서는 아래처럼 변수를 설정한 뒤 같은 창에서 실행한다. 실제 발급자 설정에 맞게 예시 값을 바꾼다.

```bash
export BRIDGE_PUBLIC_URL='https://mcp.example.com/mcp'
export BRIDGE_OAUTH_ISSUER='https://id.example.com/'
export BRIDGE_OAUTH_JWKS_URL='https://id.example.com/.well-known/jwks.json'
export BRIDGE_OAUTH_SUBJECT='owner-subject-from-issuer'
export BRIDGE_OAUTH_CLIENT_ID='registered-chatgpt-client-id'
bash scripts/bridge-mac.sh http
```

Windows에서는 아래 예시를 실제 값으로 바꾼 뒤 같은 PowerShell 창에서 README의 서버 실행 명령을 사용한다.
발급자 주소의 마지막 슬래시도 검색 문서와 일치시킨다. 소유자 식별자는
발급자가 해당 클라이언트에 발행하는 `sub` 값이다.

```powershell
$env:BRIDGE_PUBLIC_URL = 'https://mcp.example.com/mcp'
$env:BRIDGE_OAUTH_ISSUER = 'https://id.example.com/'
$env:BRIDGE_OAUTH_JWKS_URL = 'https://id.example.com/.well-known/jwks.json'
$env:BRIDGE_OAUTH_SUBJECT = 'owner-subject-from-issuer'
$env:BRIDGE_OAUTH_CLIENT_ID = 'registered-chatgpt-client-id'
```

다섯 변수를 모두 생략하면 인증 없는 로컬 테스트 모드다. 이 모드에서는
다른 로컬 프로그램도 도구를 호출할 수 있으므로 신뢰하는 PC에서만 실행하고
네트워크에 전달하지 않는다. 일부만 설정하면 시작이 중단된다.

HTTPS 프록시에서 외부 Host를 그대로 보존하고 Authorization과 Origin 헤더를 전달한다.
프록시의 백엔드는 같은 PC의 127.0.0.1로 한정한다. 인증 헤더를 기록하지 않고,
요청 크기와 호출 빈도를 제한한다. 다음 경로만 원래 경로 그대로 전달한다.

- `/mcp`
- `/.well-known/oauth-protected-resource/mcp`
- `/.well-known/oauth-protected-resource`

외부 요청의 Host는 공개 도메인과 일치해야 한다. Origin은 생략하거나
`https://chatgpt.com` 또는 서버의 HTTPS 출처여야 한다.

## 3. 등록 전 진단과 ChatGPT 연결

서버를 실행한 창은 열어 둔다. 별도 터미널에서는 2단계에서 사용한 `BRIDGE_PUBLIC_URL`을 같은 값으로 다시 설정한다. Mac에서는 다음 두 명령을 실행한다.

```bash
/usr/bin/curl -q -i "$BRIDGE_PUBLIC_URL"
/usr/bin/curl -q -i "${BRIDGE_PUBLIC_URL%/mcp}/.well-known/oauth-protected-resource/mcp"
```

Windows에서는 PowerShell을 사용한다.

```powershell
curl.exe -i "$env:BRIDGE_PUBLIC_URL"
curl.exe -i "$(([uri]$env:BRIDGE_PUBLIC_URL).GetLeftPart('Authority'))/.well-known/oauth-protected-resource/mcp"
```

첫 요청은 **401**과 `WWW-Authenticate`의 메타데이터 주소를, 두 번째는
**200**과 `resource`, `authorization_servers`, `scopes_supported`를 반환해야 한다.
인증 없이 MCP 요청이 성공하면 프록시를 중지하고 환경 설정을 확인한다.

1. [ChatGPT Plugins](https://chatgpt.com/plugins)에서 **+ → Add custom MCP server**를 선택한다.
   공개 URL 전체를 입력하고 OAuth와 사전 등록 클라이언트를 선택한다.
   클라이언트 ID와 필요한 경우 비밀값을 ChatGPT의 전용 설정란에 입력한다.
   비밀값이나 원본 토큰을 채팅, 소스 파일, 진단 로그에 넣지 않는다.
2. [OpenAI 인증 가이드](https://developers.openai.com/plugins/build/auth)에 따라
   관리 화면에 표시된 실제 리디렉션 URI 하나를 복사해 발급자 허용 목록에 등록한다.
   발급자 설정에 따라 `https://chatgpt.com/connector/oauth/{callback_id}` 형식이나
   고정 주소가 표시된다. 와일드카드를 쓰지 않는다.
3. 위험 안내와 도구 목록을 검토하고 생성·설치한 뒤 소유자 계정으로 인증한다.
   새 대화에서 `@`로 선택해 먼저 읽기 전용 도구를 확인한다. 도구가 바뀌면
   관리 화면에서 Refresh 후 새 대화에서 다시 확인한다.

## 첨부 확인

5개 제출 도구의 최상위 `files`와 `_meta["openai/fileParams"]`를 확인한다. [OpenAI 파일 입력 규격](https://developers.openai.com/plugins/reference#define-file-inputs)에 따라 클라이언트가 첨부를 실제 인수로 전달해야 한다. 채팅에 올렸다는 사실만으로 MCP에 자동 전달되지는 않는다. 서명 URL을 대화에 붙이거나 프록시에서 요청 본문을 로깅하지 않는다. [배정 예시와 실사용 판정](multimodal.md)을 참고한다.

**진단** — 401이 계속되면 발급자와 대상 URL, 소유자, 클라이언트 ID,
토큰 프로필과 PC 시간을 확인한다. 403이면 Host·Origin과 `bridge:use` 권한을,
503이면 PC에서 발급자의 공개 키 주소에 HTTPS로 접속 가능한지 확인한다.
실제 OAuth 로그인과 ChatGPT의 도구 호출은 이 구성을 완료한 뒤 별도로 검증해야 한다.
