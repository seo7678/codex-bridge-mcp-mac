import argparse
import asyncio
from getpass import getpass
import json
import os
import sys

from .errors import LaneError
from .runner import invoke, state_dir


def main():
    parser = argparse.ArgumentParser(description="Run the standalone Codex Bridge MCP server")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("stdio", help="Serve a single trusted local MCP client")
    http = sub.add_parser("http", help="Serve Streamable HTTP on loopback")
    http.add_argument("--port", type=int, default=8765)
    http.add_argument("--with-go", action="store_true",
                      help="Enable paid OpenDesign Go for automatic failover during this run")
    sub.add_parser("status", help="Check local configuration only")
    sub.add_parser("dot-login", help="Open interactive sign-in for this MCP's separate Dot profile")
    args = parser.parse_args()
    try:
        state_dir()
        if args.command == "dot-login":
            print(invoke("dot_astra", "login"))
            return
        from .server import create_server, http_app, status
        if args.command == "http":
            import uvicorn
            if not 1 <= args.port <= 65535:
                parser.error("port must be between 1 and 65535")
            if args.with_go:
                if not os.environ.get("BRIDGE_MCP_OPENDESIGN_KEY"):
                    if not sys.stdin.isatty():
                        parser.error("Use an interactive terminal or set BRIDGE_MCP_OPENDESIGN_KEY.")
                    os.environ["BRIDGE_MCP_OPENDESIGN_KEY"] = getpass("OpenDesign Go key (paid): ")
                os.environ["BRIDGE_MCP_ALLOW_OPENDESIGN_GO"] = "1"
                configured = invoke("opendesign_go")
                if not configured["configured"]:
                    parser.error(configured["detail"])
            app = http_app()
            print(f"MCP http://127.0.0.1:{args.port}/mcp", file=sys.stderr)
            if os.environ.get("BRIDGE_MCP_ALLOW_OPENDESIGN_GO") == "1":
                print("OpenDesign Go enabled. Automatic failover can spend your balance.", file=sys.stderr)
            uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False,
                        access_log=False, log_level="warning")
        elif args.command == "stdio":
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
