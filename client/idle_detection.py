"""
Idle detection for the client — lets client_agent.py skip sending a heartbeat while
the user hasn't touched the keyboard/mouse for a while, so that idle time is never
counted as office/remote presence (see README, "Простой не считается рабочим временем").

This only works correctly because client_agent.py is run as a plain, per-user process
INSIDE that user's own interactive desktop session (e.g. a Startup-folder shortcut, a
GPO logon script, or a per-user Scheduled Task set to "run only when user is logged
on") — NOT as a Windows service under LocalSystem. A Session-0 service has no real
user desktop to query: calling GetLastInputInfo() from there returns garbage/zero
rather than a meaningful idle time, because Windows attributes "last input" to
whichever desktop the CALLING thread is attached to, and a LocalSystem service isn't
attached to the user's desktop at all. Since this client runs directly in the user's
own session, GetLastInputInfo() correctly reports idle time for that session.
"""
from __future__ import annotations

import sys

_HAVE_CTYPES_WIN = False

if sys.platform == "win32":
    import ctypes

    class _LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

    _HAVE_CTYPES_WIN = True


def get_idle_seconds() -> float:
    """
    Seconds since the last keyboard/mouse input in this process's desktop session.

    Returns 0.0 ("treat as active") when not running on Windows, or if the Win32 call
    fails for any reason — fail OPEN on purpose: a transient API hiccup should never
    silently make a legitimately-present person disappear from the dashboard/report.
    """
    if not _HAVE_CTYPES_WIN:
        return 0.0

    info = _LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0

    tick_count = ctypes.windll.kernel32.GetTickCount()
    idle_ms = tick_count - info.dwTime
    if idle_ms < 0:
        # GetTickCount() is a 32-bit millisecond counter that wraps around roughly
        # every 49.7 days. The wrap only lasts for one tick's worth of a bogus
        # negative delta — treat that instant as "just active" rather than briefly
        # reporting several weeks of fake idle time.
        return 0.0
    return idle_ms / 1000.0
