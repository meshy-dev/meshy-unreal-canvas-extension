"""Where the extension keeps its Meshy sign-in, protected by the operating system.

The session (OAuth client id, tokens) is one JSON document. On Windows it is encrypted with DPAPI for the current
Windows account and kept in a file; on macOS it lives in the login Keychain; on Linux in the Secret Service
(``secret-tool``). Nothing here is ever written in plain text. Stdlib only.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

SERVICE = "meshy-unreal-canvas"
ACCOUNT = "session"


def state_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        path = base / "Meshy" / "UnrealCanvas"
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "Meshy" / "UnrealCanvas"
    else:
        base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
        path = base / "meshy-unreal-canvas"
    path.mkdir(parents=True, exist_ok=True)
    return path


# --- Windows: DPAPI ------------------------------------------------------------------------------------------------

def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buffer = ctypes.create_string_buffer(data, len(data))
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    result = Blob()
    entropy_bytes = SERVICE.encode()
    entropy_buffer = ctypes.create_string_buffer(entropy_bytes, len(entropy_bytes))
    entropy = Blob(len(entropy_bytes), ctypes.cast(entropy_buffer, ctypes.POINTER(ctypes.c_char)))
    flags = 0x1  # CRYPTPROTECT_UI_FORBIDDEN
    if protect:
        ok = crypt32.CryptProtectData(ctypes.byref(source), None, ctypes.byref(entropy), None, None, flags,
                                      ctypes.byref(result))
    else:
        ok = crypt32.CryptUnprotectData(ctypes.byref(source), None, ctypes.byref(entropy), None, None, flags,
                                        ctypes.byref(result))
    if not ok:
        raise OSError("Windows could not " + ("protect" if protect else "read") + " the Meshy session")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel32.LocalFree(result.pbData)


def _session_file() -> Path:
    return state_dir() / "session.bin"


# --- Backends ------------------------------------------------------------------------------------------------------

def _read_raw() -> bytes | None:
    if sys.platform == "win32":
        path = _session_file()
        return _dpapi(path.read_bytes(), protect=False) if path.is_file() else None
    if sys.platform == "darwin":
        run = subprocess.run(["security", "find-generic-password", "-s", SERVICE, "-a", ACCOUNT, "-w"],
                             capture_output=True)
        return run.stdout.strip() if run.returncode == 0 else None
    run = subprocess.run(["secret-tool", "lookup", "service", SERVICE, "account", ACCOUNT], capture_output=True)
    return run.stdout.strip() if run.returncode == 0 and run.stdout.strip() else None


def _write_raw(data: bytes) -> None:
    if sys.platform == "win32":
        path = _session_file()
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(_dpapi(data, protect=True))
        tmp.replace(path)
        return
    if sys.platform == "darwin":
        # The Keychain item is replaced in place (-U). The value goes on argv for a moment: `security` has no
        # non-interactive way to read it from stdin.
        run = subprocess.run(["security", "add-generic-password", "-U", "-s", SERVICE, "-a", ACCOUNT, "-w",
                              data.decode()], capture_output=True)
    else:
        run = subprocess.run(["secret-tool", "store", "--label", "Meshy for Unreal Canvas", "service", SERVICE,
                              "account", ACCOUNT], input=data, capture_output=True)
    if run.returncode != 0:
        raise OSError("Could not save the Meshy session in the system keychain")


def _delete_raw() -> None:
    if sys.platform == "win32":
        _session_file().unlink(missing_ok=True)
    elif sys.platform == "darwin":
        subprocess.run(["security", "delete-generic-password", "-s", SERVICE, "-a", ACCOUNT], capture_output=True)
    else:
        subprocess.run(["secret-tool", "clear", "service", SERVICE, "account", ACCOUNT], capture_output=True)


# --- Public API ----------------------------------------------------------------------------------------------------

def load() -> dict:
    try:
        raw = _read_raw()
    except (OSError, FileNotFoundError):
        return {}
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def save(session: dict) -> None:
    _write_raw(json.dumps(session, separators=(",", ":")).encode())


def clear() -> None:
    _delete_raw()


def try_lock(handle) -> bool:
    """Lock an open file for this process, or return False while another holder has it. The system frees the lock when
    the file closes or the process ends."""
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def unlock(handle) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


@contextlib.contextmanager
def locked(wait=None, timeout: float = 120.0):
    """Hold the session lock across processes, so only one refresh runs at a time (Meshy rotates refresh tokens:
    two refreshes racing with the same token sign the user out). ``wait`` gets a message while another process
    holds it."""
    path = state_dir() / "session.lock"
    handle = open(path, "a+b")
    deadline = time.monotonic() + timeout
    told = False
    try:
        while not try_lock(handle):
            if time.monotonic() > deadline:
                raise TimeoutError("Another Meshy sign-in is still running")
            if wait and not told:
                wait("Waiting for another Meshy sign-in to finish")
                told = True
            time.sleep(0.25)
        yield
    finally:
        unlock(handle)
        handle.close()
