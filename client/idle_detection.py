"""
Idle detection for the client — lets client_agent.py skip sending a heartbeat while
the user hasn't touched the keyboard/mouse for a while, so that idle time is never
counted as office/remote presence (see README, "Простой не считается рабочим временем").

The only reliable way to read idle time on Windows is GetLastInputInfo(), and it only
reports the session of the process that calls it. Where that process runs therefore
decides how idle time has to be measured:

1. The agent runs inside the user's own session (Startup shortcut, logon script, per-user
   task): call GetLastInputInfo() directly.

2. The agent runs as SYSTEM in Session 0 (GPO startup script / service / SYSTEM task) —
   the situation at WSP, where nothing can be started as the user. GetLastInputInfo()
   is meaningless there ("no input since boot"), which is what silenced every client five
   minutes after boot in v3.9. Instead the agent starts a tiny PROBE process inside the
   user's session (WTSQueryUserToken + CreateProcessAsUser — SYSTEM may do this without
   any user involvement). The probe calls GetLastInputInfo() and reports the result as
   its EXIT CODE (see encode_probe_exit_code) — no pipes, files, ACLs or console needed,
   and it works from a --noconsole exe.

Everything here FAILS OPEN: any reading that cannot be trusted (probe missing, could not
be launched, timed out, crashed, exit code outside the agreed range) is reported as
unreliable, and the caller then sends the heartbeat as usual. A missing idle reading must
never be able to silence a legitimately present person.
"""
from __future__ import annotations

import ctypes
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional, Sequence

# --- ctypes layouts ---------------------------------------------------------------
# Defined for every platform (no Win32 calls here) so the struct layout can be checked
# by tests on any OS. WCHAR fields are declared as c_uint16 arrays (c_wchar is 4 bytes
# on Linux) — we never read the names here, only keep the offsets right.


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint32), ("dwTime", ctypes.c_uint32)]


class _WTSINFOEX_LEVEL1(ctypes.Structure):
    # WTSINFOEX_LEVEL1_W from wtsapi32.h. LARGE_INTEGER members are 8-byte aligned, so
    # ctypes inserts the same 4 bytes of padding before LogonTime that MSVC does.
    _fields_ = [
        ("SessionId", ctypes.c_uint32),
        ("SessionState", ctypes.c_int32),
        ("SessionFlags", ctypes.c_int32),
        ("WinStationName", ctypes.c_uint16 * 33),  # WINSTATIONNAME_LENGTH + 1
        ("UserName", ctypes.c_uint16 * 21),  # USERNAME_LENGTH + 1
        ("DomainName", ctypes.c_uint16 * 18),  # DOMAIN_LENGTH + 1
        ("LogonTime", ctypes.c_int64),
        ("ConnectTime", ctypes.c_int64),
        ("DisconnectTime", ctypes.c_int64),
        ("LastInputTime", ctypes.c_int64),
        ("CurrentTime", ctypes.c_int64),
        ("IncomingBytes", ctypes.c_uint32),
        ("OutgoingBytes", ctypes.c_uint32),
        ("IncomingFrames", ctypes.c_uint32),
        ("OutgoingFrames", ctypes.c_uint32),
        ("IncomingCompressedBytes", ctypes.c_uint32),
        ("OutgoingCompressedBytes", ctypes.c_uint32),
    ]


class _WTSINFOEX(ctypes.Structure):
    # WTSINFOEXW: a DWORD Level, then a union whose only member is the Level 1 struct.
    _fields_ = [("Level", ctypes.c_uint32), ("Data", _WTSINFOEX_LEVEL1)]


_WTS_SESSION_INFO_EX = 25  # WTS_INFO_CLASS value WTSSessionInfoEx
_HUNDRED_NS_PER_SECOND = 10_000_000


@dataclass
class IdleReading:
    seconds: float  # meaningful only when reliable
    method: str  # "getlastinputinfo" | "wts_session_info" | "unavailable"
    reliable: bool  # False -> caller must treat the person as ACTIVE (fail open)
    detail: str = ""  # human-readable note, used in logs / --diagnose


def _unreliable(method: str, detail: str) -> IdleReading:
    return IdleReading(0.0, method, False, detail)


