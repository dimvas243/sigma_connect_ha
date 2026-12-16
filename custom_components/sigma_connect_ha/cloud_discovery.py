"""Discover configured, account-visible topology from the cloud state cache."""
from collections import defaultdict
from dataclasses import dataclass

from .cloud_state import CloudState, registration_status


def _name(row, fallback):
    name = row.get("name")
    return name.strip() if isinstance(name, str) and name.strip() else fallback


@dataclass(frozen=True)
class DiscoveredZone:
    id: str
    name: str
    partition_ids: tuple[str, ...]

    @property
    def shared(self):
        return len(self.partition_ids) > 1


@dataclass(frozen=True)
class DiscoveredPartition:
    id: str
    name: str
    zones: tuple[DiscoveredZone, ...]


@dataclass(frozen=True)
class DiscoveredPanel:
    serial: str
    name: str
    registration: str
    partitions: tuple[DiscoveredPartition, ...]

    @property
    def zone_count(self):
        """Number of distinct zone numbers within this panel."""
        return len({zone.id for part in self.partitions for zone in part.zones})


def discover_topology(state: CloudState) -> tuple[DiscoveredPanel, ...]:
    """Build immutable discovery results, preserving per-partition memberships.

    No network requests are performed. Only the account-visible snapshot is
    represented. Panel serial, partition id and zone id are the stable keys;
    labels and positions in the response are not identities.
    """
    result = []
    for index, (serial, panel) in enumerate(state.snapshot().items(), 1):
        registration = registration_status(panel)
        partitions = panel["sections"] if registration == "registered" else {}
        memberships = defaultdict(list)
        for sid, section in partitions.items():
            for zid in section["zones"]:
                memberships[zid].append(sid)
        result.append(DiscoveredPanel(
            serial, _name(panel, f"Panel {index}"), registration,
            tuple(DiscoveredPartition(
                sid, _name(section, f"Partition {sid}"),
                tuple(DiscoveredZone(
                    zid, _name(zone, f"Zone {zid}"), tuple(memberships[zid])
                ) for zid, zone in section["zones"].items())
            ) for sid, section in partitions.items())
        ))
    return tuple(result)
