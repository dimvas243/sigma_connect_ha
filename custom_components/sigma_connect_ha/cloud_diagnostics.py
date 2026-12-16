"""Historical diagnostics, not live power or battery telemetry."""
from dataclasses import dataclass
from datetime import datetime


# Wireless battery events require peripheral identifiers before they can
# be reduced into device-specific states. Never aggregate them as one flag.
DIAGNOSTIC_CODES = {
    "mains": {31: "failed", 32: "restored"},
    "battery_fault": {33: "low", 34: "restored"},
    "battery_test": {75: "failed", 76: "passed"},
}


@dataclass(frozen=True)
class DiagnosticEvent:
    timestamp: datetime
    codes: frozenset[int]

    @property
    def state(self):
        for mapping in DIAGNOSTIC_CODES.values():
            if self.codes and self.codes <= mapping.keys():
                if len(self.codes) == 1:
                    return mapping[next(iter(self.codes))]
                return "ambiguous"
        return "unknown"


class DiagnosticHistory:
    """Retain latest events per panel across rolling history windows.

    Panel clocks are naive local timestamps. Same-minute conflicts remain
    ambiguous. Absence of an event never implies a healthy device.
    Persistence across process restarts belongs to the HA coordinator.
    """
    def __init__(self):
        self._events = {}

    def ingest(self, serial, rows):
        for kind, mapping in DIAGNOSTIC_CODES.items():
            matches = [(stamp, icon) for stamp, icon in rows if icon in mapping]
            if not matches:
                continue
            latest = max(stamp for stamp, _ in matches)
            codes = frozenset(icon for stamp, icon in matches if stamp == latest)
            key = (str(serial), kind)
            old = self._events.get(key)
            if old is None or latest > old.timestamp:
                self._events[key] = DiagnosticEvent(latest, codes)
            elif latest == old.timestamp:
                self._events[key] = DiagnosticEvent(latest, old.codes | codes)

    def get(self, serial, kind):
        return self._events.get((str(serial), kind))

    def retain_panels(self, serials):
        allowed = {str(serial) for serial in serials}
        self._events = {key: event for key, event in self._events.items()
                        if key[0] in allowed}
