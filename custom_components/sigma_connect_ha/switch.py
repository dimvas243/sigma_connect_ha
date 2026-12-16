"""Native TCP zone bypass switches."""
from homeassistant.components.switch import SwitchEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, CONF_CONNECTION_MODE, MODE_CLOUD
from .tcp_entity import partition_device_info, zone_unique_id


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    if entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD:
        from .cloud_entities import async_setup_cloud_platform
        return await async_setup_cloud_platform(entry, coordinator, async_add_entities, "switch")
    entities = []
    for partition in coordinator.partition_ids:
        data = coordinator.data if partition == "1" else coordinator.data.get("partition_2", {})
        for zone in data.get("zones", []):
            entities.append(SigmaBypassSwitch(coordinator, entry, partition, zone))
    async_add_entities(entities)


class SigmaBypassSwitch(CoordinatorEntity, SwitchEntity):
    def __init__(self, coordinator, entry, partition, zone):
        super().__init__(coordinator)
        self.entry = entry
        self.partition = partition
        self.zone = zone["zone"]
        self._attr_name = f"Sigma P{partition} Zone {self.zone} - {zone['description']} Bypass Control"
        self._attr_unique_id = zone_unique_id(entry, partition, self.zone, "bypass_control")

    @property
    def _part(self):
        data = self.coordinator.data or {}
        return data if self.partition == "1" else data.get("partition_2", {})

    @property
    def _zone(self):
        return next((z for z in self._part.get("zones", []) if z["zone"] == self.zone), None)

    @property
    def available(self):
        return (super().available and self._part.get("available", False)
                and self._part.get("zones_available", False) and self._zone is not None)

    @property
    def is_on(self):
        zone = self._zone
        return zone.get("bypass") if zone else None

    @property
    def device_info(self):
        return partition_device_info(self.entry, self.partition, getattr(self.coordinator, "parent_device_id", None))

    async def async_turn_on(self, **kwargs):
        await self.coordinator.async_bypass(int(self.partition), int(self.zone), True)

    async def async_turn_off(self, **kwargs):
        await self.coordinator.async_bypass(int(self.partition), int(self.zone), False)
