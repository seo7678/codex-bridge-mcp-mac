import argparse
import asyncio
from contextlib import contextmanager, nullcontext, redirect_stdout
from getpass import getpass, GetPassWarning
import json
import os
import re
import signal
import sys
import warnings
import webbrowser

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
def _shutdown_signals(*names, cleanup=None):
    def terminate(signum):
        try:
            runner.terminate_all()
            if cleanup is not None:
                cleanup()
        finally:
            signal.signal(signum, signal.SIG_DFL)
            signal.raise_signal(signum)

    def shutdown(signum, frame):
        # Python may interrupt Popen while the event loop holds runner._LOCK.
        # Finish registration before taking the lock and signalling children.
        signal.signal(signum, signal.SIG_IGN)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            terminate(signum)
        else:
            loop.call_soon_threadsafe(terminate, signum)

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


def _read_secret(parser, prompt):
    if not sys.stdin.isatty():
        parser.error("키를 입력하려면 대화형 터미널에서 실행하세요.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            return getpass(prompt)
    except (EOFError, KeyboardInterrupt, GetPassWarning):
        parser.error("키를 안전하게 입력받지 못했습니다.")


def _enable_go(parser):
    key = os.environ.get("BRIDGE_MCP_OPENDESIGN_KEY")
    if key is None:
        if not sys.stdin.isatty():
            parser.error("Use an interactive terminal or set BRIDGE_MCP_OPENDESIGN_KEY.")
        key = _read_secret(parser, "OpenDesign Go key (paid): ")
    if not key.strip():
        parser.error("OpenDesign Go key cannot be empty.")
    os.environ["BRIDGE_MCP_OPENDESIGN_KEY"] = key
    os.environ["BRIDGE_MCP_ALLOW_OPENDESIGN_GO"] = "1"
    configured = runner.invoke("opendesign_go")
    if not configured["configured"]:
        parser.error(configured["detail"])


def _json(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _port(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return number


def _key_command(parser, args):
    from . import lane_keys

    lane, title = {
        "opendesign-key": ("opendesign_go", "OpenDesign Go"),
        "opencode-go-key": ("opencode_go", "OpenCode Go"),
    }[args.command]
    home = runner.ensure_state_dir()
    if args.remove:
        _json({"lane": lane, "removed": lane_keys.clear_key(lane, home=home)})
        return
    key = lane_keys.validate_key(_read_secret(parser, f"{title} API 키: "))
    if not args.no_verify:
        with redirect_stdout(sys.stderr):
            result = runner.probe(lane, api_key=key)
        if result.get("ok") is not True:
            raise LaneError("verification_failed", f"{title} 실응답 확인에 실패해 키를 저장하지 않았습니다.")
    lane_keys.save_key(lane, key, enabled=True, home=home)
    _json({"lane": lane, "saved": True, "verified": not args.no_verify, "enabled": True})


def _provider_auth(args):
    # Codex consumes stdout verbatim. Keep imports and startup diagnostics off it.
    with redirect_stdout(sys.stderr):
        if args.home is not None:
            os.environ["BRIDGE_MCP_HOME"] = args.home
        from . import provider_daemon

        home = runner.ensure_state_dir()
        token, _ = provider_daemon.ensure_running(home, port=args.port, autostart=not args.no_autostart)
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
            raise LaneError("invalid_token", "공급자 자격 증명의 형식을 확인하세요.")
    binary = getattr(sys.stdout, "buffer", None)
    if binary is None:
        sys.stdout.write(token + "\n")
        sys.stdout.flush()
    else:
        binary.write(token.encode("ascii") + b"\n")
        binary.flush()


def _provider_command(parser, args):
    from . import provider_daemon

    if getattr(args, "home", None) is not None:
        os.environ["BRIDGE_MCP_HOME"] = args.home
    home = runner.ensure_state_dir()
    port = args.port
    url = f"http://127.0.0.1:{port}/"
    if args.command == "provider":
        import uvicorn
        from . import dashboard, session_provider

        if args.with_go:
            from . import lane_keys

            if not lane_keys.read_lane("opendesign_go", home=home)["configured"]:
                _enable_go(parser)
        token = provider_daemon.load_or_create_token(home)
        app = session_provider.build_app(port=port, token=token, dashboard_routes=dashboard.routes(port=port))
        with _shutdown_signals("SIGTERM", "SIGHUP"):
            uvicorn.run(app, host="127.0.0.1", port=port, workers=1, proxy_headers=False,
                        access_log=False, log_level="warning", timeout_graceful_shutdown=5)
        return

    if args.command == "provider-stop":
        from .macos_agent import stop_provider
        changed = stop_provider(home, port)
        _json({"state": "stopped", "port": port, "changed": changed})
        return

    if args.command == "dashboard":
        provider_daemon.ensure_running(home, port=port)
        print(url, flush=True)
        if not args.no_browser and not webbrowser.open(url):
            print("브라우저 주소창에서 위 대시보드 주소를 여세요.", file=sys.stderr)
        return

    from . import chatgpt_register

    if args.command == "provider-status":
        token = provider_daemon.load_or_create_token(home)
        probe = provider_daemon.probe_health(port, token)
        state = "stopped" if probe is None else "running" if probe.get("state") == "ours" else "foreign"
        _json({"state": state, "port": port, "dashboard_url": url,
               "registration": chatgpt_register.inspect_registration(home, port)})
        return

    from .macos_agent import replacing_agent

    agent = (replacing_agent(home, port) if sys.platform == "darwin" and not args.no_launch_agent
             else nullcontext(None))
    with redirect_stdout(sys.stderr), agent as service:
        registration = chatgpt_register.apply_registration(home, port=port)
    _json({"registration": registration, "launch_agent": service, "dashboard_url": url})


def main():
    parser = argparse.ArgumentParser(description="Run the standalone Codex Bridge MCP server")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("stdio", help="Serve a single trusted local MCP client")
    local = sub.add_parser("codex-workers", help="Serve sandboxed project workers to local Codex over stdio")
    local.add_argument("--workspace", required=True, help="Absolute path of the trusted project")
    local.add_argument("--codex", required=True, help="Absolute path to the installed Codex CLI")
    local.add_argument("--allow-write", action="store_true", help="Allow one project writer at a time")
    http = sub.add_parser("http", help="Serve Streamable HTTP on loopback")
    http.add_argument("--port", type=int, default=8765)
    http.add_argument("--with-go", action="store_true",
                      help="Enable paid OpenDesign Go for automatic failover during this run")
    state = sub.add_parser("status", help="Check local configuration (offline by default)")
    state.add_argument("--quota", action="store_true", help="Also read approved OpenDesign workspace credits")
    sub.add_parser("quota-login", help="Link a separate OpenDesign workspace for quota lookup in a terminal")
    sub.add_parser("quota-disconnect", help="Remove only this MCP's local OpenDesign quota credential")
    sub.add_parser("doctor", help="Check state, TLS and provider dependencies offline")
    login = sub.add_parser("dot-login", help="Open interactive sign-in for this MCP's separate Dot profile")
    login.add_argument("--reauth", action="store_true", help="Sign in to the same Dot account again")
    login.add_argument("--no-browser", action="store_true", help="Show the login URL on a terminal")

    provider_commands = {
        "provider": "Serve the session provider and dashboard on loopback",
        "provider-auth": "Print the local provider bearer token",
        "provider-status": "Inspect the provider and desktop registration",
        "provider-stop": "Stop the verified local provider",
        "dashboard": "Start the local dashboard and open it",
        "register-chatgpt": "Register the MCP server and session model provider",
    }
    for name, description in provider_commands.items():
        command = sub.add_parser(name, help=description)
        command.add_argument("--port", type=_port, default=8766)
        if name == "provider":
            command.add_argument("--with-go", action="store_true")
        elif name == "provider-auth":
            command.add_argument("--home", metavar="PATH")
            command.add_argument("--no-autostart", action="store_true")
        elif name in ("provider-stop", "provider-status"):
            command.add_argument("--home", metavar="PATH")
        elif name == "dashboard":
            command.add_argument("--no-browser", action="store_true")
        elif name == "register-chatgpt":
            command.add_argument("--no-launch-agent", action="store_true")
    for name in ("opendesign-key", "opencode-go-key"):
        command = sub.add_parser(name, help="Manage the private API key in a terminal")
        command.add_argument("--remove", action="store_true")
        command.add_argument("--no-verify", action="store_true")

    args = parser.parse_args()
    try:
        if args.command == "provider-auth":
            return _provider_auth(args)
        if args.command in provider_commands:
            return _provider_command(parser, args)
        if args.command in ("opendesign-key", "opencode-go-key"):
            return _key_command(parser, args)
        if args.command == "doctor":
            return _doctor()
        if args.command == "dot-login":
            print(runner.login(reauth=args.reauth, browser=not args.no_browser))
            return
        if args.command in ("quota-login", "quota-disconnect"):
            runner.quota(args.command)
            print("한도 조회를 연결했습니다." if args.command == "quota-login" else "이 MCP에서 한도 조회 연결을 해제했습니다.")
            return
        runner.state_dir()
        from .server import create_server, http_app, status
        if args.command == "codex-workers":
            from .codex_workers import create_workers
            app = create_workers(args.workspace, args.codex, args.allow_write)
            with _shutdown_signals("SIGTERM", "SIGHUP", cleanup=app.workers.release_profiles):
                app.run(transport="stdio")
        elif args.command == "http":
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
                create_server(archive_grace=0.75).run(transport="stdio")
        else:
            from .effort import choices
            print(json.dumps({"lanes": asyncio.run(status(include_quota=args.quota)), "effort": choices()},
                             ensure_ascii=False, indent=2))
    except (LaneError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
