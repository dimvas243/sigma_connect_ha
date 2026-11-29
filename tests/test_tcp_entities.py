"""Native entities retain identity and report fresh partition-specific state."""
from unittest.mock import MagicMock, AsyncMock
import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from custom_components.sigma_connect_ha.const import DOMAIN
from custom_components.sigma_connect_ha import binary_sensor, switch, sensor, alarm_control_panel


@pytest.fixture
def native_entities(mock_hass, mock_config_entry, mock_coordinator):
    c = mock_coordinator
    c.native_tcp = True
    c.partition_ids = ("1", "2")
    c.last_update_success = True
    c.client.version = "10.3"
    c.async_bypass = AsyncMock()
    c.async_control = AsyncMock()
    c.data = {
        "available": True, "zones_available": True, "status": "Disarmed",
        "battery_volt": 13.5, "ac_power": False, "zones_bypassed": True,
        "zones": [{"zone": "04", "description": "Door", "status": "Open", "bypass": True}],
        "partition_2": {
            "available": True, "zones_available": True, "status": "Triggered", "zones_bypassed": False,
            "zones": [{"zone": "04", "description": "", "status": "Closed", "bypass": False}],
        },
        "tcp_diagnostics": {"connected": True, "samples": 5, "latency_ms": 100, "failures": 0, "recoveries": 0},
    }
    mock_hass.data[DOMAIN] = {mock_config_entry.entry_id: {"coordinator": c}}
    return mock_hass, mock_config_entry, c


async def entities(module, fixture):
    hass, entry, _ = fixture
    add = MagicMock()
    await module.async_setup_entry(hass, entry, add)
    return add.call_args.args[0]


@pytest.mark.asyncio
async def test_binary_sensors(native_entities):
    _, _, c = native_entities
    first, second, connection = await entities(binary_sensor, native_entities)
    assert first.unique_id != second.unique_id
    assert first.is_on is True and second.is_on is False
    assert first.extra_state_attributes == {"zone_number": 4, "partition": 1, "bypassed": True}
    assert second.name == "Zone 04"
    assert first.device_info != second.device_info
    assert connection.device_info["sw_version"] == "10.3"
    assert connection.is_on
    assert "successful_samples" not in connection.extra_state_attributes
    before = connection.extra_state_attributes
    c.data["tcp_diagnostics"]["samples"] += 1
    assert connection.extra_state_attributes == before
    c.data["partition_2"]["zones_available"] = False
    assert not second.available and second.is_on is None
    assert second.extra_state_attributes == {}
    assert first.available
    c.data["zones"] = []
    assert not first.available and first.is_on is None
    c.data["tcp_diagnostics"].update(connected=False, error="connection", retry_in=5)
    assert connection.is_on is False
    assert connection.extra_state_attributes["retry_delay_seconds"] == 5


@pytest.mark.asyncio
async def test_bypass_switches(native_entities):
    _, _, c = native_entities
    first, second = await entities(switch, native_entities)
    assert first.unique_id != second.unique_id
    assert first.is_on is True and second.is_on is False
    assert first.available and second.available
    assert first.device_info != second.device_info
    await second.async_turn_on()
    c.async_bypass.assert_awaited_with(2, 4, True)
    await first.async_turn_off()
    c.async_bypass.assert_awaited_with(1, 4, False)
    c.data["partition_2"]["zones"] = []
    assert not second.available and second.is_on is None


@pytest.mark.asyncio
async def test_alarm_entities(native_entities):
    _, _, c = native_entities
    first, second = await entities(alarm_control_panel, native_entities)
    assert first.alarm_state == AlarmControlPanelState.DISARMED
    assert second.alarm_state == AlarmControlPanelState.TRIGGERED
    assert first.device_info != second.device_info
    await second.async_alarm_arm_away()
    c.async_control.assert_awaited_with(2, "armed_away")
    await second.async_alarm_arm_home()
    c.async_control.assert_awaited_with(2, "armed_home")
    await first.async_alarm_disarm()
    c.async_control.assert_awaited_with(1, "disarmed")


@pytest.mark.asyncio
async def test_legacy_power_and_diagnostic_sensors(native_entities):
    _, entry, c = native_entities
    all_sensors = await entities(sensor, native_entities)
    by_name = {s.name: s for s in all_sensors}
    ac = by_name["Sigma AC Power"]
    battery = by_name["Sigma Battery Voltage"]
    assert ac.available and ac.native_value is False
    assert battery.available and battery.native_value == 13.5
    assert ac.unique_id == f"{DOMAIN}_{entry.entry_id}_ac_power"
    assert ac.device_info["sw_version"] == "10.3"
    c.data["available"] = False
    assert ac.available and battery.available
    c.data["ac_power"] = None
    assert not ac.available and battery.available
    c.data["battery_volt"] = None
    assert not battery.available
    latency = by_name["TCP response latency"]
    assert latency.native_value == 100
    assert not latency.entity_registry_enabled_default
    assert not by_name["TCP last successful poll"].entity_registry_enabled_default
    assert by_name["TCP poll failures"].entity_registry_enabled_default
    assert by_name["TCP recoveries"].entity_registry_enabled_default
    assert latency.device_info["sw_version"] == "10.3"
    c.data["partition_2"]["zones_available"] = False
    zone = by_name["Sigma Partition 2 Zone 04 -  Status"]
    assert not zone.available and zone.native_value is None


@pytest.mark.asyncio
async def test_legacy_duplicates_disabled_by_default_only_in_tcp(native_entities):
    _, _, c = native_entities
    native = await entities(sensor, native_entities)
    duplicates = [s for s in native if isinstance(s, sensor.PartitionSensor)
                  and (s._requires_zones or s.name.endswith("Alarm Status"))]
    assert len(duplicates) == 6
    assert all(not s.entity_registry_enabled_default for s in duplicates)
    assert all(s.entity_registry_enabled_default for s in native
               if isinstance(s, sensor.PartitionSensor) and s not in duplicates)
    ids = {s.unique_id for s in duplicates}
    c.native_tcp = False
    legacy = await entities(sensor, native_entities)
    restored = [s for s in legacy if s.unique_id in ids]
    assert len(restored) == len(ids)
    assert all(s.entity_registry_enabled_default for s in restored)


@pytest.mark.asyncio
async def test_partition_history_sensors(native_entities):
    _, _, c = native_entities
    c.data["history"] = {
        "2_actions": {"records": [{"description": "Bypass restored", "panel_time": "2026-11-29T12:00:00"}], "has_more": True},
        "1_events": {"records": [], "has_more": False},
    }
    history = [s for s in await entities(sensor, native_entities) if isinstance(s, sensor.PartitionHistorySensor)]
    assert len(history) == 4
    assert len({s.unique_id for s in history}) == 4
    by_key = {(s.partition, s.kind): s for s in history}
    second = by_key["2", "actions"]
    assert second.available and second.native_value == "Bypass restored"
    assert second.extra_state_attributes["has_more"]
    assert by_key["1", "events"].available
    assert by_key["1", "events"].native_value is None
    assert not by_key["1", "actions"].available
