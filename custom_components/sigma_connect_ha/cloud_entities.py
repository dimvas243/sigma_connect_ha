"""Push-backed entities for cloud-only entries; no local-client assumptions."""
import hashlib
import json

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity, AlarmControlPanelEntityFeature, AlarmControlPanelState,
)
from homeassistant.components.binary_sensor import BinarySensorEntity, BinarySensorDeviceClass
from homeassistant.components.sensor import SensorEntity
from homeassistant.components.switch import SwitchEntity
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import Entity, EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .cloud_commands import CommandError, CommandUncertain


def identity(*parts):
    # Stable across renames, unambiguous and avoids disclosing serials in IDs.
    encoded = json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode()
    return "cloud:" + hashlib.sha256(encoded).hexdigest()


def panel_device(serial, name):
    return DeviceInfo(identifiers={(DOMAIN, identity(serial))},
                      manufacturer="Sigma Security", name=name)


def partition_device(serial, partition, name):
    return DeviceInfo(identifiers={(DOMAIN, identity(serial, partition))},
                      manufacturer="Sigma Security", name=name,
                      via_device=(DOMAIN, identity(serial)))


class CloudEntity(Entity):
    _attr_should_poll = False
    _attr_has_entity_name = True

    def __init__(self, coordinator, panel, part=None, zone=None, kind=""):
        self.coordinator = coordinator
        self.serial = panel.serial
        self.partition = part.id if part else None
        self.zone = zone.id if zone else None
        self._attr_unique_id = identity(self.serial, self.partition, self.zone, kind)
        self._attr_device_info = (partition_device(panel.serial, part.id, part.name)
                                  if part else panel_device(panel.serial, panel.name))

    @property
    def _panel(self):
        return next((p for p in self.coordinator.data.panels if p.serial == self.serial), None)

    @property
    def _part(self):
        p = self._panel
        return next((s for s in p.partitions if s.id == self.partition), None) if p else None

    @property
    def _zone(self):
        p = self._part
        return next((z for z in p.zones if z.id == self.zone), None) if p else None

    @property
    def available(self):
        panel = self._panel
        return bool(panel and panel.available
                    and (self.partition is None or self._part is not None)
                    and (self.zone is None or self._zone is not None))

    def _signature(self):
        return self.available, self._zone if self.zone else self._part if self.partition else self._panel

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        previous = self._signature()

        def changed(_):
            nonlocal previous
            current = self._signature()
            if current != previous:
                previous = current
                self.async_write_ha_state()

        self.async_on_remove(self.coordinator.subscribe(changed))

    async def _execute(self, action):
        try:
            await self.coordinator.execute(self.serial, self.partition, action, self.zone)
        except CommandUncertain as exc:
            raise HomeAssistantError("Sigma Cloud command outcome uncertain; verify in the official app before retrying") from exc
        except CommandError as exc:
            raise HomeAssistantError(str(exc)) from exc


class CloudAlarm(CloudEntity, AlarmControlPanelEntity):
    _attr_name = None
    _attr_supported_features = (AlarmControlPanelEntityFeature.ARM_AWAY
                                | AlarmControlPanelEntityFeature.ARM_HOME)
    _attr_code_format = None
    _attr_code_arm_required = False

    def __init__(self, coordinator, panel, part):
        super().__init__(coordinator, panel, part, kind="alarm")

    @property
    def alarm_state(self):
        part = self._part
        return {"disarmed": AlarmControlPanelState.DISARMED,
                "armed_away": AlarmControlPanelState.ARMED_AWAY,
                "armed_home": AlarmControlPanelState.ARMED_HOME,
                "triggered": AlarmControlPanelState.TRIGGERED}.get(part.alarm_state) if part else None

    def _signature(self):
        return self.available, self.alarm_state

    async def async_alarm_arm_away(self, code=None):
        await self._execute("arm_away")

    async def async_alarm_arm_home(self, code=None):
        await self._execute("arm_home")

    async def async_alarm_disarm(self, code=None):
        await self._execute("disarm")


