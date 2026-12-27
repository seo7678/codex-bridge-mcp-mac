"""Process generation and child implementation versions used during handoff."""
from __future__ import annotations

import ctypes
import hashlib
import os
import subprocess
import sys
import time
from functools import lru_cache
from pathlib import Path


def process_created(pid=None):
    """OS creation token, or None if the process cannot be identified."""
    pid = os.getpid() if pid is None else pid
    try:
        if os.name == "nt":
            from ctypes import wintypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            kernel.OpenProcess.restype = wintypes.HANDLE
            kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
            kernel.CloseHandle.argtypes = [wintypes.HANDLE]
            handle = kernel.OpenProcess(0x1000, False, pid)
            if not handle:
                return None
            try:
                created, exited, kernel_time, user = (wintypes.FILETIME() for _ in range(4))
                if kernel.GetProcessTimes(handle, ctypes.byref(created), ctypes.byref(exited),
                                          ctypes.byref(kernel_time), ctypes.byref(user)):
                    return (created.dwHighDateTime << 32) | created.dwLowDateTime
            finally:
                kernel.CloseHandle(handle)
        elif sys.platform == "darwin":
            class BSDInfo(ctypes.Structure):
                _fields_ = [(name, ctypes.c_uint32) for name in
                            ("flags", "status", "xstatus", "pid", "ppid", "uid", "gid",
                             "ruid", "rgid", "svuid", "svgid", "rfu")]
                _fields_ += [("comm", ctypes.c_char * 16), ("name", ctypes.c_char * 32)]
                _fields_ += [(name, ctypes.c_uint32) for name in
                             ("nfiles", "pgid", "pjobc", "e_tdev", "e_tpgid")]
                _fields_ += [("nice", ctypes.c_int32), ("start_sec", ctypes.c_uint64),
                             ("start_usec", ctypes.c_uint64)]
            if ctypes.sizeof(BSDInfo) != 136:
                return None
            libproc = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
            libproc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                            ctypes.c_void_p, ctypes.c_int]
            info = BSDInfo()
            if libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info)) == ctypes.sizeof(info):
                return info.start_sec * 1000000 + info.start_usec
        elif sys.platform.startswith("linux"):
            # /proc's starttime is stable across PID reuse (clock ticks since boot).
            raw = Path("/proc/%d/stat" % pid).read_text(encoding="utf-8")
            return int(raw.rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, AttributeError):
        pass
    return None


def creation_token(pid):
    """The watchdog's name for process_created(pid)."""
    return process_created(pid)


@lru_cache(maxsize=128)
def _windows_cim_creation(pid, _interval):
    # CIM can see the creation time of a service that denies OpenProcess.
    # Cache briefly so an inconclusive query doesn't launch PowerShell every tick.
    command = ("$p = Get-CimInstance Win32_Process -Filter 'ProcessId = %d' -ErrorAction Stop; "
               "if ($p.CreationDate) { $p.CreationDate.ToFileTimeUtc() }") % pid
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=3, check=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        return int(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def inaccessible_pid_reused(pid, created):
    """True only if Windows confirms a different generation at an unreadable PID."""
    if os.name != "nt" or not isinstance(created, int) or created <= 0:
        return False
    actual = _windows_cim_creation(pid, int(time.monotonic()) // 30)
    # CIM timestamps have microsecond precision, versus 100 ns for FILETIME.
    return actual is not None and abs(actual - created) >= 10


def process_alive(pid, created):
    actual = process_created(pid)
    if actual is not None:
        return created is None or actual == created
    if os.name == "nt":
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if handle:
            kernel.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == 5 and not inaccessible_pid_reused(pid, created)
    else:
        try:
            os.kill(pid, 0)
            return True  # Unknown generation is not evidence of a stale endpoint.
        except PermissionError:
            return True
        except OSError:
            pass
    return False


def code_version(role):
    files = {"relay": ("unix_relay.py", "anthropic_https.py", "proc_identity.py"),
             "https": ("anthropic_https.py", "proc_identity.py", "backends/claude_primary_login.py",
                       "backends/claude_saved_login.py", "backends/claude_auth.py",
                       "backends/claude_login.py", "backends/login_lifecycle.py"),
             "picker": ("desktop_picker.py", "anthropic_https.py", "proc_identity.py")}[role]
    digest = hashlib.sha1()
    for name in files:
        digest.update((Path(__file__).resolve().parent / name).read_bytes())
    return digest.hexdigest()
