"""Isolated lane entry point. Only login events and the final reply go to stdout."""
import base64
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
        if os.getppid() == parent:
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)

    def watch():
        while os.getppid() == parent:
            time.sleep(0.5)
        group = os.getpgrp()
        if group != os.getpid():
            os._exit(1)
        os.killpg(group, signal.SIGTERM)
        time.sleep(0.5)
        os.killpg(group, signal.SIGKILL)

    signal.signal(signal.SIGTERM, terminate)
    threading.Thread(target=watch, daemon=True).start()


def _convert(item):
    from bridge_mcp import audiovisual, documents
    from bridge_mcp.errors import LaneError
    data = base64.b64decode(item["data"], validate=True)
    mime, name = item["mime_type"], item["name"]
    if audiovisual.is_media(mime, name):
        blocks, mode = audiovisual.derive(data, mime, name)
    else:
        blocks = documents.convert(data, mime, name)
        if data.startswith(b"%PDF-"):
            mode = "document"
        else:
            mode = "image" if any(b["type"] == "image" for b in blocks) else "text"
    if not blocks:
        raise LaneError("invalid_file", "첨부에서 처리할 내용을 찾지 못했습니다.")
    return {"blocks": blocks, "mode": mode}


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "vendor" / "bridge")]
    from bridge_mcp import browser
    from bridge_mcp.effort import normalize_dot_model
    from bridge_mcp.errors import LaneError
    from bridge_mcp.runner import LANES

    real_stdout = sys.stdout

    def emit(message):
        print(json.dumps(message, ensure_ascii=False, separators=(",", ":")), file=real_stdout, flush=True)

    with contextlib.redirect_stdout(sys.stderr):
        try:
            request = json.load(sys.stdin)
            if not isinstance(request, list) or len(request) not in (4, 5):
                raise ValueError
            lane, action, prompt, effort = request[:4]
            opts = request[4] if len(request) == 5 and isinstance(request[4], dict) else {}
            _watch_parent(opts.get("parent"))
            model_options = {}
            if opts.get("model") is not None:
                if lane != "dot_astra" or action not in ("plan", "generate", "session"):
                    raise LaneError("invalid_model", "Dot 생성 요청에서만 모델을 선택할 수 있습니다.")
                model_options["model"] = normalize_dot_model(opts["model"])

            if lane == "dot_astra":
                from bridge_mcp import dot as adapter
            elif lane == "opendesign_quota":
                from bridge_mcp import quota as adapter
            elif lane in LANES:
                from bridge_mcp import deepseek as adapter
            elif lane != "media":
                raise LaneError("invalid_lane", "지원하지 않는 레인입니다.")

            if lane == "opendesign_quota":
                if action == "quota":
                    result = adapter.lookup()
                elif action == "quota-login":
                    result = adapter.pair(emit)
                elif action == "quota-disconnect":
                    result = adapter.disconnect()
                else:
                    raise LaneError("invalid_action", "지원하지 않는 작업입니다.")
            elif lane == "media":
                if action != "convert":
                    raise LaneError("invalid_action", "지원하지 않는 작업입니다.")
                result = _convert(prompt)
            elif action == "probe" and lane != "dot_astra":
                if not isinstance(prompt, dict) or prompt.keys() != {"api_key"}:
                    raise LaneError("invalid_request", "검증 요청 형식을 확인하세요.")
                result = adapter.probe(lane, api_key=prompt["api_key"])
            elif action == "plan":
                if lane == "dot_astra":
                    from bridge_mcp import dot_plan as adapter
                    result = adapter.plan(
                        lane, prompt, effort=effort,
                        direct_text=opts.get("direct_text") is True, **model_options)
                else:
                    result = adapter.plan(lane, prompt, effort=effort)
            elif action == "session" and lane == "dot_astra":
                result = adapter.generate_session(
                    lane, prompt["content"], effort=effort, thread_id=prompt.get("thread_id"),
                    image_tool=prompt.get("image_tool") is True, **model_options)
            elif action == "archive" and lane == "dot_astra":
                adapter.close_session(prompt)
                result = True
            elif action == "login" and lane == "dot_astra":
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
                if lane == "dot_astra" and isinstance(prompt, dict) and prompt.get("image_tool") is True:
                    result = adapter.generate(lane, prompt["content"], effort=effort,
                                              image_tool=True, **model_options)
                else:
                    result = adapter.generate(lane, prompt, effort=effort, **model_options)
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
