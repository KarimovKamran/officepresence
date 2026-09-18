"""
OfficePresence heartbeat listener service.

Just the UDP listener now — the weekly-report/SMB scheduler from earlier versions is
gone; reports are generated on demand instead, from the web dashboard (server/webapp.py)
or the CLI (server/report_cli.py). This process only needs to run continuously so it
never misses a heartbeat.

Meant to be run under systemd (see deploy/centos/officepresence-listener.service) so it
starts at boot and restarts if it ever dies. Can also just be run directly
(`python -m server.listener_service`) for testing; Ctrl+C stops it cleanly.
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from server.db import PresenceRepository  # noqa: E402
from server.settings import DEFAULT_CONFIG_PATH, load_settings  # noqa: E402
from server.udp_listener import run_udp_listener  # noqa: E402


def setup_logging(log_file: str | None) -> logging.Logger:
    logger = logging.getLogger("officepresence.listener")
    logger.setLevel(logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
        except OSError:
            pass
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for h in handlers:
        h.setFormatter(formatter)
        logger.addHandler(h)
    return logger


def main() -> None:
    parser = argparse.ArgumentParser(description="OfficePresence heartbeat listener")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    args = parser.parse_args()

    settings = load_settings(args.config)
    logger = setup_logging(settings.log_file)
    repository = PresenceRepository(
        settings.database_path, office_groups=settings.office_groups, default_timezone=settings.timezone
    )

    stop_event = threading.Event()

    def _handle_signal(signum, _frame):
        logger.info("Received signal %s, shutting down.", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    logger.info("OfficePresence listener starting.")
    try:
        run_udp_listener(settings.udp_port, settings.shared_secret, repository, stop_event, logger)
    finally:
        logger.info("OfficePresence listener stopped.")


if __name__ == "__main__":
    main()
