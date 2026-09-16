"""
The tiny "heartbeat" payload the client fires at the server every few minutes, and the
code to turn it into UDP-sized bytes and back.

Kept deliberately small (a handful of short JSON fields) since it travels as a single
UDP datagram and should comfortably fit under the ~512-byte safe UDP payload size on
any path.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, asdict
from typing import Optional

WIRE_VERSION = 1


@dataclass
class PresencePacket:
    host: str
    user: str
    domain: str
    ts: int  # unix seconds (UTC), when the client generated the packet
    v: int = WIRE_VERSION
    sig: Optional[str] = None

    def signing_payload(self) -> bytes:
        # A stable, explicit representation (not the JSON string itself, whose key
        # order/whitespace could vary) so both sides always compute the same signature.
        return "|".join([str(self.v), str(self.ts), self.host, self.user, self.domain]).encode("utf-8")


def _sign(packet: PresencePacket, shared_secret: str) -> str:
    key = shared_secret.encode("utf-8")
    return hmac.new(key, packet.signing_payload(), hashlib.sha256).hexdigest()


def encode(packet: PresencePacket, shared_secret: Optional[str]) -> bytes:
    """Serializes a packet to UDP-ready bytes, signing it first if a secret is configured."""
    if shared_secret:
        packet.sig = _sign(packet, shared_secret)
    return json.dumps(asdict(packet), separators=(",", ":")).encode("utf-8")


def try_decode(raw: bytes, shared_secret: Optional[str]) -> Optional[PresencePacket]:
    """
    Decodes a datagram. Returns None if the JSON is malformed or missing required
    fields, or — when a shared secret is configured server-side — if the signature is
    missing or doesn't match. Callers should silently drop those rather than raising:
    a UDP listener will see plenty of unrelated noise on a busy network.
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None

    if not isinstance(data, dict):
        return None

    host = data.get("host")
    user = data.get("user")
    domain = data.get("domain")
    ts = data.get("ts")
    if not host or not user or ts is None:
        return None

    packet = PresencePacket(
        host=str(host),
        user=str(user),
        domain=str(domain or ""),
        ts=int(ts),
        v=int(data.get("v", WIRE_VERSION)),
        sig=data.get("sig"),
    )

    if not shared_secret:
        return packet

    expected = _sign(packet, shared_secret)
    if not packet.sig or not hmac.compare_digest(expected, packet.sig):
        return None

    return packet
