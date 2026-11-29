"""Home Assistant adapter for the opt-in native TCP transport."""
from __future__ import annotations

import asyncio
from contextlib import aclosing
from dataclasses import asdict
import logging

from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import DOMAIN, CONF_PIN, CONF_PARTITION_2_PIN
from .coordinator import sanitize_host
from .tcp_client import SigmaTcpClient, TcpAuthenticationError, TcpProtocolError, failure_detail
from .tcp_poller import TcpPoller
from .tcp_settings import polling_interval, entry_option
from .tcp_diagnostics import TcpDiagnostics
from .http_power import POWER_INTERVAL, POWER_STALE_LIMIT, HTTP_SETTLE, PowerReadError, read_http_power

_LOGGER = logging.getLogger(__name__)
HISTORY_INTERVAL = 60
HISTORY_RETRY = 600
STATE_LABELS = {
    "disarmed": "Disarmed", "armed_away": "Armed",
    "armed_home": "Armed Perimeter", "triggered": "Triggered",
}


def adapt_status(status, names):
    """Keep the HTTP entity data contract; never fabricate power readings."""
    return {
        "status": STATE_LABELS[status.partition_states[status.partition]],
        "zones_bypassed": any(z.bypassed for z in status.zones),
        "battery_volt": None,
        "ac_power": None,
        "available": True,
        "zones_available": True,
        "zones": [
            {"zone": f"{z.number:02d}", "description": names.get(z.number, ""),
             "status": "Open" if z.is_open else "Closed", "bypass": z.bypassed}
            for z in status.zones
        ],
    }


