"""Check local Codex launchers before invoking the app server."""

import os
import stat
import sys
from pathlib import Path

# Linux ELF, 64-bit Mach-O, and macOS universal binaries.
_NATIVE_HEADERS = (b"\x7fELF", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")


class UnsafeExecutable(ValueError):
    """A candidate exists but is unsuitable for automatic hook approval."""


def _check_directory(directory):
    for parent in (directory, *directory.parents):
        info = parent.stat()
        if info.st_uid not in (0, os.geteuid()):
            raise UnsafeExecutable(f"untrusted owner of {parent}")
        # A private subdirectory of a root-owned sticky directory is fine.
        if parent != directory and info.st_uid == 0 and info.st_mode & stat.S_ISVTX:
            continue
        # macOS /Applications and Homebrew directories can be admin-writable.
        admin = (
            sys.platform == "darwin"
            and info.st_gid == 80
            and (
                parent == Path("/Applications")
                or any(parent.is_relative_to(prefix) for prefix in ("/opt/homebrew", "/usr/local"))
            )
        )
        if info.st_mode & stat.S_IWOTH or (info.st_mode & stat.S_IWGRP and not admin):
            raise UnsafeExecutable(f"shared writable directory {parent}")


def _check_path(path):
    if any(c in str(path) for c in "\0\r\n"):
        raise UnsafeExecutable("invalid Codex executable path")
    try:
        target = path.resolve(strict=True)
    except RuntimeError as exc:
        raise UnsafeExecutable(f"cannot resolve {path}") from exc
    info = target.stat()
    if not stat.S_ISREG(info.st_mode) or not os.access(target, os.X_OK):
        raise UnsafeExecutable(f"expected executable file at {path}")
    if info.st_uid not in (0, os.geteuid()) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise UnsafeExecutable(f"untrusted ownership or permissions on {target}")
    # npm links codex to its JS launcher. Homebrew can use a platform suffix.
    npm = target.parts[-4:] == ("@openai", "codex", "bin", "codex.js")
    if target.name != "codex" and not target.name.startswith("codex-") and not npm:
        raise UnsafeExecutable(f"unexpected Codex executable name at {target}")
    for directory in {path.parent.resolve(strict=True), target.parent}:
        _check_directory(directory)
    # Reject arbitrary scripts named codex before the compatibility probe.
    with target.open("rb") as stream:
        header = stream.read(32)
    if npm:
        if not header.startswith(b"#!/usr/bin/env node\n"):
            raise UnsafeExecutable(f"unexpected npm launcher at {target}")
    elif header[:4] not in _NATIVE_HEADERS:
        raise UnsafeExecutable(f"expected native Codex binary at {target}")
    return str(path)


def resolve_executable(candidate: str, *, explicit: bool = False) -> str:
    """Use only absolute paths, or look up the standard codex command on PATH."""
    if candidate == "codex" and not explicit:
        unsafe = None
        for directory in os.get_exec_path():
            if not os.path.isabs(directory) or os.path.realpath(directory) == os.getcwd():
                continue
            try:
                return _check_path(Path(directory) / candidate)
            except FileNotFoundError:
                continue
            except UnsafeExecutable as exc:
                unsafe = exc
        if unsafe:
            raise unsafe
        raise FileNotFoundError("codex not found on PATH")
    if not os.path.isabs(candidate):
        raise UnsafeExecutable("use an absolute Codex executable path")
    return _check_path(Path(candidate))
