import argparse
import asyncio
from contextlib import contextmanager
from getpass import getpass, GetPassWarning
import json
import os
import signal
import sys
import warnings

from . import runner, tls
from .errors import LaneError


def _doctor():
    try:
        home = runner.ensure_state_dir()
    except LaneError as exc:
        results = {lane: {"ok": False, "detail": exc.message} for lane in runner.LANES}
        home = os.environ.get("BRIDGE_MCP_HOME", runner.ROOT / ".bridge-state")
    else:
        tls_error = None
        try:
            tls.context()
        except LaneError as exc:
            tls_error = exc.message
        results = {}
        for lane in runner.LANES:
            try:
                result = runner.invoke(lane, "doctor")
            except LaneError as exc:
                result = {"ok": False, "detail": exc.message}
            if tls_error and result["ok"]:
                result = {"ok": False, "detail": tls_error}
            results[lane] = result
    ok = all(item["ok"] for item in results.values())
    print(json.dumps({"ok": ok, "lanes": results, "state_dir": str(home)}, indent=2))
    if not ok:
        raise SystemExit(1)


@contextmanager
def _shutdown_signals(*names):
    def shutdown(signum, frame):
        signal.signal(signum, signal.SIG_DFL)
        try:
            runner.terminate_all()
        finally:
            signal.raise_signal(signum)

    previous = {}
    try:
        if os.name == "posix":
            for name in names:
                if (signum := getattr(signal, name, None)) is not None:
                    previous[signum] = signal.signal(signum, shutdown)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _enable_go(parser):
    key = os.environ.get("BRIDGE_MCP_OPENDESIGN_KEY")
    if key is None:
        if not sys.stdin.isatty():
            parser.error("Use an interactive terminal or set BRIDGE_MCP_OPENDESIGN_KEY.")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                key = getpass("OpenDesign Go key (paid): ")
        except (EOFError, KeyboardInterrupt, GetPassWarning):
            parser.error("Unable to read the OpenDesign Go key securely.")
    if not key.strip():
        parser.error("OpenDesign Go key cannot be empty.")
    os.environ["BRIDGE_MCP_OPENDESIGN_KEY"] = key
    os.environ["BRIDGE_MCP_ALLOW_OPENDESIGN_GO"] = "1"
    configured = runner.invoke("opendesign_go")
    if not configured["configured"]:
        parser.error(configured["detail"])


def main():
    parser = argparse.ArgumentParser(description="Run the standalone Codex Bridge MCP server")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("stdio", help="Serve a single trusted local MCP client")
    http = sub.add_parser("http", help="Serve Streamable HTTP on loopback")
    http.add_argument("--port", type=int, default=8765)
    http.add_argument("--with-go", action="store_true",
                      help="Enable paid OpenDesign Go for automatic failover during this run")
    sub.add_parser("status", help="Check local configuration only")
    sub.add_parser("doctor", help="Check state, TLS and provider dependencies offline")
    login = sub.add_parser("dot-login", help="Open interactive sign-in for this MCP's separate Dot profile")
    login.add_argument("--reauth", action="store_true", help="Sign in to the same Dot account again")
    login.add_argument("--no-browser", action="store_true", help="Show the login URL on a terminal")
    args = parser.parse_args()
    try:
        if args.command == "doctor":
            return _doctor()
        if args.command == "dot-login":
            print(runner.login(reauth=args.reauth, browser=not args.no_browser))
            return
        runner.state_dir()
        from .server import create_server, http_app, status
        if args.command == "http":
            import uvicorn
            if not 1 <= args.port <= 65535:
                parser.error("port must be between 1 and 65535")
            if args.with_go:
                _enable_go(parser)
            app = http_app()
            print(f"MCP http://127.0.0.1:{args.port}/mcp", file=sys.stderr)
            if os.environ.get("BRIDGE_MCP_ALLOW_OPENDESIGN_GO") == "1":
                print("OpenDesign Go enabled. Automatic failover can spend your balance.", file=sys.stderr)
            with _shutdown_signals("SIGHUP"):
                uvicorn.run(app, host="127.0.0.1", port=args.port, workers=1,
                            timeout_graceful_shutdown=5, proxy_headers=False,
                            access_log=False, log_level="warning")
        elif args.command == "stdio":
            with _shutdown_signals("SIGTERM", "SIGHUP"):
                create_server().run(transport="stdio")
        else:
            from .effort import choices
            print(json.dumps({"lanes": asyncio.run(status()), "effort": choices()},
                             ensure_ascii=False, indent=2))
    except (LaneError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
