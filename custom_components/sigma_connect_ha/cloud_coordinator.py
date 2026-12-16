"""Account-level push coordinator, independent of Home Assistant.

One client per account; entity adapters may subscribe to immutable snapshots
without issuing separate requests. Commands always go through CloudClient.
"""
import asyncio
from dataclasses import dataclass
import logging
from time import monotonic

from .cloud_client import CloudClient, AuthError
from .cloud_commands import Command, CommandError
from .cloud_diagnostics import DIAGNOSTIC_CODES, DiagnosticEvent
from .cloud_discovery import discover_topology
from .cloud_state import alarm_state, arming_ready

_LOGGER = logging.getLogger(__name__)


class CoordinatorError(Exception):
    """The coordinator cannot provide a synchronized cloud session."""


@dataclass(frozen=True)
class ZoneView:
    id: str
    name: str
    partition_ids: tuple[str, ...]
    is_open: bool | None
    bypassed: bool | None


@dataclass(frozen=True)
class PartitionView:
    id: str
    name: str
    alarm_state: str | None
    ready_away: bool | None
    ready_home: bool | None
    zones: tuple[ZoneView, ...]


@dataclass(frozen=True)
class DiagnosticView:
    kind: str
    event: DiagnosticEvent | None
    fresh: bool


@dataclass(frozen=True)
class PanelView:
    serial: str
    name: str
    registration: str
    available: bool
    partitions: tuple[PartitionView, ...]
    diagnostics: tuple[DiagnosticView, ...]


@dataclass(frozen=True)
class CloudView:
    connected: bool = False
    panels: tuple[PanelView, ...] = ()
    failure: str | None = None


def build_view(client, *, selected=None, active=True, failure=None, now=None,
               clock=monotonic):
    """Decode a cached snapshot without I/O or inferring unobserved values."""
    panels = client.state.snapshot()
    connected = active and client.state.connected
    result = []
    for topology in discover_topology(client.state):
        serial = topology.serial
        if selected is not None and serial not in selected:
            continue
        available = connected and client.state.available(serial, now)
        panel = panels[serial]
        parts = []
        for part in topology.partitions:
            section = panel["sections"][part.id]
            zones = []
            for zone in part.zones:
                raw = section["zones"][zone.id]
                zones.append(ZoneView(
                    zone.id, zone.name, zone.partition_ids,
                    {"1": False, "2": True}.get(str(raw.get("state"))) if available else None,
                    {"1": True, "2": False}.get(str(raw.get("bypass"))) if available else None,
                ))
            parts.append(PartitionView(
                part.id, part.name,
                alarm_state(section) if available else None,
                arming_ready(section) if available else None,
                arming_ready(section, True) if available else None,
                tuple(zones),
            ))
        # A panel-level diagnosis is only fresh after every visible partition
        # has been queried successfully within the freshness window.
        stamps = [client.history_fresh.get((serial, part.id)) for part in topology.partitions]
        current = clock()
        fresh = bool(available and stamps and all(
            t is not None and 0 <= current - t <= 2 * client.history_interval + 30
            for t in stamps))
        diagnostics = tuple(DiagnosticView(kind, client.diagnostics.get(serial, kind), fresh)
                            for kind in DIAGNOSTIC_CODES)
        result.append(PanelView(serial, topology.name, topology.registration,
                                available, tuple(parts), diagnostics))
    return CloudView(connected, tuple(result), failure)


class CloudCoordinator:
    """Own a single connection task and notify consumers only on view changes.

    Selection filters exposure and command targets; transport remains
    account-wide. Start and stop are owned by the integration lifecycle.
    """
    def __init__(self, email, password, *, selected_serials=None,
                 metadata_interval=30, history_interval=60,
                 client_factory=CloudClient, freshness_interval=5):
        if freshness_interval <= 0:
            raise ValueError("Invalid freshness interval")
        if isinstance(selected_serials, str):
            raise ValueError("Pass selected serials as a collection")
        self._selected = (None if selected_serials is None
                          else frozenset(str(s) for s in selected_serials))
        self._freshness_interval = freshness_interval
        self._listeners = set()
        self._runner = None
        self._ticker = None
        self._ready = asyncio.Event()
        self._active = False
        self._failure = None
        self.data = CloudView()
        self.client = client_factory(email, password, callback=self._on_update,
                                     metadata_interval=metadata_interval,
                                     history_interval=history_interval)

    def subscribe(self, callback):
        """Register a synchronous callback(view); return an unsubscribe function."""
        self._listeners.add(callback)
        return lambda: self._listeners.discard(callback)

    def _publish(self):
        new = build_view(self.client, selected=self._selected,
                         active=self._active, failure=self._failure)
        if new == self.data:
            return
        self.data = new
        for callback in tuple(self._listeners):
            try:
                callback(new)
            except Exception:
                # A consumer must not tear down the cloud transport.
                _LOGGER.warning("Cloud coordinator listener failed")

    def _on_update(self, client):
        if self._active and client.state.connected:
            self._ready.set()
        self._publish()

    async def _run(self):
        try:
            await self.client.run()
            self._failure = "runner_stopped"
        except asyncio.CancelledError:
            raise
        except AuthError:
            self._failure = "authentication_failed"
        except Exception:
            self._failure = "runner_failed"
        finally:
            self._active = False
            self._publish()

    async def _tick(self):
        # Local-only timer: expire stale panel/diagnostic data even when
        # a network request is slow. It never requests a panel status.
        while self._active:
            await asyncio.sleep(self._freshness_interval)
            self._publish()

    async def start(self, timeout=60):
        if self._runner is not None:
            raise CoordinatorError("Coordinator already started; stop before restarting")
        if timeout <= 0:
            raise ValueError("Invalid startup timeout")
        self._ready.clear()
        self._failure = None
        self._active = True
        self._runner = asyncio.create_task(self._run())
        waiter = asyncio.create_task(self._ready.wait())
        try:
            done, _ = await asyncio.wait({self._runner, waiter}, timeout=timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
            if self._runner in done:
                if self._failure == "authentication_failed":
                    raise AuthError("Cloud authorization rejected")
                raise CoordinatorError("Cloud runner stopped during startup")
            if waiter not in done or not self.data.connected:
                raise CoordinatorError("Cloud snapshot not synchronized")
            if self._selected is not None:
                discovered = {p.serial for p in self.data.panels if p.registration == "registered"}
                if not self._selected <= discovered:
                    raise CoordinatorError("Selected panel missing or not registered")
            self._ticker = asyncio.create_task(self._tick())
            return self.data
        except BaseException:
            await self.stop()
            raise
        finally:
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)

    async def stop(self):
        self._active = False
        self._publish()
        tasks = [task for task in (self._runner, self._ticker) if task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._runner = self._ticker = None

    async def execute(self, serial, partition, action, zone=None, timeout=30):
        command = Command(serial, partition, action, zone)
        if not self._active or not self.client.state.available(command.serial):
            raise CommandError("Cloud panel unavailable")
        if self._selected is not None and command.serial not in self._selected:
            raise CommandError("Panel is not selected")
        # No local state mutation, fallback or replay.
        return await self.client.execute(command, timeout=timeout)
