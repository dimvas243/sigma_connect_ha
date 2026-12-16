# custom_components/sigma_connect_ha/sensor.py

from homeassistant.components.sensor import SensorEntity, SensorDeviceClass, SensorStateClass
from homeassistant.helpers.entity import EntityCategory
from homeassistant.const import UnitOfTime
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.const import UnitOfElectricPotential

from .const import DOMAIN, CONF_CONNECTION_MODE, MODE_CLOUD

async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    if entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD:
        from .cloud_entities import async_setup_cloud_platform
        return await async_setup_cloud_platform(entry, coordinator, async_add_entities, "sensor")
    if getattr(coordinator, "native_tcp", False) is True or getattr(coordinator, "partition_ids", ("1",)) == ("1", "2"):
        return await _async_setup_partition_sensors(hass, entry, async_add_entities)
    sensors = []

    sensors.append(
        SigmaSensor(coordinator, entry, "Alarm Status", lambda d: d.get("status"))
    )
    sensors.append(
        SigmaSensor(coordinator, entry, "Zones Bypassed", lambda d: d.get("zones_bypassed"))
    )
    sensors.append(
        SigmaSensor(
            coordinator,
            entry,
            "Battery Voltage",
            lambda d: d.get("battery_volt"),
            UnitOfElectricPotential.VOLT,
        )
    )
    sensors.append(
        SigmaSensor(coordinator, entry, "AC Power", lambda d: d.get("ac_power"))
    )

    for zone in coordinator.data.get("zones", []):
        zid = zone["zone"]
        name = zone["description"]
        sensors.append(
            SigmaSensor(
                coordinator,
                entry,
                f"Zone {zid} - {name} Status",
                lambda d, zid=zid: next(z for z in d["zones"] if z["zone"] == zid)["status"],
            )
        )
        sensors.append(
            SigmaSensor(
                coordinator,
                entry,
                f"Zone {zid} - {name} Bypass",
                lambda d, zid=zid: next(z for z in d["zones"] if z["zone"] == zid)["bypass"],
            )
        )

    async_add_entities(sensors)


class SigmaSensor(CoordinatorEntity, SensorEntity):
    def __init__(self, coordinator, entry, name, value_fn, unit=None):
        super().__init__(coordinator)
        self.entry = entry
        self._attr_name = f"Sigma {name}"
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_{name.lower().replace(' ', '_')}"
        self._value_fn = value_fn
        self._attr_native_unit_of_measurement = unit

    @property
    def native_value(self):
        try:
            return self._value_fn(self.coordinator.data)
        except (KeyError, StopIteration):
            return None

    @property
    def device_info(self):
        """Attach to the Sigma Alarm device."""
        from .tcp_entity import panel_device_info
        return panel_device_info(self.coordinator, self.entry)


async def _async_setup_partition_sensors(hass, entry, async_add_entities):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    sensors = []

    sensors.append(
        PartitionSensor(coordinator, entry, "Alarm Status", lambda d: d.get("status"))
    )
    sensors.append(
        PartitionSensor(coordinator, entry, "Zones Bypassed", lambda d: d.get("zones_bypassed"))
    )
    sensors.append(
        PartitionSensor(
            coordinator,
            entry,
            "Battery Voltage",
            lambda d: d.get("battery_volt"),
            UnitOfElectricPotential.VOLT,
        )
    )
    sensors.append(
        PartitionSensor(coordinator, entry, "AC Power", lambda d: d.get("ac_power"))
    )

    for zone in coordinator.data.get("zones", []):
        zid = zone["zone"]
        name = zone["description"]
        sensors.append(
            PartitionSensor(
                coordinator,
                entry,
                f"Zone {zid} - {name} Status",
                lambda d, zid=zid: next(z for z in d["zones"] if z["zone"] == zid)["status"],
                requires_zones=True,
            )
        )
        sensors.append(
            PartitionSensor(
                coordinator,
                entry,
                f"Zone {zid} - {name} Bypass",
                lambda d, zid=zid: next(z for z in d["zones"] if z["zone"] == zid)["bypass"],
                requires_zones=True,
            )
        )

    if "2" in coordinator.partition_ids:
        second = (coordinator.data or {}).get("partition_2") or {}
        for label, key, unit in (
            ("Alarm Status", "status", None),
            ("Zones Bypassed", "zones_bypassed", None),
        ):
            sensors.append(PartitionSensor(coordinator, entry, f"Partition 2 {label}",
                lambda d, key=key: (d.get("partition_2") or {}).get(key), unit, "2"))
        for zone in second.get("zones", []):
            for label, key in (("Status", "status"), ("Bypass", "bypass")):
                zid = zone["zone"]
                sensors.append(PartitionSensor(coordinator, entry,
                    f"Partition 2 Zone {zid} - {zone['description']} {label}",
                    lambda d, zid=zid, key=key: next(
                        (z.get(key) for z in (d.get("partition_2") or {}).get("zones", [])
                         if z["zone"] == zid), None), partition="2", requires_zones=True))
    if getattr(coordinator, "native_tcp", False) is True:
        sensors.extend(PartitionHistorySensor(coordinator, entry, p, kind)
                       for p in coordinator.partition_ids for kind in ("events", "actions"))
        sensors.extend(TcpDiagnosticSensor(coordinator, entry, *args) for args in (
            ("latency_ms", "TCP response latency", SensorDeviceClass.DURATION, UnitOfTime.MILLISECONDS, SensorStateClass.MEASUREMENT),
            ("last_success", "TCP last successful poll", SensorDeviceClass.TIMESTAMP, None, None),
            ("failures", "TCP poll failures", None, None, SensorStateClass.TOTAL_INCREASING),
            ("recoveries", "TCP recoveries", None, None, SensorStateClass.TOTAL_INCREASING),
        ))
    async_add_entities(sensors)


