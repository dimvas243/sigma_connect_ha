"""Recovering read-only polling service for the native TCP transport."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
import math
import logging

from .tcp_client import (
    PanelStatus,
    SigmaTcpClient,
    TcpAuthenticationError,
    TcpBusyError,
    TcpProtocolError,
    failure_detail,
)

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class PollUpdate:
    """A fresh partition sample or a loss of connection."""

    status: PanelStatus | None = None
    error: str | None = None
    retry_in: float | None = None
    elapsed_ms: float | None = None


class TcpPoller:
    """Own one client and yield fresh samples; never replay control commands.

    Single consumer only. A full successful sweep resets the backoff. An
    authentication rejection terminates the iterator and requires intervention.
    """

    def __init__(
        self,
        client: SigmaTcpClient,
        partitions: tuple[int, ...],
        interval: float = 2,
        backoff_initial: float = 5,
        backoff_max: float = 120,
        busy_min: float = 15,
        scoped_pins: bool = False,
    ):
        if (
            not partitions
            or len(set(partitions)) != len(partitions)
            or any(type(p) is not int or not 1 <= p <= 8 for p in partitions)
        ):
            raise ValueError("Invalid partition selection")
        if (
            not all(math.isfinite(v) for v in (interval, backoff_initial, backoff_max, busy_min))
            or interval < 1
            or not 0 < backoff_initial <= backoff_max
            or not 0 < busy_min <= backoff_max
        ):
            raise ValueError("Invalid polling or retry interval")
        self.client = client
        self.partitions = partitions
        self.interval = interval
        self.backoff_initial = backoff_initial
        self.backoff_max = backoff_max
        self.busy_min = busy_min
        self.scoped_pins = scoped_pins
        self._running = False

    async def updates(self, *, connected_status: PanelStatus | None = None,
                      after_sweep: Callable[[], Awaitable[bool | str]] | None = None) -> AsyncIterator[PollUpdate]:
        """Yield fresh samples immediately; close on exit or cancellation.

        An optional after_sweep hook returns True if it intentionally closed the
        connection; reconnect immediately before the next sweep.

        Consumers must close the iterator (e.g. with contextlib.aclosing).
        On loss of transport the consumer should mark all entities unavailable
        until their own fresh partition sample arrives.
        """
        if self._running:
            raise RuntimeError("Poller already running")
        self._running = True
        loop = asyncio.get_running_loop()
        delay = self.backoff_initial
        connected = connected_status is not None
        order = self.partitions
        incident_started = None
        consecutive_failures = 0
        connect_phase = "connect"
        try:
            if not self.scoped_pins and connected_status is not None and not set(self.partitions) <= set(connected_status.partitions):
                raise ValueError("Configured partition not advertised")
            while True:
                phase = connect_phase if not connected else "status"
                partition = None
                attempt_started = loop.time()
                try:
                    if not connected:
                        initial = await self.client.connect()
                        if not self.scoped_pins and not set(self.partitions) <= set(initial.partitions):
                            # Configuration error, not a transient transport fault.
                            raise ValueError("Configured partition not advertised")
                        connected = True

                    started = loop.time()
                    for partition in order:
                        request_started = loop.time()
                        phase = "status"
                        attempt_started = request_started
                        status = await self.client.status(partition)
                        yield PollUpdate(status=status, elapsed_ms=(loop.time() - request_started) * 1000)
                    if incident_started is not None:
                        _LOGGER.info(
                            "Sigma TCP recovered: failures=%d outage=%.1fs partitions=%s",
                            consecutive_failures, loop.time() - incident_started, self.partitions,
                        )
                        incident_started = None
                        consecutive_failures = 0
                    delay = self.backoff_initial
                    # With distinct PINs, start the next sweep on the session
                    # already authenticated, reducing logins to one per sweep.
                    if self.scoped_pins:
                        order = order[::-1]
                    phase = "maintenance"
                    partition = None
                    attempt_started = loop.time()
                    restart = await after_sweep() if after_sweep is not None else False
                    if restart:
                        connected = False
                        connect_phase = "reconnect_after_history" if restart == "history" else "reconnect_after_http"
                        continue
                    await asyncio.sleep(max(0, self.interval - (loop.time() - started)))
                except TcpAuthenticationError as exc:
                    _LOGGER.error(
                        "Sigma TCP authentication stopped: phase=%s partition=%s reason=%s elapsed=%.0fms; no retry",
                        phase, partition, failure_detail(exc), (loop.time() - attempt_started) * 1000,
                    )
                    await self.client.close()
                    yield PollUpdate(error="authentication")
                    raise
                except (TcpProtocolError, OSError, TimeoutError) as exc:
                    connected = False
                    await self.client.close()
                    busy = isinstance(exc, TcpBusyError)
                    wait = max(delay, self.busy_min) if busy else delay
                    if incident_started is None:
                        incident_started = loop.time()
                    consecutive_failures += 1
                    _LOGGER.warning(
                        "Sigma TCP failure: phase=%s partition=%s reason=%s elapsed=%.0fms consecutive=%d retry=%.1fs",
                        phase, partition, failure_detail(exc), (loop.time() - attempt_started) * 1000,
                        consecutive_failures, wait,
                    )
                    connect_phase = "reconnect"
                    yield PollUpdate(error="busy" if busy else "connection", retry_in=wait)
                    await asyncio.sleep(wait)
                    delay = min(self.backoff_max, wait * 2)
        finally:
            try:
                await self.client.close()
            finally:
                self._running = False