class SigmaTcpCoordinator(DataUpdateCoordinator):
    """Push each successful native sample into existing HA entity shapes."""

    native_tcp = True

    def __init__(self, hass, entry):
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=None)
        self.entry = entry
        try:
            self.poll_interval = polling_interval(entry)
        except ValueError as exc:
            raise ConfigEntryNotReady("Invalid native TCP polling interval") from exc
        pin = (entry.options.get(CONF_PIN) or entry.data.get(CONF_PIN)
               or entry.data.get(CONF_PASSWORD, "")).strip()
        second = entry.options.get(CONF_PARTITION_2_PIN, entry.data.get(CONF_PARTITION_2_PIN, "")).strip()
        self.scoped_pins = bool(second and second != pin)
        self.pin = pin
        try:
            self.client = SigmaTcpClient(sanitize_host(entry.data[CONF_HOST]), pin, second_pin=second)
        except ValueError as exc:
            raise ConfigEntryAuthFailed("Native TCP requires a numeric keypad PIN") from exc
        self.panel_info = {}
        self.diagnostics = TcpDiagnostics()
        self.partition_ids = ()
        self._names = {}
        self._parts = {}
        self._task = None
        self._next_power_at = 0.0
        self.http_power_enabled = entry_option(entry, "tcp_http_power", False) is True
        self._power = {"battery_volt": None, "ac_power": None}
        self._power_failed = False
        self._power_at = {}
        self._updates = None
        self._stopping = False
        self._action_lock = asyncio.Lock()
        # A planned handoff retains published values, not permission to send commands.
        self._handoff_pending = set()
        self._history = {}
        self._history_due = {}

    async def async_start(self):
        """Discover names and take a complete first snapshot before entity setup."""
        phase = "connect"
        partition = None
        try:
            initial = await self.client.connect()
            if initial.partitions not in ((1,), (1, 2)):
                raise ConfigEntryNotReady("Native TCP currently supports partitions 1 and 2")
            # PARMASK can advertise an unused secondary partition. Only a
            # successful status response with an empty configured MASK proves
            # it is empty; unnamed, closed or bypassed zones still count.
            partitions = (1, 2) if self.scoped_pins else initial.partitions
            if 2 in partitions:
                phase, partition = "discover", 2
                secondary = await self.client.status(2)
                if secondary.partition != 2:
                    raise TcpProtocolError("Panel returned wrong partition")
                if not secondary.zones:
                    partitions = (1,)
            self.partition_ids = tuple(str(p) for p in partitions)
            self.diagnostics.partitions = partitions
            for p in partitions:
                phase, partition = "zone_names", p
                self._names[p] = await self.client.zone_names(p)
            self._updates = TcpPoller(
                self.client, partitions, interval=self.poll_interval, scoped_pins=self.scoped_pins
            ).updates(connected_status=initial, after_sweep=self._after_sweep)
            for p in partitions:
                phase, partition = "initial_poll", p
                update = await anext(self._updates)
                if update.error == "authentication":
                    raise ConfigEntryAuthFailed("Alarm rejected authentication")
                if update.status is None or update.status.partition != p:
                    raise ConfigEntryNotReady("Native TCP initial poll failed")
                self.diagnostics.success(p, update.elapsed_ms)
                self._parts[p] = adapt_status(update.status, self._names[p])
            self._publish()
        except TcpAuthenticationError as exc:
            _LOGGER.error("Sigma TCP setup failed: phase=%s partition=%s reason=%s; authentication stopped", phase, partition, failure_detail(exc))
            await self.async_stop()
            raise ConfigEntryAuthFailed("Alarm rejected authentication") from exc
        except (TcpProtocolError, OSError, TimeoutError, ValueError) as exc:
            _LOGGER.warning("Sigma TCP setup failed: phase=%s partition=%s reason=%s", phase, partition, failure_detail(exc))
            await self.async_stop()
            raise ConfigEntryNotReady("Native TCP setup failed") from exc
        except BaseException:
            await self.async_stop()
            raise

    def async_begin_polling(self):
        if not self._stopping and self._task is None:
            self._task = self.hass.async_create_background_task(
                self._consume(), "Sigma native TCP polling"
            )

    async def _after_sweep(self):
        # Prefer the scheduled power read; at most one history page per sweep.
        if await self._maybe_read_power():
            return "http"
        return "history" if await self._maybe_read_history() else False

    async def _maybe_read_history(self):
        loop = asyncio.get_running_loop()
        if self._stopping or self._handoff_pending or not self.diagnostics.connected:
            return False
        async with self._action_lock:
            if self._stopping or self._handoff_pending or not self.diagnostics.connected:
                return False
            now = loop.time()
            keys = [(p, kind) for p in self.diagnostics.partitions for kind in ("events", "actions")]
            if not keys:
                return False
            key = min(keys, key=lambda k: self._history_due.get(k, 0))
            if self._history_due.get(key, 0) > now:
                return False
            partition, kind = key
            try:
                page = await self.client.history(partition, kind)
                records = [asdict(record) for record in page.records]
            except TcpAuthenticationError:
                raise
            except (TcpProtocolError, OSError, TimeoutError) as exc:
                self._history_due[key] = loop.time() + HISTORY_RETRY
                _LOGGER.warning("Sigma TCP history refresh failed: partition=%s kind=%s reason=%s retry=%ss",
                                partition, kind, failure_detail(exc), HISTORY_RETRY)
                # The client discards failed sockets. Gate commands until the
                # next fresh sweep, but do not hide valid cached alarm states.
                self._handoff_pending = set(self.diagnostics.partitions)
                await self.client.close()
                return True
            self._history_due[key] = loop.time() + HISTORY_INTERVAL
            self._history[key] = {"records": records, "has_more": page.has_more}
            self._publish()
            return False

    async def _maybe_read_power(self):
        """Release TCP before a web read; the poller reconnects after HTTP cleanup."""
        loop = asyncio.get_running_loop()
        if (self._stopping or not self.http_power_enabled
                or self._handoff_pending or loop.time() < self._next_power_at or not self.diagnostics.connected):
            return False
        async with self._action_lock:
            if self._stopping or self._handoff_pending or not self.diagnostics.connected:
                return False
            # Preserve the last complete snapshot during a deliberate pause.
            # Block all panel actions until every partition has a fresh TCP sample.
            self._handoff_pending = set(self.diagnostics.partitions)
            await self.client.close()
            await asyncio.sleep(HTTP_SETTLE)
            if self._stopping:
                raise asyncio.CancelledError
            started = loop.time()
            try:
                future = asyncio.ensure_future(self.hass.async_add_executor_job(
                    read_http_power, f"http://{sanitize_host(self.entry.data[CONF_HOST])}:5053",
                    self.entry.data[CONF_USERNAME], self.entry.data[CONF_PASSWORD], self.pin,
                ))
                try:
                    readings = await asyncio.shield(future)
                except asyncio.CancelledError:
                    # The executor must finish logout before any reconnect or unload.
                    await asyncio.gather(future, return_exceptions=True)
                    raise
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                readings = {"battery_volt": None, "ac_power": None}
                _LOGGER.warning(
                    "Sigma HTTP power read failed: reason=%s elapsed=%.0fms retry=%ss; reconnecting TCP",
                    str(exc) if isinstance(exc, PowerReadError) else failure_detail(exc),
                    (loop.time() - started) * 1000, POWER_INTERVAL,
                )
                self._power_failed = True
            else:
                if self._power_failed:
                    _LOGGER.info("Sigma HTTP power readings restored")
                self._power_failed = False
            finally:
                self._next_power_at = loop.time() + POWER_INTERVAL
            if not self._stopping:
                now = loop.time()
                for key in self._power:
                    if readings.get(key) is not None:
                        self._power[key] = readings[key]
                        self._power_at[key] = now
                    elif now - self._power_at.get(key, float("-inf")) >= POWER_STALE_LIMIT:
                        self._power[key] = None
                info = readings.get("panel_info")
                if isinstance(info, dict) and info != self.panel_info:
                    from homeassistant.helpers import device_registry as dr
                    from .tcp_entity import panel_device_info
                    self.panel_info = info
                    dr.async_get(self.hass).async_get_or_create(
                        config_entry_id=self.entry.entry_id,
                        **panel_device_info(self, self.entry),
                    )
                self._publish()
            # Give IXION time to release its web session before TCP reconnect.
            # Keep the action lock held; retained states are not fresh readings.
            if not self._stopping:
                await asyncio.sleep(HTTP_SETTLE)
            if self._stopping:
                raise asyncio.CancelledError
            return True

    def _publish(self):
        now = asyncio.get_running_loop().time()
        for key in self._power:
            if self._power[key] is not None and now - self._power_at.get(key, float("-inf")) >= POWER_STALE_LIMIT:
                self._power[key] = None
        data = dict(self._parts.get(1, {}))
        if 2 in self._parts:
            data["partition_2"] = dict(self._parts[2])
        data.update(self._power)
        data["tcp_diagnostics"] = self.diagnostics.snapshot()
        data["history"] = {f"{p}_{kind}": value for (p, kind), value in self._history.items()}
        self.async_set_updated_data(data)

    def _unavailable(self, error="control", retry_in=None, *, count=False):
        self.diagnostics.failure(error, retry_in, count=count)
        if self._handoff_pending:
            self._handoff_pending = set(self.diagnostics.partitions)
        self._parts = {
            p: {**data, "available": False, "zones_available": False}
            for p, data in self._parts.items()
        }
        self._publish()

    def _accept(self, status):
        previous = self._parts.get(status.partition, {}).get("status")
        self._parts[status.partition] = adapt_status(status, self._names[status.partition])
        if previous is not None and previous != self._parts[status.partition]["status"]:
            for kind in ("events", "actions"):
                self._history_due[(status.partition, kind)] = 0
        self._handoff_pending.discard(status.partition)
        # Shared zones have global bypass state but other samples may be stale.
        # Refresh other partitions through the next regular poll, not assumptions.
        self._publish()

    async def _consume(self):
        try:
            async with aclosing(self._updates) as updates:
                async for update in updates:
                    if update.status is None:
                        self._unavailable(update.error, update.retry_in, count=True)
                    else:
                        self.diagnostics.success(update.status.partition, update.elapsed_ms)
                        self._accept(update.status)
        except TcpAuthenticationError:
            self._unavailable("authentication")
            _LOGGER.error("Native TCP authentication rejected; correct the PIN in options and reload")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._unavailable("poller_stopped")
            _LOGGER.error("Native TCP polling stopped: reason=%s", failure_detail(exc))

    async def async_control(self, partition, state):
        async with self._action_lock:
            if self._handoff_pending:
                raise HomeAssistantError("Sigma HTTP refresh in progress or history reconnect; wait for fresh TCP readings")
            if self._stopping or not self._parts.get(partition, {}).get("available"):
                raise HomeAssistantError("Sigma partition unavailable")
            try:
                result = await self.client.set_alarm_state(partition, state)
            except (TcpProtocolError, OSError, TimeoutError) as exc:
                _LOGGER.warning("Sigma TCP alarm command failed: partition=%s reason=%s", partition, failure_detail(exc))
                self._unavailable()
                raise HomeAssistantError("Sigma command not verified; inspect panel state") from exc
            except asyncio.CancelledError:
                self._unavailable()
                raise
            self._accept(result)
            self._history_due[(partition, "actions")] = 0

    async def async_bypass(self, partition, zone, bypassed):
        async with self._action_lock:
            if self._handoff_pending:
                raise HomeAssistantError("Sigma HTTP refresh in progress; wait for fresh TCP readings")
            if self._stopping or not self._parts.get(partition, {}).get("available"):
                raise HomeAssistantError("Sigma partition unavailable")
            try:
                result = await self.client.set_zone_bypass(partition, zone, bypassed)
            except (TcpProtocolError, OSError, TimeoutError, ValueError) as exc:
                _LOGGER.warning("Sigma TCP bypass command failed: partition=%s zone=%s reason=%s", partition, zone, failure_detail(exc))
                self._unavailable()
                raise HomeAssistantError("Sigma bypass not verified; inspect panel state") from exc
            except asyncio.CancelledError:
                self._unavailable()
                raise
            self._accept(result)
            self._history_due[(partition, "actions")] = 0

    async def async_history(self, partition, kind, *, start=1, day=None):
        """Return one history page without updating entities or recording history."""
        async with self._action_lock:
            if self._handoff_pending:
                raise HomeAssistantError("Sigma HTTP refresh in progress; wait for fresh TCP readings")
            if self._stopping or not self._parts.get(partition, {}).get("available"):
                raise HomeAssistantError("Sigma partition unavailable")
            try:
                return await self.client.history(partition, kind, start=start, day=day)
            except (TcpProtocolError, OSError, TimeoutError, ValueError) as exc:
                _LOGGER.warning("Sigma TCP history failed: partition=%s reason=%s", partition, failure_detail(exc))
                raise HomeAssistantError("Sigma history request failed") from exc

    async def async_stop(self):
        """Reject new actions and let an in-flight control finish before closing."""
        self._stopping = True
        self._power = {"battery_volt": None, "ac_power": None}
        async with self._action_lock:
            if self._task is not None:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
                self._task = None
            if self._updates is not None:
                await self._updates.aclose()
                self._updates = None
            await self.client.close()
            self._unavailable("stopped")
