"""Standalone cloud state cache; no Home Assistant or transport dependencies."""
from copy import deepcopy
from datetime import datetime, timezone


class StateError(ValueError):
    pass


def identifier(value):
    if type(value) not in (str, int) or not str(value):
        raise StateError("Missing identifier")
    return str(value)


def indexed(rows, field):
    if not isinstance(rows, list):
        raise StateError("Expected list")
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise StateError("Invalid row")
        key = identifier(row.get(field))
        if key in result:
            raise StateError("Duplicate identifier")
        result[key] = deepcopy(row)
    return result


def detection_age(panel, now=None):
    try:
        stamp = datetime.fromisoformat(panel["lastDetect"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        age = ((now or datetime.now(timezone.utc)) - stamp).total_seconds()
        return age if age >= -10 else None
    except (KeyError, AttributeError, ValueError, TypeError):
        return None


class CloudState:
    def __init__(self):
        self._panels = {}
        self.connected = False

    def snapshot(self):
        return deepcopy(self._panels)

    def replace(self, systems):
        panels = indexed(systems, "serial_number")
        for panel in panels.values():
            panel["sections"] = indexed(panel.get("sections"), "id")
            for section in panel["sections"].values():
                section["zones"] = indexed(section.get("zones", []), "id")
            panel["pgms"] = indexed(panel.get("pgms", []), "id")
        self._panels = panels

    def update_metadata(self, systems):
        incoming = indexed(systems, "serial_number")
        if incoming.keys() != self._panels.keys():
            raise StateError("Panel structure changed")
        candidate = deepcopy(self._panels)
        for key, panel in incoming.items():
            for field in ("lastDetect", "status"):
                if field in panel:
                    candidate[key][field] = panel[field]
                else:
                    candidate[key].pop(field, None)
        self._panels = candidate

    def apply(self, message):
        if not isinstance(message, dict):
            raise StateError("Invalid change")
        key = identifier(message.get("serial_number"))
        if key not in self._panels:
            raise StateError("Unknown panel")
        changes = message.get("changes")
        if not isinstance(changes, dict):
            raise StateError("Invalid changes")
        panel = deepcopy(self._panels[key])
        for sid, patch in indexed(changes.get("sections", []), "id").items():
            if sid not in panel["sections"]:
                raise StateError("Unknown section")
            section = panel["sections"][sid]
            for field in ("state", "alarm", "alarmZone", "readyperimarm", "readyfullarm"):
                if field in patch:
                    section[field] = patch[field]
            for zid, zone in indexed(patch.get("zones", []), "id").items():
                if zid not in section["zones"]:
                    raise StateError("Unknown zone")
                for field in ("state", "bypass"):
                    if field in zone:
                        section["zones"][zid][field] = zone[field]
            # Thermostats and PGMs are not exposed as entities yet.
        for pid, patch in indexed(changes.get("pgms", []), "id").items():
            if pid not in panel["pgms"]:
                raise StateError("Unknown PGM")
            if "state" in patch:
                panel["pgms"][pid]["state"] = patch["state"]
        changed = panel != self._panels[key]
        self._panels[key] = panel
        return changed

    def available(self, key, now=None):
        panel = self._panels.get(key)
        age = detection_age(panel, now) if panel else None
        return self.connected and age is not None and age <= 120 and str(panel.get("status")) == "1"
