"""
Finds out which Windows account(s) are actually sitting at this machine right now.

The client may run as SYSTEM in Session 0 (service, GPO startup script, SYSTEM
scheduled task) or as a plain process inside the user's own session — in the first case
simply asking "who am I" would just say SYSTEM, which is useless for per-employee
tracking. Instead we ask the Terminal Services API (via pywin32's win32ts wrapper) which
account is attached to each active console/RDP session, which is what we actually want
to attribute presence to. The session id is returned too, so idle time can be measured
for exactly that session (see idle_detection.py).
"""
from __future__ import annotations

import getpass
import os

try:
    import win32ts  # part of pywin32

    HAVE_WIN32TS = True
except ImportError:
    HAVE_WIN32TS = False


def get_active_interactive_sessions() -> list[tuple[int | None, str, str]]:
    """
    Returns (session_id, domain, user) for every session currently in the "active" state —
    someone logged on to the console or an RDP session, whether or not the screen is
    locked (a locked workstation still means the person is at the office). Empty when
    nobody is logged in (e.g. sitting at the Windows logon screen) or the query fails
    for any reason — callers should treat that as "nothing to report this tick".
    """
    if not HAVE_WIN32TS:
        # Not running on Windows / pywin32 not installed — most likely a developer
        # running this file directly for a quick manual test. Report the current
        # OS user so there's still something to see end-to-end.
        # session_id is None: there is no real session to measure idle time for.
        return [(None, os.environ.get("USERDOMAIN", ""), getpass.getuser())]

    results: list[tuple[int | None, str, str]] = []
    try:
        sessions = win32ts.WTSEnumerateSessions(win32ts.WTS_CURRENT_SERVER_HANDLE)
    except Exception:
        return results

    for session in sessions:
        if session.get("State") != win32ts.WTSActive:
            continue

        session_id = session["SessionId"]
        try:
            user = win32ts.WTSQuerySessionInformation(
                win32ts.WTS_CURRENT_SERVER_HANDLE, session_id, win32ts.WTSUserName
            )
        except Exception:
            continue

        if not user:
            # Active session with no user attached yet (e.g. the physical console
            # sitting at the logon screen reports as a session with no user).
            continue

        try:
            domain = win32ts.WTSQuerySessionInformation(
                win32ts.WTS_CURRENT_SERVER_HANDLE, session_id, win32ts.WTSDomainName
            )
        except Exception:
            domain = ""

        results.append((session_id, domain or "", user))

    return sorted(set(results), key=lambda r: (r[0] if r[0] is not None else -1, r[1], r[2]))


def get_active_interactive_users() -> list[tuple[str, str]]:
    """(domain, user) pairs only — same as get_active_interactive_sessions() without the
    session ids, de-duplicated (the same user attached to more than one session)."""
    return sorted({(domain, user) for _sid, domain, user in get_active_interactive_sessions()})
