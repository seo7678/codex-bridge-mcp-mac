"""Install a pinned native CLI into this MCP's private bin, never the system PATH."""
import argparse
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import zipfile
from contextlib import contextmanager
from hashlib import file_digest
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows runs the offline installer tests.
    fcntl = None

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from bridge_mcp import runner as _runner
from bridge_mcp.errors import LaneError

VERSION = "1.19.6"
URL = f"https://github.com/anomalyco/opencode/releases/download/v{VERSION}/opencode-darwin-arm64.zip"
SHA256 = "c0be3f34dde2fdcb31b25120f303c6ed5b69b828f16e5e0fbecff21a882adda1"
MAX_BINARY_SIZE = 512 * 1024 * 1024


def sha256(path: Path) -> str:
    with path.open("rb") as reader:
        return file_digest(reader, "sha256").hexdigest()


def unpack(archive: Path, binary: Path):
    if sha256(archive) != SHA256:
        raise RuntimeError("OpenCode checksum mismatch. No executable installed.")
    with zipfile.ZipFile(archive) as bundle:
        entries = [f for f in bundle.infolist() if Path(f.filename).name == "opencode"]
        if len(entries) != 1 or not (0 < entries[0].file_size < MAX_BINARY_SIZE):
            raise RuntimeError("Unexpected OpenCode archive")
        with bundle.open(entries[0]) as reader, binary.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
    binary.chmod(0o700)


def standalone(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and (os.name != "posix" or info.st_uid == os.getuid()))


def private_file(info: os.stat_result) -> bool:
    return standalone(info) and (os.name != "posix" or not info.st_mode & 0o022)


@contextmanager
def install_lock(path: Path):
    if fcntl is None:
        yield
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not private_file(os.fstat(fd)):
            raise SystemExit("Expected a private, standalone install.lock.")
        deadline = time.monotonic() + 60
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SystemExit("Timed out waiting for OpenCode install.lock.") from None
                time.sleep(0.2)
        yield
    finally:
        os.close(fd)  # Also releases flock. Never unlink a lock other installers may hold.


def cache_matches(target: Path, manifest: Path) -> bool:
    if not target.exists() or not manifest.is_file():
        return False
    info = target.lstat()
    metadata = manifest.lstat()
    if not private_file(info) or not private_file(metadata):
        return False
    if os.name == "posix" and (not os.access(target, os.X_OK) or stat.S_IMODE(metadata.st_mode) != 0o600):
        return False
    try:
        record = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (isinstance(record, dict) and record.get("version") == VERSION
            and record.get("archive_sha256") == SHA256 and record.get("size") == info.st_size
            and record.get("binary_sha256") == sha256(target))


def write_manifest(manifest: Path, base: Path, digest: str, size: int):
    record = {"version": VERSION, "archive_sha256": SHA256, "binary_sha256": digest, "size": size}
    # The private staging directory is on the destination filesystem.
    temp = base / manifest.name
    with temp.open("x", encoding="utf-8") as out:
        temp.chmod(0o600)
        json.dump(record, out)
        out.flush()
        os.fsync(out.fileno())
    if manifest.is_symlink():
        raise SystemExit("Refusing to replace a symlinked OpenCode manifest.")
    os.replace(temp, manifest)


def download(archive: Path):
    try:
        subprocess.run(["/usr/bin/curl", "-q", "-fsSL", "--proto", "=https",
                        "--proto-redir", "=https", "--connect-timeout", "15",
                        "--max-time", "600", "--retry", "2", "--output", str(archive), URL],
                       check=True)
    except subprocess.CalledProcessError as exc:
        reason = "timed out" if exc.returncode == 28 else "failed"
        raise SystemExit(f"OpenCode download {reason} (curl {exc.returncode}). "
                         "Check network and HTTPS access to GitHub releases.") from None


def verify_architecture(binary: Path):
    try:
        desc = subprocess.check_output(["/usr/bin/file", "-b", str(binary)], text=True)
    except subprocess.CalledProcessError:
        raise SystemExit("Could not inspect OpenCode with /usr/bin/file.") from None
    if "arm64" not in desc or "Mach-O" not in desc:
        raise SystemExit("Expected a Mach-O arm64 OpenCode executable.")


def verify_version(binary: Path, base: Path, env: dict[str, str]):
    try:
        result = subprocess.check_output([str(binary), "--version"], timeout=60,
                                         env=env, cwd=base, text=True)
    except subprocess.TimeoutExpired:
        raise SystemExit("OpenCode --version timed out after 60 seconds.") from None
    except (PermissionError, subprocess.CalledProcessError) as exc:
        raise SystemExit(
            f"OpenCode --version failed ({exc}). Check Gatekeeper and code signing. "
            "Staged files are temporary. Set cli to the executable to inspect, then run:\n"
            '/usr/bin/file "$cli"\n'
            '/usr/bin/codesign --verify --strict --verbose=2 "$cli"\n'
            '/usr/bin/xattr -l "$cli"'
        ) from None
    if result.strip() != VERSION:
        raise SystemExit(f"OpenCode version mismatch. Expected {VERSION}.")


def publish(binary: Path, target: Path, digest: str) -> int | None:
    if not target.exists():
        staged_inode = binary.stat().st_ino
        try:
            os.link(binary, target)
        except FileExistsError:
            pass  # Another publisher won. Validate its file below.
        except OSError as exc:
            raise SystemExit(f"Cannot publish OpenCode with a hard link ({exc}). "
                             "Use a local filesystem supporting hard links.") from None
        else:
            binary.unlink()
            created_inode = target.lstat().st_ino
            if created_inode != staged_inode:
                raise SystemExit("OpenCode changed during installation.")
            return created_inode
    if target.is_symlink() or not standalone(target.lstat()):
        raise SystemExit("Expected a standalone executable in the private bin directory.")
    if sha256(target) != digest:
        raise SystemExit("Another OpenCode version exists. Preserving the existing file.")
    target.chmod(0o700)
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="Re-download and verify the pinned archive")
    args = parser.parse_args(argv)
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise SystemExit("Native Apple Silicon Python required.")
    try:
        home = _runner.ensure_state_dir()
        directory = _runner.ensure_private_dir(home / "bin")
        env = _runner.worker_env("opencode_free", home)
        target = directory / "opencode"
        manifest = directory / "opencode.manifest.json"
        with install_lock(directory / "install.lock"), tempfile.TemporaryDirectory(dir=directory) as temp:
            if target.is_symlink() or manifest.is_symlink():
                raise SystemExit("Refusing to install over a symlinked OpenCode or manifest.")
            base = Path(temp)
            if not args.force and cache_matches(target, manifest):
                verify_architecture(target)
                verify_version(target, base, env)
                print(f"Verified OpenCode {VERSION} (macOS arm64, cached)")
                return

            archive = base / "opencode.zip"
            binary = base / "opencode"
            download(archive)
            unpack(archive, binary)
            verify_architecture(binary)
            verify_version(binary, base, env)
            digest, size = sha256(binary), binary.stat().st_size
            created_inode = publish(binary, target, digest)
            try:
                verify_version(target, base, env)
            except BaseException:
                if created_inode is not None and target.exists() and target.lstat().st_ino == created_inode:
                    target.unlink()
                raise
            write_manifest(manifest, base, digest, size)
    except (LaneError, OSError, RuntimeError, zipfile.BadZipFile) as exc:
        raise SystemExit(f"OpenCode installation failed: {exc}") from None
    print(f"Verified OpenCode {VERSION} (macOS arm64)")


if __name__ == "__main__":
    main()
