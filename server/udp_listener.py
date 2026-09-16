"""
Listens for the clients' UDP heartbeats and logs each valid one.

Intentionally a dumb, best-effort listener: UDP gives no delivery guarantees and no
session, so there is nothing to acknowledge back to the sender — and doing so would
defeat the point (see README on why plain reachability is the presence signal).
"""
from __future__ import annotations

import logging
import socket
import threading

from common.packet import try_decode
from server.db import PresenceRepository


def run_udp_listener(
    port: int,
    shared_secret: str | None,
    repository: PresenceRepository,
    stop_event: threading.Event,
    logger: logging.Logger,
) -> None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    sock.settimeout(1.0)  # so we periodically get to check stop_event

    logger.info("Listening for heartbeats on UDP port %s. Signed packets required: %s", port, bool(shared_secret))

    try:
        while not stop_event.is_set():
            try:
                data, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                if stop_event.is_set():
                    break
                logger.warning("UDP receive failed; continuing to listen.", exc_info=True)
                continue

            packet = try_decode(data, shared_secret)
            if packet is None:
                logger.debug("Dropped an unparseable or unsigned/mis-signed datagram from %s.", addr)
                continue

            repository.insert(packet.domain, packet.user, packet.host, addr[0])
            logger.debug("Heartbeat recorded: %s\\%s on %s from %s.", packet.domain, packet.user, packet.host, addr)
    finally:
        sock.close()
