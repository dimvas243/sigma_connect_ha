"""Offline checks for HA adapters using minimal HA doubles, not HA Core."""
import asyncio
from collections import Counter
from datetime import datetime
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch, AsyncMock
from importlib.metadata import PackageNotFoundError

package = types.ModuleType("sigma_cloud_ha_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package


def module(name, **attrs):
    result = types.ModuleType(name)
    result.__dict__.update(attrs)
    sys.modules[name] = result
    return result


# Minimal isolated host doubles: actual HA platform behavior must be
# verified separately in Home Assistant.
class Entity:
    @property
    def unique_id(self):
        return self._attr_unique_id

    async def async_added_to_hass(self):
        self.writes = 0

    def async_on_remove(self, callback):
        self.remove = callback

    def async_write_ha_state(self):
        self.writes += 1


class HomeAssistantError(Exception):
    pass


module("homeassistant")
module("homeassistant.components")
module("homeassistant.helpers")
module("homeassistant.components.alarm_control_panel",
       AlarmControlPanelEntity=type("AlarmControlPanelEntity", (Entity,), {}),
       AlarmControlPanelEntityFeature=types.SimpleNamespace(ARM_AWAY=1, ARM_HOME=2),
       AlarmControlPanelState=types.SimpleNamespace(DISARMED="disarmed", ARMED_AWAY="armed_away",
                                                   ARMED_HOME="armed_home", TRIGGERED="triggered"))
module("homeassistant.components.binary_sensor",
       BinarySensorEntity=type("BinarySensorEntity", (Entity,), {}),
       BinarySensorDeviceClass=types.SimpleNamespace(CONNECTIVITY="connectivity"))
module("homeassistant.components.sensor", SensorEntity=type("SensorEntity", (Entity,), {}))
module("homeassistant.components.switch", SwitchEntity=type("SwitchEntity", (Entity,), {}))
module("homeassistant.exceptions", HomeAssistantError=HomeAssistantError,
       ConfigEntryAuthFailed=type("ConfigEntryAuthFailed", (Exception,), {}),
       ConfigEntryNotReady=type("ConfigEntryNotReady", (Exception,), {}))
module("homeassistant.helpers.entity", Entity=Entity, EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic"))
module("homeassistant.helpers.device_registry", DeviceInfo=dict, async_get=lambda hass: hass.registry)
module("homeassistant.requirements", async_process_requirements=AsyncMock())
# Config-flow doubles only exercise routing/business logic, not HA schemas.
class Flow:
    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__()

    def async_show_menu(self, **kwargs):
        return {"type": "menu", **kwargs}

    def async_show_form(self, **kwargs):
        return {"type": "form", **kwargs}

    def async_create_entry(self, **kwargs):
        return {"type": "create_entry", **kwargs}

    def async_abort(self, **kwargs):
        return {"type": "abort", **kwargs}

    def _async_current_entries(self):
        return []

    async def async_set_unique_id(self, value):
        self.unique_id = value

    def _abort_if_unique_id_configured(self):
        pass


module("voluptuous", Schema=lambda value: value, Required=lambda key, **kw: key,
       Optional=lambda key, **kw: key, All=lambda *args: args,
       Coerce=lambda v: v, Range=lambda **kw: kw)
module("homeassistant.config_entries", ConfigFlow=Flow, OptionsFlow=Flow)
module("homeassistant.core", callback=lambda f: f)
module("homeassistant.const", CONF_HOST="host", CONF_USERNAME="username", CONF_PASSWORD="password")
module("homeassistant.helpers.config_validation", multi_select=lambda choices: choices)
module("homeassistant.helpers.selector", TextSelector=lambda config: config,
       TextSelectorConfig=lambda **kw: kw,
       TextSelectorType=types.SimpleNamespace(EMAIL="email", PASSWORD="password"))

try:
    import socketio
except ImportError:
    module("socketio")
    module("engineio", client=types.SimpleNamespace())

from sigma_cloud_ha_test.cloud_config import account_unique_id, panel_choices, validate_selection
from sigma_cloud_ha_test import cloud_dependencies as deps
from sigma_cloud_ha_test import config_flow as flow
from sigma_cloud_ha_test import cloud_config, cloud_setup
from sigma_cloud_ha_test.cloud_client import AuthError
from sigma_cloud_ha_test.cloud_discovery import discover_topology
from sigma_cloud_ha_test.cloud_state import CloudState
from sigma_cloud_ha_test.cloud_commands import CommandUncertain
from sigma_cloud_ha_test.cloud_coordinator import CloudView, PanelView, PartitionView, ZoneView, DiagnosticView
from sigma_cloud_ha_test.cloud_entities import (
    entities_for_platform, async_setup_cloud_platform, CloudAlarm, CloudBypass, CloudZone,
    CloudDiagnostic, CloudConnectivity, CloudReadiness,
)
from sigma_cloud_ha_test.cloud_diagnostics import DiagnosticEvent


def view(available=True, zone_state=False, include_extra=False, panel_name="Test"):
    p = PanelView("A", panel_name, "registered", available,
                  tuple(PartitionView(sid, "Partition", "disarmed" if available else None,
                                      True if available else None, False if available else None,
                                      (ZoneView("4", "Label", ("1", "2"),
                                                zone_state if available else None, False if available else None),)
                                      + ((ZoneView("7", "New", (sid,), False, False),) if include_extra and sid == "1" else ()))
                        for sid in ("1", "2")),
                  (DiagnosticView("mains", DiagnosticEvent(datetime(2026, 12, 15, 19, 4), frozenset({31})),
                                  available), DiagnosticView("battery_fault", None, available),
                   DiagnosticView("battery_test", None, available)))
    return CloudView(available, (p,))


class FakeCoordinator:
    def __init__(self):
        self.data = view()
        self.listeners = set()
        self.calls = []
        self.failure = None

    def subscribe(self, callback):
        self.listeners.add(callback)
        return lambda: self.listeners.discard(callback)

    def push(self, data):
        self.data = data
        for callback in tuple(self.listeners):
            callback(data)

    async def execute(self, *args):
        self.calls.append(args)
        if self.failure:
            raise self.failure


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.coordinator = FakeCoordinator()

    def entities(self, platform):
        return list(entities_for_platform(self.coordinator, self.coordinator.data, platform))

    def test_account_identity_and_selection(self):
        self.assertEqual(account_unique_id(" Test@example.com "), account_unique_id("test@example.com"))
        self.assertNotIn("test@example.com", account_unique_id("test@example.com"))
        state = CloudState()
        state.replace([{"serial_number": "A", "name": "Test", "status": 1,
                        "sections": [{"id": "1", "zones": [{"id": "4"}]}]},
                       {"serial_number": "B", "status": 2}])
        choices = panel_choices(discover_topology(state))
        self.assertEqual(set(choices), {"A"})
        self.assertEqual(validate_selection(["A"], choices), ["A"])
        self.assertEqual(panel_choices(discover_topology(state), ["A"]), {})
        for bad in ([], ["B"], ["A", "A"], "A", [None]):
            with self.assertRaises(ValueError):
                validate_selection(bad, choices)

    async def test_dependencies_refuse_downgrade(self):
        hass = types.SimpleNamespace(async_add_executor_job=AsyncMock(side_effect=lambda fn: fn()))
        with patch.object(deps, "version", return_value="5.17.0"), \
                patch.object(deps, "async_process_requirements", new_callable=AsyncMock) as install:
            with self.assertRaises(deps.CloudDependencyError):
                await deps.async_ensure_cloud_dependencies(hass)
            install.assert_not_called()

    async def test_dependencies_install_only_if_missing(self):
        hass = types.SimpleNamespace(async_add_executor_job=AsyncMock(
            side_effect=[["python-socketio==4.6.1"], []]))
        with patch.object(deps, "async_process_requirements", new_callable=AsyncMock) as install:
            await deps.async_ensure_cloud_dependencies(hass)
            install.assert_awaited_once()
            self.assertEqual(install.call_args.args[2], ["python-socketio==4.6.1"])
        hass.async_add_executor_job = AsyncMock(return_value=[])
        with patch.object(deps, "async_process_requirements", new_callable=AsyncMock) as install:
            await deps.async_ensure_cloud_dependencies(hass)
            install.assert_not_called()

    async def test_cloud_setup_and_unload(self):
        coordinator = self.coordinator
        coordinator.start = AsyncMock()
        coordinator.stop = AsyncMock()
        entry = types.SimpleNamespace(entry_id="entry",
            data={"cloud_email": "a@example.com", "password": "fake", "cloud_panels": ["A"]},
            options={}, async_on_unload=lambda callback: None,
            add_update_listener=lambda callback: lambda: None)
        registry = types.SimpleNamespace(async_get_or_create=types.SimpleNamespace())
        devices = []
        registry.async_get_or_create = lambda **kwargs: devices.append(kwargs)
        hass = types.SimpleNamespace(data={}, registry=registry, config_entries=types.SimpleNamespace(
            async_forward_entry_setups=AsyncMock(), async_unload_platforms=AsyncMock(return_value=True)))
        with patch.object(cloud_setup, "CloudCoordinator", return_value=coordinator):
            self.assertTrue(await cloud_setup.async_setup_cloud_entry(hass, entry))
        self.assertEqual(len(devices), 3)  # physical panel and its two partitions
        self.assertIn("entry", hass.data["sigma_connect_ha"])
        hass.config_entries.async_forward_entry_setups.assert_awaited_once()
        self.assertTrue(await cloud_setup.async_unload_cloud_entry(hass, entry))
        coordinator.stop.assert_awaited_once()
        self.assertNotIn("entry", hass.data["sigma_connect_ha"])

    async def test_config_flow_cloud_and_local(self):
        f = flow.SigmaAlarmConfigFlow()
        f.hass = object()
        menu = await f.async_step_user()
        self.assertEqual(menu["menu_options"], ["local", "cloud"])
        self.assertEqual((await f.async_step_local())["step_id"], "local")
        self.assertEqual((await f.async_step_cloud())["step_id"], "cloud")
        state = CloudState()
        state.replace([{"serial_number": "A", "name": "First", "status": 1,
                        "sections": [{"id": "1", "zones": [{"id": "4"}]}]}])
        with patch.object(deps, "async_ensure_cloud_dependencies", new_callable=AsyncMock), \
                patch.object(cloud_config, "async_discover_account", new_callable=AsyncMock,
                             return_value=discover_topology(state)):
            result = await f.async_step_cloud({"cloud_email": "a@example.com", "password": "fake"})
        self.assertEqual(result["step_id"], "cloud_panels")
        result = await f.async_step_cloud_panels({"cloud_panels": []})
        self.assertEqual(result["errors"]["base"], "invalid_cloud_panels")
        result = await f.async_step_cloud_panels({"cloud_panels": ["A"]})
        self.assertEqual(result["data"]["connection_mode"], "cloud")
        self.assertEqual(result["data"]["cloud_panels"], ["A"])
        self.assertNotIn("host", result["data"])
        self.assertEqual(f._cloud_credentials, {})

    async def test_config_flow_auth_failure(self):
        f = flow.SigmaAlarmConfigFlow()
        f.hass = object()
        with patch.object(deps, "async_ensure_cloud_dependencies", new_callable=AsyncMock), \
                patch.object(cloud_config, "async_discover_account", new_callable=AsyncMock,
                             side_effect=AuthError("test")):
            result = await f.async_step_cloud({"cloud_email": "a@example.com", "password": "fake"})
        self.assertEqual(result["errors"]["base"], "invalid_auth")

    async def test_config_flow_cloud_options(self):
        entry = types.SimpleNamespace(entry_id="entry", data={"connection_mode": "cloud",
                                     "cloud_email": "a@example.com", "password": "fake",
                                     "cloud_panels": ["A"]}, options={})
        options = flow.CloudOptionsFlowHandler(entry)
        options.hass = types.SimpleNamespace(config_entries=types.SimpleNamespace(
            async_entries=lambda domain: [entry]))
        state = CloudState()
        state.replace([{"serial_number": "A", "status": 1,
                        "sections": [{"id": "1", "zones": [{"id": "4"}]}]}])
        with patch.object(deps, "async_ensure_cloud_dependencies", new_callable=AsyncMock), \
                patch.object(cloud_config, "async_discover_account", new_callable=AsyncMock,
                             return_value=discover_topology(state)):
            form = await options.async_step_init()
            self.assertEqual(form["step_id"], "cloud_options")
            result = await options.async_step_cloud_options({"cloud_panels": ["A"]})
        self.assertEqual(result["data"], {"cloud_panels": ["A"]})

    def test_entity_counts_and_unique_ids(self):
        combined = []
        for platform, expected in (("alarm_control_panel", 2), ("binary_sensor", 7),
                                   ("switch", 2), ("sensor", 3)):
            entries = self.entities(platform)
            self.assertEqual(len(entries), expected)
            combined.extend(entries)
        self.assertEqual(len({e.unique_id for e in combined}), len(combined))
        before = {e.unique_id for e in self.entities("binary_sensor")}
        self.coordinator.push(view(panel_name="Renamed"))
        self.assertEqual(before, {e.unique_id for e in self.entities("binary_sensor")})

    async def test_push_and_unsubscribe(self):
        zone = next(e for e in self.entities("binary_sensor") if isinstance(e, CloudZone))
        await zone.async_added_to_hass()
        self.assertFalse(zone.is_on)
        self.coordinator.push(view(zone_state=True))
        self.assertTrue(zone.is_on)
        self.assertEqual(zone.writes, 1)
        self.coordinator.push(view(zone_state=True))
        self.assertEqual(zone.writes, 1)
        zone.remove()
        self.coordinator.push(view())
        self.assertEqual(zone.writes, 1)

    async def test_command_delegation_and_uncertainty(self):
        alarm = self.entities("alarm_control_panel")[0]
        switch = self.entities("switch")[1]
        await alarm.async_alarm_arm_away()
        await alarm.async_alarm_disarm()
        await switch.async_turn_on()
        await switch.async_turn_off()
        self.assertEqual(self.coordinator.calls, [
            ("A", "1", "arm_away", None), ("A", "1", "disarm", None),
            ("A", "2", "bypass", "4"), ("A", "2", "restore", "4")])
        self.assertEqual(alarm.alarm_state, "disarmed")
        self.coordinator.failure = CommandUncertain("uncertain")
        with self.assertRaises(HomeAssistantError):
            await alarm.async_alarm_arm_home()
        self.assertEqual(len(self.coordinator.calls), 5)

    def test_availability_and_diagnostics(self):
        zone = next(e for e in self.entities("binary_sensor") if isinstance(e, CloudZone))
        connection = next(e for e in self.entities("binary_sensor") if isinstance(e, CloudConnectivity))
        mains, battery, _ = self.entities("sensor")
        self.assertEqual(mains.native_value, "failed")
        self.assertIsNone(battery.native_value)
        self.assertTrue(battery.available)  # fresh history, no known event
        self.coordinator.push(view(available=False))
        self.assertFalse(zone.available)
        self.assertIsNone(zone.is_on)
        self.assertTrue(connection.available)
        self.assertFalse(connection.is_on)
        self.assertFalse(mains.available)

    async def test_new_zone_created_once(self):
        added = []
        unload = []
        entry = types.SimpleNamespace(async_on_unload=unload.append)
        await async_setup_cloud_platform(entry, self.coordinator, added.extend, "switch")
        self.assertEqual(len(added), 2)
        self.coordinator.push(view(include_extra=True))
        self.coordinator.push(view(include_extra=True))
        self.assertEqual(len(added), 3)
        unload[0]()
        self.assertEqual(len(self.coordinator.listeners), 0)


if __name__ == "__main__":
    unittest.main()
