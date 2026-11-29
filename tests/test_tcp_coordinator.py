"""Native HA adapter tests; all transport calls are simulated."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from custom_components.sigma_connect_ha import tcp_coordinator as mod
from custom_components.sigma_connect_ha.tcp_client import parse_status, TcpProtocolError, TcpAuthenticationError, HistoryPage, HistoryRecord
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
    c.client.history.return_value = HistoryPage((), False)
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
async def test_power_failure_and_recovery_with_serialized_handoff(native, monkeypatch):
    c = native
    c.http_power_enabled = True
    wire = []
    c.client.connect.side_effect = lambda: (wire.append("connect"), sample(2))[1]
    c.client.close.side_effect = lambda: wire.append("close")
    c.client.status.side_effect = lambda p: (wire.append(f"poll{p}"), sample(p))[1]
    reads = iter([{"battery_volt": 13.5, "ac_power": False}, OSError("offline"), {"battery_volt": 13.8, "ac_power": True}])

    def read(*args):
        assert wire[-2:] == ["close", "settle"]
        assert c.data["available"] and c.data["partition_2"]["available"]
        assert c.data["tcp_diagnostics"]["connected"]
        assert c._handoff_pending == {1, 2}
        wire.append("http")
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(mod, "read_http_power", read)
    async def settle(seconds):
        assert seconds == 1.0
        assert wire[-1] in ("close", "http")
        assert c.data["available"] and c.data["partition_2"]["available"]
        assert c._action_lock.locked()
        wire.append("settle")
    monkeypatch.setattr(mod, "asyncio", MagicMock(wraps=asyncio, CancelledError=asyncio.CancelledError, sleep=settle))
    await c.async_start()
    try:
        for battery, ac in ((13.5, False), (13.5, False), (13.8, True)):
            c._next_power_at = 0
            wire.clear()
            # Resume the suspended poller: handoff then full fresh sweep.
            for p in (1, 2):
                update = await asyncio.wait_for(anext(c._updates), 1)
                assert update.status.partition == p
                c.diagnostics.success(p, update.elapsed_ms)
                c._accept(update.status)
            assert wire == ["close", "settle", "http", "settle", "connect", "poll1", "poll2"]
            assert c.data["available"]
            assert c.data["tcp_diagnostics"]["connected"]
            assert not c._handoff_pending
            assert c.data["battery_volt"] == battery
            assert c.data["ac_power"] is ac
            assert c.data["tcp_diagnostics"]["failures"] == 0
            assert c.data["tcp_diagnostics"]["recoveries"] == 0
        assert not await c._maybe_read_power()  # Not yet due.
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_power_handoff_waits_for_action_and_blocks_history(native, monkeypatch):
    c = native
    c.http_power_enabled = True
    await c.async_start()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def executor(*args):
        entered.set()
        await release.wait()
        return {"battery_volt": 13.5, "ac_power": True}

    c.hass.async_add_executor_job = executor
    monkeypatch.setattr(mod, "HTTP_SETTLE", 0.01)
    async with c._action_lock:
        handoff = asyncio.create_task(c._maybe_read_power())
        await asyncio.sleep(0)
        assert not entered.is_set()
    try:
        await asyncio.wait_for(entered.wait(), 1)
        history = asyncio.create_task(c.async_history(1, "events"))
        await asyncio.sleep(0)
        assert not history.done()
        release.set()
        assert await handoff
        with pytest.raises(HomeAssistantError):
            await history
        c.client.history.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(handoff, return_exceptions=True)
        await c.async_stop()


@pytest.mark.asyncio
async def test_cancelled_http_handoff_waits_for_executor_cleanup(native, monkeypatch):
    c = native
    c.http_power_enabled = True
    await c.async_start()
    monkeypatch.setattr(mod, "HTTP_SETTLE", 0.01)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def executor(*args):
        entered.set()
        await release.wait()
        return {"battery_volt": 13.5, "ac_power": True}

    c.hass.async_add_executor_job = executor
    task = asyncio.create_task(c._maybe_read_power())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert c.client.connect.await_count == 1
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await c.async_stop()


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
    ({"partition_2_pin": "invalid"}, ConfigEntryAuthFailed),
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
        assert scheduled == ["Sigma native TCP polling"]
        if not enabled:
            assert not await c._maybe_read_power()
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_http_power_option_precedence(native):
    c = native
    c.entry.data["tcp_http_power"] = True
    assert mod.SigmaTcpCoordinator(c.hass, c.entry).http_power_enabled is True
    c.entry.options["tcp_http_power"] = False
    assert mod.SigmaTcpCoordinator(c.hass, c.entry).http_power_enabled is False

@pytest.mark.asyncio
async def test_empty_secondary_partition_is_not_polled(native):
    c = native
    empty = parse_status([
        "PARMASK=03", "PART=00,00,00,00",
        "MASK=00", "ZONES=00", "BYPASS=00", "Partition: 2",
    ])
    c.client.status.side_effect = lambda p: empty if p == 2 else sample(1)
    await c.async_start()
    try:
        assert c.partition_ids == ("1",)
        assert c.diagnostics.partitions == (1,)
        assert c.data["tcp_diagnostics"]["connected"]
        assert "partition_2" not in c.data
        c.client.zone_names.assert_awaited_once_with(1)
        update = await asyncio.wait_for(anext(c._updates), 3)
        assert update.status.partition == 1
        assert [call.args for call in c.client.status.await_args_list] == [(2,), (1,), (1,)]
        with pytest.raises(HomeAssistantError):
            await c.async_control(2, "armed_away")
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_secondary_discovery_failure_is_not_treated_as_empty(native):
    native.client.status.side_effect = TcpProtocolError("invalid response")
    with pytest.raises(ConfigEntryNotReady):
        await native.async_start()
    native.client.close.assert_awaited()


@pytest.mark.asyncio
async def test_unnamed_closed_bypassed_secondary_zone_is_retained(native):
    c = native
    second = parse_status([
        "PARMASK=03", "PART=00,00,00,00",
        "MASK=01", "ZONES=00", "BYPASS=01", "Partition: 2",
    ])
    c.client.status.side_effect = lambda p: second if p == 2 else sample(1)
    c.client.zone_names.return_value = {}
    await c.async_start()
    try:
        assert c.partition_ids == ("1", "2")
        assert c.data["partition_2"]["zones"] == [
            {"zone": "01", "description": "", "status": "Closed", "bypass": True}
        ]
    finally:
        await c.async_stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("interval", [1.0, 2.0, 5.5])
async def test_http_settling_delay_is_independent_of_poll_interval(native, monkeypatch, interval):
    c = native
    c.poll_interval = interval
    c.http_power_enabled = True
    await c.async_start()
    c.hass.async_add_executor_job = AsyncMock(return_value={"battery_volt": 13.5, "ac_power": True})
    settle = AsyncMock()
    monkeypatch.setattr(mod, "asyncio", MagicMock(wraps=asyncio, CancelledError=asyncio.CancelledError, sleep=settle))
    try:
        assert await c._maybe_read_power()
        assert [call.args for call in settle.await_args_list] == [(1.0,), (1.0,)]
        assert c.client.connect.await_count == 1
        assert c.data["available"]
        assert c._handoff_pending == {1, 2}
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_explicit_second_pin_discovers_partition_outside_primary_mask(native):
    c = native
    c.scoped_pins = True
    c.client.connect.return_value = sample(1, partitions="01")
    c.client.status.side_effect = lambda p: sample(p, partitions="01" if p == 1 else "02")
    await c.async_start()
    try:
        assert c.partition_ids == ("1", "2")
        assert c.data["tcp_diagnostics"]["connected"]
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_hybrid_updates_panel_metadata_without_extra_reads(native, monkeypatch):
    c = native
    c.http_power_enabled = True
    await c.async_start()
    info = {"model": "AEOLUS", "sw_version": "10.3", "hw_version": "Ixion 1.3.9"}
    c.hass.async_add_executor_job = AsyncMock(return_value={
        "battery_volt": 13.5, "ac_power": True, "panel_info": info})
    monkeypatch.setattr(mod, "asyncio", MagicMock(wraps=asyncio, CancelledError=asyncio.CancelledError, sleep=AsyncMock()))
    try:
        with patch("homeassistant.helpers.device_registry.async_get") as registry:
            assert await c._maybe_read_power()
            assert c.panel_info == info
            assert registry.return_value.async_get_or_create.call_args.kwargs["model"] == "AEOLUS"
            assert "panel_info" not in c.data
            c.hass.async_add_executor_job.assert_awaited_once()
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_handoff_preserves_states_and_blocks_actions_until_complete_sweep(native, monkeypatch):
    c = native
    c.http_power_enabled = True
    await c.async_start()
    c.hass.async_add_executor_job = AsyncMock(return_value={"battery_volt": 13.5, "ac_power": True})
    monkeypatch.setattr(mod, "asyncio", MagicMock(wraps=asyncio, CancelledError=asyncio.CancelledError, sleep=AsyncMock()))
    async def blocked():
        for action in (lambda: c.async_control(1, "armed_away"),
                       lambda: c.async_bypass(2, 2, True),
                       lambda: c.async_history(1, "events")):
            with pytest.raises(HomeAssistantError, match="HTTP refresh in progress"):
                await action()
    try:
        previous = c.data["zones"]
        assert await c._maybe_read_power()
        assert c.data["zones"] == previous
        assert c.data["available"] and c.data["partition_2"]["available"]
        assert c.data["tcp_diagnostics"]["connected"]
        await blocked()
        c.diagnostics.success(1, 10)
        c._accept(sample(1))
        await blocked()
        c.diagnostics.success(2, 10)
        c._accept(sample(2))
        assert not c._handoff_pending
        c.client.set_alarm_state.return_value = sample(1)
        await c.async_control(1, "disarmed")
        c.client.set_alarm_state.assert_awaited_once()
        c.client.set_zone_bypass.assert_not_awaited()
        c.client.history.assert_not_awaited()
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_real_failure_after_handoff_marks_entities_unavailable(native, monkeypatch):
    c = native
    c.http_power_enabled = True
    await c.async_start()
    c.hass.async_add_executor_job = AsyncMock(return_value={"battery_volt": 13.5, "ac_power": True})
    monkeypatch.setattr(mod, "asyncio", MagicMock(wraps=asyncio, CancelledError=asyncio.CancelledError, sleep=AsyncMock()))
    try:
        c.client.connect.side_effect = OSError("offline")
        update = await anext(c._updates)
        assert update.error == "connection"
        c._unavailable(update.error, update.retry_in, count=True)
        assert not c.data["available"] and not c.data["partition_2"]["available"]
        assert not c.data["tcp_diagnostics"]["connected"]
        assert c.data["tcp_diagnostics"]["failures"] == 1
        assert c._handoff_pending == {1, 2}
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_power_readings_expire_independently(native):
    c = native
    await c.async_start()
    try:
        now = asyncio.get_running_loop().time()
        c._power.update(battery_volt=13.5, ac_power=False)
        c._power_at.update(battery_volt=now - mod.POWER_STALE_LIMIT - 1, ac_power=now)
        c._publish()
        assert c.data["battery_volt"] is None
        assert c.data["ac_power"] is False
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_history_refresh_is_partition_specific(native):
    c = native
    await c.async_start()
    try:
        c.client.history.side_effect = lambda p, k: HistoryPage(
            (HistoryRecord(1, "2026-11-29T12:00:00", p, 42, f"{p}-{k}"),), False)
        for _ in range(4):
            assert not await c._maybe_read_history()
        assert c.data["history"]["1_events"]["records"][0]["description"] == "1-events"
        assert c.data["history"]["2_actions"]["records"][0]["description"] == "2-actions"
        assert not await c._maybe_read_history()
        assert c.client.history.await_count == 4
    finally:
        await c.async_stop()


@pytest.mark.asyncio
async def test_history_failure_isolated_from_alarm_state(native):
    c = native
    await c.async_start()
    try:
        c.client.history.side_effect = TcpProtocolError("Invalid history framing")
        assert await c._maybe_read_history()
        assert c.data["available"] and c.data["partition_2"]["available"]
        assert c._handoff_pending == {1, 2}
        assert c._history_due[(1, "events")] > asyncio.get_running_loop().time() + 590
        assert not c.data["history"]
        with pytest.raises(HomeAssistantError):
            await c.async_control(1, "disarmed")
        c.diagnostics.success(1, 10)
        c._accept(sample(1))
        c.diagnostics.success(2, 10)
        c._accept(sample(2))
        assert not c._handoff_pending
        assert c.data["tcp_diagnostics"]["failures"] == 0
    finally:
        await c.async_stop()
