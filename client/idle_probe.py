"""
The idle probe: a tiny, dependency-free program that the SYSTEM agent starts INSIDE the
logged-on user's session (see idle_detection.idle_via_probe) to find out how long that
user has been idle.

It asks Windows for the last keyboard/mouse input of the session it runs in
(GetLastInputInfo) and reports the answer as its EXIT CODE — see
idle_detection.encode_probe_exit_code. There is deliberately no console output, file or
pipe: it works from a --noconsole exe, needs no permissions on any folder, and cannot
leave anything behind. It runs for a few milliseconds, then exits.

Built as its own small exe (opidle.exe) by deploy/build-client.ps1; the
main agent exe can also act as the probe via `agent.exe --idle-probe` if
the small exe is not deployed next to it.
"""
from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):  # run as a script / frozen entry point
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from client.idle_detection import (  # noqa: E402
    IdleReading,
    encode_probe_exit_code,
    idle_via_getlastinputinfo,
)


def main() -> int:
    try:
        return encode_probe_exit_code(idle_via_getlastinputinfo())
    except Exception:
        return encode_probe_exit_code(IdleReading(0.0, "getlastinputinfo", False, "probe crashed"))


if __name__ == "__main__":
    sys.exit(main())
