"""
Finds out which Windows account(s) are actually sitting at this machine right now.

The client normally runs as a service under LocalSystem, a different account than
whoever is logged in interactively — so simply asking "who am I" would just say
SYSTEM, which is useless for per-employee tracking. Instead we ask the Terminal
Services API (via pywin32's win32ts wrapper) which account is attached to the active
console/RDP session, which is what we actually want to attribute presence to.
"""
from __future__ import annotations

import getpass
import os

try:
    import win32ts  # part of pywin32

    HAVE_WIN32TS = True
except ImportError:
    HAVE_WIN32TS = False


def get_active_interactive_users() -> list[tuple[str, str]]:
    """
    Returns (domain, user) pairs for every session currently in the "active" state —
    someone logged on to the console or an RDP session, whether or not the screen is
    locked (a locked workstation still means the person is at the office). Empty when
    nobody is logged in (e.g. sitting at the Windows logon screen) or the query fails
    for any reason — callers should treat that as "nothing to report this tick".
    """
    if not HAVE_WIN32TS:
        # Not running on Windows / pywin32 not installed — most likely a developer
        # running this file directly for a quick manual test. Report the current
        # OS user so there's still something to see end-to-end.
        return [(os.environ.get("USERDOMAIN", ""), getpass.getuser())]

    results: list[tuple[str, str]] = []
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

        results.append((domain or "", user))

    # De-duplicate (e.g. same user attached to more than one session type).
    return sorted(set(results))