class CloudZone(CloudEntity, BinarySensorEntity):
    # The cloud snapshot does not identify sensor types (door, PIR, siren).
    # Leave device class generic rather than misclassifying them as openings.
    def __init__(self, coordinator, panel, part, zone):
        super().__init__(coordinator, panel, part, zone, kind="zone")
        self._attr_name = f"Zone {zone.id} - {zone.name}"

    @property
    def is_on(self):
        z = self._zone
        return z.is_open if z else None

    @property
    def extra_state_attributes(self):
        z = self._zone
        return {"zone_number": self.zone, "partition": self.partition,
                "bypassed": z.bypassed if z else None,
                "shared_partitions": list(z.partition_ids) if z else []}


class CloudBypass(CloudEntity, SwitchEntity):
    def __init__(self, coordinator, panel, part, zone):
        super().__init__(coordinator, panel, part, zone, kind="bypass")
        self._attr_name = f"Zone {zone.id} - {zone.name} bypass"

    @property
    def is_on(self):
        z = self._zone
        return z.bypassed if z else None

    def _signature(self):
        return self.available, self.is_on

    async def async_turn_on(self, **kwargs):
        await self._execute("bypass")

    async def async_turn_off(self, **kwargs):
        await self._execute("restore")


class CloudConnectivity(CloudEntity, BinarySensorEntity):
    _attr_name = "Cloud connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, panel):
        super().__init__(coordinator, panel, kind="connectivity")

    @property
    def available(self):
        return True

    @property
    def is_on(self):
        panel = self._panel
        return bool(panel and panel.available)

    def _signature(self):
        return self.is_on


class CloudReadiness(CloudEntity, BinarySensorEntity):
    def __init__(self, coordinator, panel, part, home):
        super().__init__(coordinator, panel, part, kind="ready_home" if home else "ready_away")
        self.home = home
        self._attr_name = "Ready for perimeter arming" if home else "Ready for full arming"

    @property
    def is_on(self):
        part = self._part
        return (part.ready_home if self.home else part.ready_away) if part else None

    def _signature(self):
        return self.available, self.is_on


class CloudDiagnostic(CloudEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, panel, kind):
        super().__init__(coordinator, panel, kind=kind)
        self.kind = kind
        self._attr_name = {"mains": "Mains power event", "battery_fault": "Battery fault event",
                           "battery_test": "Battery test event"}[kind]

    @property
    def _diagnostic(self):
        p = self._panel
        return next((d for d in p.diagnostics if d.kind == self.kind), None) if p else None

    @property
    def available(self):
        d = self._diagnostic
        return bool(super().available and d and d.fresh)

    @property
    def native_value(self):
        d = self._diagnostic
        return d.event.state if d and d.event and d.event.state != "unknown" else None

    @property
    def extra_state_attributes(self):
        d = self._diagnostic
        return {"history_fresh": bool(d and d.fresh),
                "last_event_local_time": d.event.timestamp.isoformat() if d and d.event else None}

    def _signature(self):
        return self.available, self._diagnostic


def entities_for_platform(coordinator, view, platform):
    for panel in view.panels:
        if platform == "binary_sensor":
            yield CloudConnectivity(coordinator, panel)
        if platform == "sensor":
            for diag in panel.diagnostics:
                yield CloudDiagnostic(coordinator, panel, diag.kind)
        for part in panel.partitions:
            if platform == "alarm_control_panel":
                yield CloudAlarm(coordinator, panel, part)
            elif platform == "binary_sensor":
                yield CloudReadiness(coordinator, panel, part, False)
                yield CloudReadiness(coordinator, panel, part, True)
                for zone in part.zones:
                    yield CloudZone(coordinator, panel, part, zone)
            elif platform == "switch":
                for zone in part.zones:
                    yield CloudBypass(coordinator, panel, part, zone)


async def async_setup_cloud_platform(entry, coordinator, async_add_entities, platform):
    # Add newly discovered memberships after a structural refresh. Existing
    # entities become unavailable if their stable target disappears.
    known = set()

    def add_new(view):
        entities = []
        for entity in entities_for_platform(coordinator, view, platform):
            if entity.unique_id not in known:
                known.add(entity.unique_id)
                entities.append(entity)
        if entities:
            async_add_entities(entities)

    add_new(coordinator.data)
    entry.async_on_unload(coordinator.subscribe(add_new))
