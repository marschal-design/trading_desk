"""Localhost WebSocket bus for inter-winglet IPC.

Address: localhost:7777 (default; configurable). Topic-based pub/sub
with JSON message envelope. Each winglet connects as a client; the bus
server acts as a broker.

For Phase 0 we ship the basic primitives + an in-process loopback
fixture suitable for tests. Production-grade resilience (replay buffer,
backpressure handling) will get hardened during Phase 2 when the
notification + crisis modules wire up.
"""

from .client import BusClient, BusNotConnected
from .message import BusMessage, MessageEnvelope
from .rpc import (
    CommandError,
    CommandResult,
    error_body,
    error_payload,
    ok_payload,
    parse_reply,
    reply_topic,
)
from .server import BusServer

__all__ = [
    "BusClient",
    "BusMessage",
    "BusNotConnected",
    "BusServer",
    "CommandError",
    "CommandResult",
    "MessageEnvelope",
    "error_body",
    "error_payload",
    "ok_payload",
    "parse_reply",
    "reply_topic",
]
