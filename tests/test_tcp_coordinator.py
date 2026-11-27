"""Native HA adapter tests; all transport calls are simulated."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from custom_components.sigma_connect_ha import tcp_coordinator as mod
from custom_components.sigma_connect_ha.tcp_client import parse_status, TcpProtocolError, TcpAuthenticationError
from custom_components.sigma_connect_ha.tcp_poller import PollUpdate


def sample(part=1, state="00", partitions="03"):
    return parse_status([
        f"PARMASK={partitions}", f"PART=00,{state},00,00",
        "MASK=03", "ZONES=01", "BYPASS=02", f"Partition: {part}",
    ])


@pytest.fixture
def native(mock_hass, mock_config_entry, monkeypatch):
    monkeypatch.setattr("homeassistant.helpers.frame.report_usage", lambda *a, **k: None, raising=False)
    c = mod.SigmaTcpCoordinator(mock_hass, mock_config_entry)
    c.async_set_updated_data = MagicMock(side_effect=lambda data: setattr(c, "data", data))
    c.client = AsyncMock()
    c.client.version = "10.3"
    c.client.connect.return_value = sample(2)
    c.client.zone_names.return_value = {1: "Door"}
    c.client.status.side_effect = lambda p: sample(p)
    mock_hass.async_create_background_task = MagicMock(side_effect=lambda coro, name: asyncio.create_task(coro, name=name))
    return c


@pytest.mark.asyncio
async def test_start_control_history_and_stop(native):
    c = native
    await c.async_start()
    try:
        assert c.partition_ids == ("1", "2")
        assert c.data["zones"][0] == {"zone": "01", "description": "Door", "status": "Open", "bypass": False}
        assert c.data["partition_2"]["zones_bypassed"]
        assert c.data["tcp_diagnostics"]["connected"]
        c.client.set_alarm_state.return_value = sample(2, "08")
        await c.async_control(2, "armed_away")
        assert c.data["partition_2"]["status"] == "Armed"
        c.client.set_zone_bypass.return_value = sample(2)
        await c.async_bypass(2, 2, True)
        c.client.set_zone_bypass.assert_awaited_once_with(2, 2, True)
        await c.async_history(2, "actions", start=3)
        c.client.history.assert_awaited_once_with(2, "actions", start=3, day=None)
        c.client.history.side_effect = TcpProtocolError("bad")
        with pytest.raises(HomeAssistantError):
            await c.async_history(2, "events")
        c.client.set_alarm_state.side_effect = TcpProtocolError("lost")
        with pytest.raises(HomeAssistantError):
            await c.async_control(2, "disarmed")
        assert not c.data["available"]
        for call in (lambda: c.async_control(1, "disarmed"), lambda: c.async_bypass(1, 1, False), lambda: c.async_history(1, "events")):
            with pytest.raises(HomeAssistantError):
                await call()
    finally:
        await c.async_stop()
    assert c._updates is None
    assert not c.data["available"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [(TcpAuthenticationError("bad"), ConfigEntryAuthFailed), (TcpProtocolError("bad"), ConfigEntryNotReady)])
async def test_start_failure_closes_client(native, error, expected):
    native.client.connect.side_effect = error
    with pytest.raises(expected):
        await native.async_start()
    native.client.close.assert_awaited()
    assert native._stopping


@pytest.mark.asyncio
async def test_unsupported_partition_closes_client(native):
    native.client.connect.return_value = sample(1, partitions="05")
    with pytest.raises(ConfigEntryNotReady):
        await native.async_start()
    native.client.close.assert_awaited()


@pytest.mark.asyncio
async def test_power_failure_and_recovery_independent_of_tcp(native, monkeypatch):
    c = native
    await c.async_start()
    reads = iter([{"battery_volt": 13.5, "ac_power": False}, OSError("offline"), {"battery_volt": 13.8, "ac_power": True}])
    received = asyncio.Queue()
    original_publish = c._publish

    def publish():
        original_publish()
        received.put_nowait(dict(c.data))

    def read(*args):
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(mod, "read_http_power", read)
    monkeypatch.setattr(mod, "POWER_INTERVAL", 0.01)
    c._publish = publish
    c._power_task = asyncio.create_task(c._consume_power())
    try:
        first = await asyncio.wait_for(received.get(), 1)
        assert first["ac_power"] is False
        assert first["battery_volt"] == 13.5
        c._accept(sample(1))
        assert c.data["battery_volt"] == 13.5
        await received.get()  # TCP publication
        failed = await asyncio.wait_for(received.get(), 1)
        assert failed["battery_volt"] is None
        assert failed["available"] and failed["tcp_diagnostics"]["connected"]
        recovered = await asyncio.wait_for(received.get(), 1)
        assert recovered["battery_volt"] == 13.8
        assert recovered["ac_power"] is True
        assert recovered["tcp_diagnostics"]["failures"] == 0
    finally:
        await c.async_stop()
    assert c._power_task is None


@pytest.mark.asyncio
async def test_background_poll_failure_then_recovery(native):
    c = native
    await c.async_start()
    await c._updates.aclose()
    async def updates():
        yield PollUpdate(error="connection", retry_in=5)
        assert not c.data["available"]
        yield PollUpdate(status=sample(1), elapsed_ms=20)
        assert c.data["available"]
        assert not c.data["partition_2"]["available"]
        yield PollUpdate(status=sample(2), elapsed_ms=20)
    c._updates = updates()
    await c._consume()
    assert c.data["tcp_diagnostics"]["connected"]
    assert c.data["tcp_diagnostics"]["recoveries"] == 1
    await c.async_stop()


@pytest.mark.asyncio
async def test_bypass_failure_marks_unavailable(native):
    c = native
    await c.async_start()
    try:
        c.client.set_zone_bypass.side_effect = ValueError("invalid")
        with pytest.raises(HomeAssistantError):
            await c.async_bypass(2, 2, True)
        assert not c.data["partition_2"]["available"]
    finally:
        await c.async_stop()


@pytest.mark.parametrize("options,expected", [
    ({"tcp_interval": 0}, ConfigEntryNotReady),
    ({"partition_2_pin": "2222"}, ConfigEntryNotReady),
    ({"pin": "invalid"}, ConfigEntryAuthFailed),
])
def test_invalid_configuration(mock_hass, mock_config_entry, monkeypatch, options, expected):
    monkeypatch.setattr("homeassistant.helpers.frame.report_usage", lambda *a, **k: None, raising=False)
    mock_config_entry.options.update(options)
    with pytest.raises(expected):
        mod.SigmaTcpCoordinator(mock_hass, mock_config_entry)

@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_background_tasks_require_explicit_http_opt_in(native, enabled):
    c = native
    assert c.http_power_enabled is False
    c.http_power_enabled = enabled
    await c.async_start()
    scheduled = []

    def schedule(coro, name):
        scheduled.append(name)
        # Keep this test deterministic; no actual background network activity.
        coro.close()
        return asyncio.create_task(asyncio.sleep(0))

    c.hass.async_create_background_task = MagicMock(side_effect=schedule)
    try:
        c.async_begin_polling()
        c.async_begin_polling()
        assert scheduled == (["Sigma native TCP polling", "Sigma HTTP power polling"] if enabled else ["Sigma native TCP polling"])
        assert (c._power_task is not None) == enabled
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_http_power_option_precedence(native):
    c = native
    c.entry.data["tcp_http_power"] = True
    assert mod.SigmaTcpCoordinator(c.hass, c.entry).http_power_enabled is True
    c.entry.options["tcp_http_power"] = False
    assert mod.SigmaTcpCoordinator(c.hass, c.entry).http_power_enabled is False
