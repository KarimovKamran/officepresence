"""
OfficePresence client agent.

Every `interval_minutes`, sends one UDP heartbeat packet per interactively logged-on
Windows account towards the server. The send is fire-and-forget by design (see
README): whether the packet actually arrives depends entirely on whether this machine
is currently on a network that can reach the office server, and that reachability *is*
the "is this person in the office right now" signal the server relies on. A failed
send is therefore the normal, expected case when someone is working from home — never
treated as an error.

Can run either as a plain process inside the user's own desktop session (Startup
shortcut, logon script, per-user task) OR as SYSTEM in Session 0 (GPO startup script,
service, SYSTEM scheduled task). Idle detection picks the right Win32 method for
whichever it is — see idle_detection.py — and fails OPEN: if idle time can't be measured
reliably, heartbeats are simply sent as usual. Run `agent.exe --diagnose`
(in the same context it is deployed in, e.g. via `psexec -s`) to log what each method
reports on a given machine. Can also just be run directly (`python client_agent.py`)
for testing.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

if "--idle-probe" in sys.argv:
    # Acting as the idle probe (see idle_probe.py): no config, no logging, no sockets.
    from client.idle_probe import main as _probe_main

    sys.exit(_probe_main())

from common.packet import PresencePacket, encode  # noqa: E402
from client.idle_detection import (  # noqa: E402
    current_process_session_id,
    idle_via_getlastinputinfo,
    idle_via_wts,
    measure_idle,
)
from client.wts_sessions import get_active_interactive_sessions  # noqa: E402

if getattr(sys, "frozen", False):
    # Running as a PyInstaller-frozen exe: __file__ points into the bootloader's
    # temporary extraction folder, not where the exe (and its config.json) actually
    # live — use the exe's own location instead.
    APP_DIR = Path(sys.executable).resolve().parent
else:
    APP_DIR = Path(__file__).resolve().parent

CONFIG_PATH = APP_DIR / "config.json"

_stop_event = None  # set up in main()


def load_config() -> dict:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def setup_logging(log_file: str | None) -> logging.Logger:
    logger = logging.getLogger("officepresence.client")
    logger.setLevel(logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        try:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
        except OSError:
            pass
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for h in handlers:
        h.setFormatter(formatter)
        logger.addHandler(h)
    return logger


IDLE_HELPER_EXE = "opidle.exe"


def resolve_probe_command(config: dict) -> list[str] | None:
    """How to start the idle probe inside a user's session (only used when this process
    runs in Session 0). Order: config `idle_helper_path`; opidle.exe next
    to this exe; this exe itself with --idle-probe. None -> no probe available, idle
    detection is simply not applied (heartbeats keep flowing)."""
    explicit = config.get("idle_helper_path")
    if explicit:
        return [str(explicit)] if Path(str(explicit)).is_file() else None
    sibling = APP_DIR / IDLE_HELPER_EXE
    if sibling.is_file():
        return [str(sibling)]
    if getattr(sys, "frozen", False):
        return [sys.executable, "--idle-probe"]
    return [sys.executable, str(Path(__file__).resolve()), "--idle-probe"]


_warned_unreliable: set[str] = set()


def send_heartbeats(sock: socket.socket, config: dict, logger: logging.Logger) -> None:
    # Idle time (no keyboard/mouse input) is never counted as presence — see
    # idle_detection.py. A value of 0 (or missing) disables this check entirely,
    # matching the old always-send behavior. Skipping a user's heartbeat entirely
    # (rather than sending a special "idle" packet) is deliberate: the server already
    # knows how to treat a missing heartbeat as either a short pause (<
    # pause_threshold_minutes) or the end of a session — no server-side changes needed.
    idle_threshold_minutes = float(config.get("idle_threshold_minutes", 5) or 0)

    sessions = get_active_interactive_sessions()
    if not sessions:
        logger.debug("No interactively logged-on user detected; nothing to send this tick.")
        return

    probe_command = resolve_probe_command(config) if idle_threshold_minutes > 0 else None
    probe_timeout = float(config.get("idle_helper_timeout_seconds", 20))

    host = socket.gethostname()
    now = int(time.time())
    server_addr = (config["server_host"], int(config["server_port"]))
    shared_secret = config.get("shared_secret") or None

    for session_id, domain, user in sessions:
        # Idle is measured PER SESSION, so with several RDP users each is judged by their
        # own keyboard/mouse. An unreliable reading means "treat as active" (fail open):
        # a measuring problem must never be able to silence a present person.
        if idle_threshold_minutes > 0:
            reading = measure_idle(session_id, probe_command, probe_timeout)
            if not reading.reliable:
                key = f"{reading.method}:{reading.detail}"
                if key not in _warned_unreliable:
                    _warned_unreliable.add(key)
                    logger.warning(
                        "Idle time unavailable (%s: %s) — idle detection is NOT applied, "
                        "heartbeats are sent as usual. Run with --diagnose to investigate.",
                        reading.method, reading.detail,
                    )
            elif reading.seconds >= idle_threshold_minutes * 60:
                logger.info(
                    "Idle for %.0f min (>= %.0f min threshold, via %s) — skipping heartbeat for %s\\%s.",
                    reading.seconds / 60, idle_threshold_minutes, reading.method, domain, user,
                )
                continue

        packet = PresencePacket(host=host, user=user, domain=domain, ts=now)
        data = encode(packet, shared_secret)
        try:
            sock.sendto(data, server_addr)
            logger.debug("Heartbeat sent for %s\\%s.", domain, user)
        except OSError as ex:
            # Expected whenever this machine can't currently reach the office server
            # (off-site, VPN down, DNS unresolved, etc.) — not an error.
            logger.debug("Heartbeat for %s\\%s did not go through (likely off the office network): %s", domain, user, ex)


def diagnose(config: dict, logger: logging.Logger) -> None:
    """Logs what the idle measurement does on this machine, so a rollout problem can be
    pinned down without guessing. Run it in the context the client is deployed in
    (SYSTEM / Session 0 via `psexec -s`, or the logged-on user)."""
    own = current_process_session_id()
    probe_command = resolve_probe_command(config)
    logger.info("=== OfficePresence client --diagnose ===")
    logger.info("host=%s, process session id=%s, idle_threshold_minutes=%s",
                socket.gethostname(), own, config.get("idle_threshold_minutes", 5))
    logger.info("idle probe command: %s", probe_command)
    if own == 0:
        logger.info("Process runs in Session 0 (service/SYSTEM): idle time is measured by a probe "
                    "started inside the user's session; GetLastInputInfo here would be meaningless.")
    sessions = get_active_interactive_sessions()
    if not sessions:
        logger.info("No active interactive sessions found.")
    for session_id, domain, user in sessions:
        logger.info("Active session: id=%s user=%s\\%s", session_id, domain, user)
        chosen = measure_idle(session_id, probe_command, float(config.get("idle_helper_timeout_seconds", 20)))
        logger.info("  USED   %-18s reliable=%s idle=%.0fs  %s",
                    chosen.method, chosen.reliable, chosen.seconds, chosen.detail)
        if session_id is not None:
            wts = idle_via_wts(session_id)
            logger.info("  (info) terminal-services LastInputTime: reliable=%s idle=%.0fs  %s  [not used for decisions]",
                        wts.reliable, wts.seconds, wts.detail)
        if own not in (0, None):
            gli = idle_via_getlastinputinfo()
            logger.info("  (info) GetLastInputInfo: reliable=%s idle=%.0fs  %s", gli.reliable, gli.seconds, gli.detail)
    logger.info("Tip: run this twice a minute apart without touching the keyboard — the USED idle value "
                "must grow; then press a key — it must drop to ~0. If USED is not reliable, heartbeats "
                "are sent as usual (idle simply isn't applied).")


def main() -> None:
    global _stop_event
    import threading

    config = load_config()
    logger = setup_logging(config.get("log_file"))

    if "--diagnose" in sys.argv:
        diagnose(config, logger)
        return

    interval_seconds = max(60, int(config.get("interval_minutes", 5)) * 60)

    logger.info(
        "OfficePresence client starting. Server=%s:%s, interval=%ss, signed=%s",
        config["server_host"], config["server_port"], interval_seconds, bool(config.get("shared_secret")),
    )

    _stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s, shutting down.", signum)
        _stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _handle_signal)  # Windows Ctrl+Break

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        while not _stop_event.is_set():
            try:
                send_heartbeats(sock, config, logger)
            except Exception:
                logger.exception("Unexpected error while sending heartbeats; will retry next tick.")
            _stop_event.wait(interval_seconds)
    finally:
        sock.close()
        logger.info("OfficePresence client stopped.")


if __name__ == "__main__":
    main()
