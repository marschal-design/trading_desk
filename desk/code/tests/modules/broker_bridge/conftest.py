"""Shared test helpers for broker_bridge tests."""

from __future__ import annotations

from bus.message import MessageEnvelope


def collector(sink: list[MessageEnvelope]):  # noqa: ANN201
    """Return an ASYNC bus handler that appends envelopes to `sink`.

    BusClient.subscribe awaits its handler, so a plain sync lambda logs a
    'NoneType can't be used in await' warning (and races). Use this instead.
    """

    async def _handler(env: MessageEnvelope) -> None:
        sink.append(env)

    return _handler
