"""Home Assistant lifecycle for cloud entries only."""
from homeassistant.const import CONF_PASSWORD
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr

from .const import DOMAIN, CONF_CLOUD_EMAIL, CONF_CLOUD_PANELS
from .cloud_client import AuthError
from .cloud_coordinator import CloudCoordinator, CoordinatorError
from .cloud_entities import panel_device, partition_device, identity
from homeassistant.helpers import entity_registry as er

CLOUD_PLATFORMS = ["alarm_control_panel", "binary_sensor", "switch"]


async def async_setup_cloud_entry(hass, entry):
    selected = entry.options.get(CONF_CLOUD_PANELS, entry.data[CONF_CLOUD_PANELS])
    if not selected:
        raise ConfigEntryNotReady("No cloud panels selected")
    coordinator = CloudCoordinator(entry.data[CONF_CLOUD_EMAIL], entry.data[CONF_PASSWORD],
                                   selected_serials=selected)
    try:
        await coordinator.start()
    except AuthError as exc:
        raise ConfigEntryAuthFailed("Sigma Cloud authorization rejected") from exc
    except CoordinatorError as exc:
        raise ConfigEntryNotReady("Sigma Cloud synchronization failed") from exc

    entries = hass.data.setdefault(DOMAIN, {})
    entries[entry.entry_id] = {"coordinator": coordinator, "config": entry.data}
    registry = dr.async_get(hass)
    known = set()
    reauth_requested = False

    def sync_devices(view):
        nonlocal reauth_requested
        if view.failure == "authentication_failed" and not reauth_requested:
            reauth_requested = True
            start_reauth = (getattr(entry, "async_start_reauth_if_available", None)
                            or getattr(entry, "async_start_reauth", None))
            if start_reauth is not None:
                start_reauth(hass)
        for panel in view.panels:
            panel_key = (panel.serial, None)
            if panel_key not in known:
                registry.async_get_or_create(config_entry_id=entry.entry_id,
                                             **panel_device(panel.serial, panel.name))
                known.add(panel_key)
            for part in panel.partitions:
                key = (panel.serial, part.id)
                if key not in known:
                    registry.async_get_or_create(config_entry_id=entry.entry_id,
                                                 **partition_device(panel.serial, part.id, part.name))
                    known.add(key)

    unsubscribe = coordinator.subscribe(sync_devices)
    try:
        sync_devices(coordinator.data)
        await hass.config_entries.async_forward_entry_setups(entry, CLOUD_PLATFORMS)
        # Remove only obsolete cloud entities belonging to this entry.
        # Battery diagnostics stay in the coordinator; mains is now binary.
        entity_registry = er.async_get(hass)
        for panel in coordinator.data.panels:
            obsolete = [("sensor", identity(panel.serial, None, None, kind))
                        for kind in ("mains", "battery_fault", "battery_test")]
            obsolete += [("binary_sensor", identity(panel.serial, part.id, None, kind))
                         for part in panel.partitions for kind in ("ready_away", "ready_home")]
            for domain, unique_id in obsolete:
                old_id = entity_registry.async_get_entity_id(domain, DOMAIN, unique_id)
                if old_id:
                    old = entity_registry.async_get(old_id)
                    if old is not None and old.config_entry_id == entry.entry_id:
                        entity_registry.async_remove(old_id)
    except BaseException:
        unsubscribe()
        await coordinator.stop()
        entries.pop(entry.entry_id, None)
        raise
    entry.async_on_unload(unsubscribe)

    async def reload_entry(hass, updated_entry):
        await hass.config_entries.async_reload(updated_entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(reload_entry))
    return True


async def async_unload_cloud_entry(hass, entry):
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    if not await hass.config_entries.async_unload_platforms(entry, CLOUD_PLATFORMS):
        return False
    await coordinator.stop()
    hass.data[DOMAIN].pop(entry.entry_id, None)
    return True