def current_process_session_id() -> Optional[int]:
    """Windows session this process runs in (0 = services / SYSTEM tasks), or None."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcessId.restype = ctypes.c_uint32
        session = ctypes.c_uint32()
        if not kernel32.ProcessIdToSessionId(
            kernel32.GetCurrentProcessId(), ctypes.byref(session)
        ):
            return None
        return int(session.value)
    except Exception:
        return None


def idle_via_getlastinputinfo() -> IdleReading:
    """Idle time of the desktop this process is attached to. Only meaningful in a real
    interactive session — never call it for a Session-0 process (see module docstring)."""
    if sys.platform != "win32":
        return _unreliable("getlastinputinfo", "not Windows")
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetTickCount.restype = ctypes.c_uint32  # default restype is a SIGNED int

        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return _unreliable("getlastinputinfo", "GetLastInputInfo failed")

        # Both values are 32-bit millisecond tick counters that wrap every ~49.7 days;
        # modular subtraction gives the right delta across the wrap. (The previous
        # version read GetTickCount() as a signed int, which goes negative after ~24.9
        # days of uptime and silently disabled idle detection on long-running PCs.)
        idle_ms = (kernel32.GetTickCount() - info.dwTime) & 0xFFFFFFFF
        return IdleReading(idle_ms / 1000.0, "getlastinputinfo", True)
    except Exception as exc:  # fail open
        return _unreliable("getlastinputinfo", f"{type(exc).__name__}: {exc}")


def idle_via_wts(session_id: int) -> IdleReading:
    """Idle time of a specific terminal-services session, from the session's own
    LastInputTime. Works from any process, including SYSTEM in Session 0."""
    if sys.platform != "win32":
        return _unreliable("wts_session_info", "not Windows")
    try:
        from ctypes import wintypes

        wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)
        wtsapi32.WTSQuerySessionInformationW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        wtsapi32.WTSQuerySessionInformationW.restype = wintypes.BOOL
        wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
        wtsapi32.WTSFreeMemory.restype = None

        buffer = ctypes.c_void_p()
        returned = wintypes.DWORD()
        # WTS_CURRENT_SERVER_HANDLE is NULL.
        if not wtsapi32.WTSQuerySessionInformationW(
            None, session_id, _WTS_SESSION_INFO_EX, ctypes.byref(buffer), ctypes.byref(returned)
        ):
            return _unreliable("wts_session_info", f"WTSQuerySessionInformation failed (winerror {ctypes.get_last_error()})")

        try:
            if not buffer.value or returned.value < ctypes.sizeof(_WTSINFOEX):
                return _unreliable("wts_session_info", f"unexpected buffer size {returned.value}")
            info = ctypes.cast(buffer, ctypes.POINTER(_WTSINFOEX)).contents
            level = info.Level
            last_input = info.Data.LastInputTime
            current = info.Data.CurrentTime
        finally:
            wtsapi32.WTSFreeMemory(buffer)

        if level != 1:
            return _unreliable("wts_session_info", f"unexpected info level {level}")
        if last_input <= 0:
            # Some Windows builds never fill this in for the console session.
            return _unreliable("wts_session_info", "session reports no LastInputTime (0)")
        if current <= 0:
            return _unreliable("wts_session_info", "session reports no CurrentTime (0)")

        idle_seconds = max(0.0, (current - last_input) / _HUNDRED_NS_PER_SECOND)
        return IdleReading(idle_seconds, "wts_session_info", True)
    except Exception as exc:  # fail open
        return _unreliable("wts_session_info", f"{type(exc).__name__}: {exc}")


# --- probe protocol --------------------------------------------------------------
# The probe returns idle seconds as its process exit code, offset into a range that no
# ordinary exit status falls in: 0/1 (normal/Python error), 259 (STILL_ACTIVE) and
# 0xC0000000+ (crashes, e.g. access violation) are all outside it, so a dying probe can
# never be mistaken for "idle for N years".
PROBE_CODE_BASE = 0x20000000
PROBE_CODE_MAX_SECONDS = 0x0FFFFFFF
PROBE_CODE_FAILED = 2  # probe ran but GetLastInputInfo failed (outside the valid range)


def encode_probe_exit_code(idle: IdleReading) -> int:
    if not idle.reliable:
        return PROBE_CODE_FAILED
    return PROBE_CODE_BASE + min(int(idle.seconds), PROBE_CODE_MAX_SECONDS)


def decode_probe_exit_code(code: int) -> Optional[float]:
    """Idle seconds encoded in a probe's exit code, or None if the code is not one."""
    if PROBE_CODE_BASE <= code <= PROBE_CODE_BASE + PROBE_CODE_MAX_SECONDS:
        return float(code - PROBE_CODE_BASE)
    return None


