"""Native TCP binary sensors, one per configured partition-zone membership."""
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .tcp_entity import partition_device_info, zone_unique_id


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    entities = []
    for partition in coordinator.partition_ids:
        part = coordinator.data if partition == "1" else coordinator.data.get("partition_2", {})
        for zone in part.get("zones", []):
            entities.append(SigmaZoneBinarySensor(coordinator, entry, partition, zone))
    async_add_entities(entities)


class SigmaZoneBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Report actual zone opening, independently of bypass and arming."""

    _attr_device_class = BinarySensorDeviceClass.OPENING
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, partition, zone):
        super().__init__(coordinator)
        self.entry = entry
        self.partition = partition
        self.zone = zone["zone"]
        self._attr_name = f"Zone {self.zone} - {zone['description']}" if zone["description"] else f"Zone {self.zone}"
        self._attr_unique_id = zone_unique_id(entry, partition, self.zone, "opening")

    @property
    def _part(self):
        data = self.coordinator.data or {}
        return data if self.partition == "1" else data.get("partition_2") or {}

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
        if zone is None or not self.available:
            return None
        return {"Open": True, "Closed": False}.get(zone.get("status"))

    @property
    def extra_state_attributes(self):
        zone = self._zone
        if zone is None or not self.available:
            return {}
        return {"zone_number": int(self.zone), "partition": int(self.partition),
                "bypassed": zone.get("bypass")}

    @property
    def device_info(self):
        return partition_device_info(self.entry, self.partition)
