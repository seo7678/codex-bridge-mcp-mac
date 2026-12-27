"""Install a pinned native CLI into this MCP's private bin, never the system PATH."""
from hashlib import file_digest
from pathlib import Path
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge_mcp.runner import state_dir, worker_env

VERSION = "1.19.6"
URL = f"https://github.com/anomalyco/opencode/releases/download/v{VERSION}/opencode-darwin-arm64.zip"
SHA256 = "c0be3f34dde2fdcb31b25120f303c6ed5b69b828f16e5e0fbecff21a882adda1"


def unpack(archive: Path, binary: Path):
    with archive.open("rb") as reader:
        if file_digest(reader, "sha256").hexdigest() != SHA256:
            raise RuntimeError("OpenCode checksum mismatch. No executable installed.")
    with zipfile.ZipFile(archive) as bundle:
        entries = [f for f in bundle.infolist() if Path(f.filename).name == "opencode"]
        if len(entries) != 1 or not (0 < entries[0].file_size < 512 * 1024 * 1024):
            raise RuntimeError("Unexpected OpenCode archive")
        with bundle.open(entries[0]) as reader, binary.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
    binary.chmod(0o700)


def main():
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise SystemExit("Native Apple Silicon Python required.")
    home = state_dir()
    directory = home / "bin"
    target = directory / "opencode"
    if directory.is_symlink() or target.is_symlink() or directory.resolve() != directory:
        raise SystemExit("Refusing to install over a linked path.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        base = Path(temp)
        binary = base / "opencode"
        archive = base / "opencode.zip"
        subprocess.run(["/usr/bin/curl", "-q", "-fsSL", "--proto", "=https",
                        "--proto-redir", "=https", "--max-time", "90", "--retry", "1",
                        "--output", str(archive), URL], check=True)
        unpack(archive, binary)
        desc = subprocess.check_output(["/usr/bin/file", "-b", str(binary)], text=True)
        if "arm64" not in desc or "Mach-O" not in desc:
            raise SystemExit("The official archive did not contain an Apple Silicon executable.")
        if target.exists():
            if not target.is_file() or target.stat().st_nlink != 1:
                raise SystemExit("Expected a standalone executable in the private bin directory.")
            with target.open("rb") as existing, binary.open("rb") as official:
                if file_digest(existing, "sha256").digest() != file_digest(official, "sha256").digest():
                    raise SystemExit("Another OpenCode version exists. Preserving the existing file.")
            target.chmod(0o700)
        else:
            # Atomic create without overwriting an existing file.
            os.link(binary, target)
            binary.unlink()
        result = subprocess.check_output([str(target), "--version"], timeout=15,
                                        env=worker_env("opencode_free", home), cwd=base, text=True)
        if result.strip() != VERSION:
            raise SystemExit("Unexpected OpenCode version.")
    print(f"Verified OpenCode {VERSION} (macOS arm64)")


if __name__ == "__main__":
    main()
