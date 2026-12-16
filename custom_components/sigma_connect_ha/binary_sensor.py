"""Native TCP binary sensors, one per configured partition-zone membership."""
from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.entity import EntityCategory

from .const import DOMAIN, CONF_CONNECTION_MODE, MODE_CLOUD
from .tcp_entity import panel_device_info, partition_device_info, zone_unique_id


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    if entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD:
        from .cloud_entities import async_setup_cloud_platform
        return await async_setup_cloud_platform(entry, coordinator, async_add_entities, "binary_sensor")
    entities = []
    for partition in coordinator.partition_ids:
        part = coordinator.data if partition == "1" else coordinator.data.get("partition_2", {})
        for zone in part.get("zones", []):
            entities.append(SigmaZoneBinarySensor(coordinator, entry, partition, zone))
    entities.append(TcpConnectionBinarySensor(coordinator, entry))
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
        return partition_device_info(self.entry, self.partition, getattr(self.coordinator, "parent_device_id", None))


class TcpConnectionBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Off during recovery; on after fresh polls of every partition."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_name = "TCP connection"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator)
        self.entry = entry
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_tcp_connected"

    @property
    def is_on(self):
        return (self.coordinator.data or {}).get("tcp_diagnostics", {}).get("connected")

    @property
    def extra_state_attributes(self):
        data = (self.coordinator.data or {}).get("tcp_diagnostics", {})
        return {"last_error": data.get("error"), "retry_delay_seconds": data.get("retry_in")}

    @property
    def device_info(self):
        return panel_device_info(self.coordinator, self.entry)
