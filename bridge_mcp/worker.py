"""Private child entry point. The only channel to the parent is one JSON reply."""
import contextlib
import json
from pathlib import Path
import sys


def main():
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root), str(root / "vendor" / "bridge")]
    from bridge_mcp.errors import LaneError

    with contextlib.redirect_stdout(sys.stderr):
        try:
            lane, action, prompt, effort = json.load(sys.stdin)
            if lane == "dot_astra":
                from bridge_mcp import dot as adapter
            else:
                from bridge_mcp import deepseek as adapter
            if action == "login" and lane == "dot_astra":
                result = adapter.sign_in()
            elif action == "status":
                result = adapter.status(lane)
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
    print(json.dumps(reply, ensure_ascii=True))


if __name__ == "__main__":
    main()
