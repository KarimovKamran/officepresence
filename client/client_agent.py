"""
OfficePresence client agent.

Every `interval_minutes`, sends one UDP heartbeat packet per interactively logged-on
Windows account towards the server. The send is fire-and-forget by design (see
README): whether the packet actually arrives depends entirely on whether this machine
is currently on a network that can reach the office server, and that reachability *is*
the "is this person in the office right now" signal the server relies on. A failed
send is therefore the normal, expected case when someone is working from home — never
treated as an error.

Runs as a plain (non-service) process inside the interactively logged-on user's own
desktop session — e.g. a Startup-folder shortcut, a GPO logon script, or a per-user
Scheduled Task set to "run only when the user is logged on" (NOT "run whether user is
logged on or not", which would run it as a service-like LocalSystem/hidden session
instead). This matters beyond just deployment convenience: idle_detection.py's
GetLastInputInfo() call only reports meaningful idle time when called from inside the
user's own desktop session — from a Session-0 service it would return garbage/zero, so
idle time would never be detected. Can also just be run directly
(`python client_agent.py`) for testing.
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

from common.packet import PresencePacket, encode  # noqa: E402
from client.idle_detection import get_idle_seconds  # noqa: E402
from client.wts_sessions import get_active_interactive_users  # noqa: E402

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


def send_heartbeats(sock: socket.socket, config: dict, logger: logging.Logger) -> None:
    # Idle time (no keyboard/mouse input) is never counted as presence — see
    # idle_detection.py. A value of 0 (or missing) disables this check entirely,
    # matching the old always-send behavior. Skipping the tick entirely (rather than
    # sending a special "idle" packet) is deliberate: the server already knows how to
    # treat a missing heartbeat as either a short pause (< pause_threshold_minutes) or
    # the end of a session — no server-side changes were needed to support this.
    idle_threshold_minutes = float(config.get("idle_threshold_minutes", 5) or 0)
    if idle_threshold_minutes > 0:
        idle_seconds = get_idle_seconds()
        if idle_seconds >= idle_threshold_minutes * 60:
            logger.debug(
                "Idle for %.0f min (>= %.0f min threshold) — skipping heartbeat this tick.",
                idle_seconds / 60, idle_threshold_minutes,
            )
            return

    users = get_active_interactive_users()
    if not users:
        logger.debug("No interactively logged-on user detected; nothing to send this tick.")
        return

    host = socket.gethostname()
    now = int(time.time())
    server_addr = (config["server_host"], int(config["server_port"]))
    shared_secret = config.get("shared_secret") or None

    for domain, user in users:
        packet = PresencePacket(host=host, user=user, domain=domain, ts=now)
        data = encode(packet, shared_secret)
        try:
            sock.sendto(data, server_addr)
            logger.debug("Heartbeat sent for %s\\%s.", domain, user)
        except OSError as ex:
            # Expected whenever this machine can't currently reach the office server
            # (off-site, VPN down, DNS unresolved, etc.) — not an error.
            logger.debug("Heartbeat for %s\\%s did not go through (likely off the office network): %s", domain, user, ex)


def main() -> None:
    global _stop_event
    import threading

    config = load_config()
    logger = setup_logging(config.get("log_file"))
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