def _enable_privileges(names: Sequence[str]) -> None:
    """Best effort: SYSTEM normally holds these already, this just makes sure they are on."""
    try:
        import win32api
        import win32con
        import win32security

        token = win32security.OpenProcessToken(
            win32api.GetCurrentProcess(), win32con.TOKEN_ADJUST_PRIVILEGES | win32con.TOKEN_QUERY
        )
    except Exception:
        return
    for name in names:
        try:
            luid = win32security.LookupPrivilegeValue(None, name)
            win32security.AdjustTokenPrivileges(token, False, [(luid, win32con.SE_PRIVILEGE_ENABLED)])
        except Exception:
            pass


def idle_via_probe(session_id: int, command: Sequence[str], timeout_seconds: float = 20.0) -> IdleReading:
    """Runs `command` (the probe: a tiny exe, or this exe with --idle-probe) inside
    `session_id` as that session's user and returns the idle time it reports. Must be
    called by a SYSTEM process; the probe's executable must be readable/executable by the
    user (e.g. under C:\\Program Files), otherwise launching fails -> unreliable."""
    if sys.platform != "win32":
        return _unreliable("probe", "not Windows")
    token = hproc = hthread = None
    try:
        import win32api
        import win32con
        import win32event
        import win32process
        import win32profile
        import win32ts

        _enable_privileges(["SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege", "SeIncreaseQuotaPrivilege"])
        token = win32ts.WTSQueryUserToken(session_id)

        startup = win32process.STARTUPINFO()
        startup.lpDesktop = "winsta0\\default"  # the user's interactive desktop
        startup.dwFlags = win32con.STARTF_USESHOWWINDOW
        startup.wShowWindow = win32con.SW_HIDE
        environment = win32profile.CreateEnvironmentBlock(token, False)
        flags = win32con.CREATE_NO_WINDOW | win32con.CREATE_UNICODE_ENVIRONMENT

        hproc, hthread, _pid, _tid = win32process.CreateProcessAsUser(
            token, None, subprocess.list2cmdline(list(command)), None, None, False, flags, environment, None, startup
        )
        if win32event.WaitForSingleObject(hproc, int(timeout_seconds * 1000)) != win32event.WAIT_OBJECT_0:
            win32process.TerminateProcess(hproc, 1)
            return _unreliable("probe", f"probe did not finish within {timeout_seconds:.0f}s")

        code = win32process.GetExitCodeProcess(hproc)
        seconds = decode_probe_exit_code(code)
        if seconds is None:
            return _unreliable("probe", f"probe exit code {code} is not an idle reading")
        return IdleReading(seconds, "probe", True)
    except Exception as exc:  # fail open
        return _unreliable("probe", f"{type(exc).__name__}: {exc}")
    finally:
        for handle in (hproc, hthread, token):
            if handle is not None:
                try:
                    handle.Close()
                except Exception:
                    pass


def measure_idle(
    session_id: Optional[int] = None,
    probe_command: Optional[Sequence[str]] = None,
    probe_timeout_seconds: float = 20.0,
) -> IdleReading:
    """
    Idle reading for `session_id` (the session of the person being reported), by the only
    method that is valid for where this process runs:

    - process in Session 0 (GPO / service / SYSTEM task): GetLastInputInfo is meaningless
      here, so run the probe inside the target session. No probe command -> unreliable.
    - process in a user session, target is that same session (or unknown):
      GetLastInputInfo directly.
    - process in a user session, target is another session: unreliable (a non-SYSTEM
      process cannot start a process in someone else's session).

    The terminal-services LastInputTime (idle_via_wts) is deliberately NOT used here: its
    accuracy for console sessions is unverified, and a wrong "very idle" answer would
    silence a present person. It is kept for --diagnose only.

    Whenever the answer can't be trusted, `reliable` is False and the caller must treat
    the person as active.
    """
    if sys.platform != "win32":
        return _unreliable("unavailable", "not Windows")

    own = current_process_session_id()
    if own is None:
        return _unreliable("unavailable", "cannot determine own session id")

    if own == 0:
        if session_id is None:
            return _unreliable("unavailable", "running in Session 0 and target session unknown")
        if not probe_command:
            return _unreliable("unavailable", "running in Session 0 and no idle probe is available")
        return idle_via_probe(session_id, probe_command, probe_timeout_seconds)

    if session_id is None or session_id == own:
        return idle_via_getlastinputinfo()
    return _unreliable("unavailable", f"target session {session_id} is not this process's session ({own})")


def get_idle_seconds(session_id: Optional[int] = None, probe_command: Optional[Sequence[str]] = None) -> float:
    """Backward-compatible helper: idle seconds, or 0.0 ("treat as active") when the
    reading is unreliable."""
    reading = measure_idle(session_id, probe_command)
    return reading.seconds if reading.reliable else 0.0
