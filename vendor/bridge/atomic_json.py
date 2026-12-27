"""Dependency-light, same-directory atomic JSON persistence."""
import json
import os
import tempfile


def atomic_write_json(path, value, *, trailing_newline=True, newline="\n",
                      prefix=None, create_parent=True):
    """Write UTF-8 JSON atomically, defaulting to two-space indent and final LF.

    Legacy installers can retain native newlines (``newline=None``) and omit
    the final newline without giving up same-directory atomic replacement.
    Providers can retain their temp prefix and prepare/harden the parent before
    calling with ``create_parent=False``; permission policy stays with callers.
    """
    if create_parent:
        path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=path.name + "." if prefix is None else prefix,
        suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as stream:
            json.dump(value, stream, indent=2, ensure_ascii=False)
            if trailing_newline:
                stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
