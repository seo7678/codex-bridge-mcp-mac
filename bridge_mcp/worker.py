"""Isolated lane entry point. Only login events and the final reply go to stdout."""
import contextlib
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time


def _watch_parent(parent: int | None) -> None:
    if (os.name != "posix" or not isinstance(parent, int) or parent <= 1
            or not hasattr(os, "killpg") or not hasattr(os, "getpgrp")):
        return

    def terminate(signum, frame):
        # Stay alive during the orphan group's grace period to send SIGKILL.
        if os.getppid() == parent:
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)

    def watch():
        while os.getppid() == parent:
            time.sleep(0.5)
        group = os.getpgrp()
        if group != os.getpid():  # Never signal a caller's session.
            os._exit(1)
        os.killpg(group, signal.SIGTERM)
        time.sleep(0.5)
        os.killpg(group, signal.SIGKILL)

    signal.signal(signal.SIGTERM, terminate)
    threading.Thread(target=watch, daemon=True).start()


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "vendor" / "bridge")]
    from bridge_mcp import browser
    from bridge_mcp.errors import LaneError

    real_stdout = sys.stdout

    def emit(message):
        print(json.dumps(message, ensure_ascii=True), file=real_stdout, flush=True)

    with contextlib.redirect_stdout(sys.stderr):
        try:
            request = json.load(sys.stdin)
            if not isinstance(request, list) or len(request) not in (4, 5):
                raise ValueError
            lane, action, prompt, effort = request[:4]
            opts = request[4] if len(request) == 5 and isinstance(request[4], dict) else {}
            _watch_parent(opts.get("parent"))
            if lane == "dot_astra":
                from bridge_mcp import dot as adapter
            else:
                from bridge_mcp import deepseek as adapter
            if action == "login" and lane == "dot_astra":
                def opener(url):
                    opened = False
                    if opts.get("browser", True) and browser.valid_login_url(url):
                        with contextlib.suppress(Exception):
                            from backends import claude_login

                            opened = claude_login.open_private_window(url)
                        if not opened:
                            with contextlib.suppress(Exception):
                                opened = browser.open_login(url)
                    emit({"event": "auth_url", "url": url, "opened": bool(opened)})
                    return True

                result = adapter.sign_in(reauth=bool(opts.get("reauth")), opener=opener)
            elif action == "status":
                result = adapter.status(lane)
            elif action == "doctor":
                result = adapter.doctor(lane)
            elif action == "generate":
                result = adapter.generate(lane, prompt, effort=effort)
                if not isinstance(result, str) or not result.strip():
                    raise LaneError("empty_answer", "이 레인에서 완성된 답변을 받지 못했습니다.")
                if len(result) > 256000:
                    raise LaneError("answer_limit", "답변이 256,000자를 초과했습니다.")
            else:
                raise LaneError("invalid_action", "지원하지 않는 작업입니다.")
            reply = {"value": result}
        except LaneError as exc:
            reply = {"error": exc.code, "message": exc.message}
        except Exception:
            reply = {"error": "worker_failed", "message": "레인 실행에 실패했습니다."}
    emit(reply)


if __name__ == "__main__":
    main()
