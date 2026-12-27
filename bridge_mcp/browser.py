"""Open a validated Dot sign-in URL using the interactive user's browser."""
from pathlib import Path
import subprocess
import sys
import webbrowser


def valid_login_url(url: str) -> bool:
    return (isinstance(url, str) and url.startswith("https://auth.openai.com/")
            and url.isascii() and url.isprintable() and not any(c.isspace() for c in url))


def _open(*args: str) -> bool:
    try:
        result = subprocess.run(
            ["/usr/bin/open", *args], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=5, check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def open_login(url: str) -> bool:
    if not valid_login_url(url):
        return False
    if sys.platform != "darwin":
        try:
            return bool(webbrowser.open(url))
        except (OSError, webbrowser.Error, subprocess.SubprocessError):
            return False

    locations = (Path("/Applications"), Path.home() / "Applications")
    for name, flag in (("Google Chrome.app", "--incognito"), ("Brave Browser.app", "--incognito"),
                       ("Microsoft Edge.app", "--inprivate")):
        for location in locations:
            app = location / name
            if app.exists() and _open("-na", str(app), "--args", flag, "--new-window", url):
                return True
    print("비공개 브라우저 창을 열지 못해 기본 브라우저로 엽니다. "
          "기존 로그인 계정이 선택될 수 있으니 계정을 확인하세요.", file=sys.stderr)
    return _open(url)