class PartitionSensor(SigmaSensor):
    def __init__(self, coordinator, entry, name, value_fn, unit=None, partition="1", requires_zones=False):
        super().__init__(coordinator, entry, name, value_fn, unit)
        self.partition = partition
        self._requires_zones = requires_zones
        # Keep the registry IDs for compatibility, but prefer the native
        # opening sensors, bypass switches and alarm control panels.
        redundant = requires_zones or name in ("Alarm Status", "Partition 2 Alarm Status")
        if getattr(coordinator, "native_tcp", False) is True and redundant:
            self._attr_entity_registry_enabled_default = False

    @property
    def device_info(self):
        if getattr(self.coordinator, "native_tcp", False) is True:
            from .tcp_entity import panel_device_info, partition_device_info
            if self._attr_name in ("Sigma Battery Voltage", "Sigma AC Power"):
                return panel_device_info(self.coordinator, self.entry)
            return partition_device_info(self.entry, self.partition, getattr(self.coordinator, "parent_device_id", None))
        return super().device_info

    @property
    def native_value(self):
        data = self.coordinator.data or {}
        part = data if self.partition == "1" else (data.get("partition_2") or {})
        if self._requires_zones and not part.get("zones_available", True):
            return None
        try:
            return self._value_fn(self.coordinator.data or {})
        except (KeyError, StopIteration):
            return None

    @property
    def available(self):
        data = self.coordinator.data or {}
        if self.partition == "2":
            data = data.get("partition_2")
        if getattr(self.coordinator, "native_tcp", False) is True:
            key = {"Sigma Battery Voltage": "battery_volt", "Sigma AC Power": "ac_power"}.get(self._attr_name)
            if key is not None:
                return (self.coordinator.data or {}).get(key) is not None
        return (super().available and data is not None and data.get("available", True)
                and (not self._requires_zones or data.get("zones_available", True)))


class TcpDiagnosticSensor(CoordinatorEntity, SensorEntity):
    """Local polling statistics remain readable during panel outages."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, key, name, device_class, unit, state_class):
        super().__init__(coordinator)
        self.entry = entry
        self.key = key
        # Per-poll latency and timestamps are troubleshooting tools, not
        # default recorder traffic. Failure/recovery counters stay enabled.
        self._attr_entity_registry_enabled_default = key not in ("latency_ms", "last_success")
        self._attr_name = name
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_tcp_{key}"
        self._attr_device_class = device_class
        self._attr_native_unit_of_measurement = unit
        self._attr_state_class = state_class

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get("tcp_diagnostics", {}).get(self.key)

    @property
    def device_info(self):
        from .tcp_entity import panel_device_info
        return panel_device_info(self.coordinator, self.entry)


class PartitionHistorySensor(CoordinatorEntity, SensorEntity):
    """Latest panel history record, with the most recent page in attributes."""

    _attr_has_entity_name = True

    def __init__(self, coordinator, entry, partition, kind):
        super().__init__(coordinator)
        self.entry = entry
        self.partition = partition
        self.kind = kind
        self._attr_name = "Last Event" if kind == "events" else "Last Action"
        self._attr_unique_id = f"{DOMAIN}_{entry.entry_id}_p{partition}_last_{kind[:-1]}"

    @property
    def _page(self):
        return (self.coordinator.data or {}).get("history", {}).get(f"{self.partition}_{self.kind}")

    @property
    def available(self):
        return super().available and self._page is not None

    @property
    def native_value(self):
        records = (self._page or {}).get("records", [])
        return records[0]["description"][:255] if records else None

    @property
    def extra_state_attributes(self):
        page = self._page or {}
        records = page.get("records", [])
        return {"partition": int(self.partition), "records": records,
                "has_more": page.get("has_more", False),
                "panel_time": records[0]["panel_time"] if records else None}

    @property
    def device_info(self):
        from .tcp_entity import partition_device_info
        return partition_device_info(self.entry, self.partition, getattr(self.coordinator, "parent_device_id", None))
