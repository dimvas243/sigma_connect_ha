"""Shared native TCP entity metadata, independent of zone descriptions."""
from .const import DOMAIN
from .tcp_settings import partition_name


def panel_device_info(coordinator, entry):
    result = {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": "Sigma Alarm",
        "manufacturer": "Sigma",
    }
    client = coordinator.client
    info = getattr(client, "panel_info", None)
    if isinstance(info, dict):
        result.update(info)
    info = getattr(coordinator, "panel_info", None)
    if isinstance(info, dict):
        result.update(info)
    version = getattr(client, "version", None)
    if isinstance(version, str) and version:
        result["sw_version"] = version
    return result


def partition_device_info(entry, partition, parent_id=None):
    partition = str(partition)
    return {
        "identifiers": {(DOMAIN, f"{entry.entry_id}_partition_{partition}")},
        "name": partition_name(entry, partition),
        "manufacturer": "Sigma",
        "model": "Alarm partition",
        **({"via_device_id": parent_id} if isinstance(parent_id, str) and parent_id
           else {"via_device": (DOMAIN, entry.entry_id)}),
    }


def zone_unique_id(entry, partition, zone, kind):
    return f"{DOMAIN}_{entry.entry_id}_p{partition}_zone_{int(zone):02d}_{kind}"
