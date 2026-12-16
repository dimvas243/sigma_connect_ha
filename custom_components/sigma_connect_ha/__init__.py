"""Bootstrap for the Sigma Alarm integration."""
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.typing import ConfigType
from homeassistant.helpers import config_validation as cv 

from .const import DOMAIN, CONF_CONNECTION_MODE, MODE_CLOUD
from .coordinator import SigmaCoordinator

PLATFORMS = ["sensor", "alarm_control_panel"]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

async def async_setup(hass: HomeAssistant, _: ConfigType) -> bool:
    """Register on-demand integration actions."""
    from .history_service import async_register_history
    async_register_history(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Create the config‑entry and a device so the tile is shown."""
    if entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD:
        from homeassistant.exceptions import ConfigEntryError
        from .cloud_dependencies import async_ensure_cloud_dependencies, CloudDependencyError
        try:
            await async_ensure_cloud_dependencies(hass)
        except CloudDependencyError as exc:
            raise ConfigEntryError(str(exc)) from exc
        from .cloud_setup import async_setup_cloud_entry
        return await async_setup_cloud_entry(hass, entry)
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, "sigma_connect_ha")
    version = integration.manifest.get("version", "unknown")

    native_tcp = entry.options.get("native_tcp", entry.data.get("native_tcp", False))
    if native_tcp:
        from .tcp_coordinator import SigmaTcpCoordinator
        coordinator = SigmaTcpCoordinator(hass, entry)
        await coordinator.async_start()
    else:
        coordinator = SigmaCoordinator(hass, entry)
        coordinator.client._config["version"] = version
        await coordinator.async_config_entry_first_refresh()

    # ---- mandatory: register one device so HA shows a card ----
    from .tcp_entity import panel_device_info
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        **panel_device_info(coordinator, entry),
    )

    if native_tcp:
        from .tcp_entity import partition_device_info
        coordinator.parent_device_id = (
            parent.id if "via_device_id" in dr.DeviceInfo.__annotations__ else None
        )
        for partition in coordinator.partition_ids:
            registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                **partition_device_info(entry, partition, coordinator.parent_device_id),
            )

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "coordinator": coordinator,
        "config": entry.data,
    }

    # ---- forward exactly once (duplicates hide the tile) ----
    platforms = PLATFORMS + ["switch", "binary_sensor"] if native_tcp else PLATFORMS
    try:
        await hass.config_entries.async_forward_entry_setups(entry, platforms)
        if native_tcp:
            coordinator.async_begin_polling()
    except BaseException:
        await coordinator.async_stop()
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD:
        from .cloud_setup import async_unload_cloud_entry
        return await async_unload_cloud_entry(hass, entry)
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    native_tcp = getattr(coordinator, "native_tcp", False) is True
    platforms = PLATFORMS + ["switch", "binary_sensor"] if native_tcp else PLATFORMS
    unload_ok = await hass.config_entries.async_unload_platforms(entry, platforms)
    if unload_ok:
        await coordinator.async_stop()
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok
