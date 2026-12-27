"""Absolute-path entry point for MCP clients that cannot set a working directory."""
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent)]
from bridge_mcp.__main__ import main

if __name__ == "__main__":
    main()
