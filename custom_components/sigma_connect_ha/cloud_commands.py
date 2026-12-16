"""Explicit, single-target Sigma Cloud commands and state confirmation.

A successful HTTP request is not proof of panel execution. Never retry a
command automatically; a lost acknowledgement can mean it already executed.
"""
from dataclasses import dataclass
from .cloud_state import identifier, arming_ready, alarm_state


class CommandError(Exception):
    """Command was refused locally, before transmission."""


class CommandUncertain(CommandError):
    """Command may have been transmitted; verify before trying again."""


ARM_CODES = {"arm_away": "001", "arm_home": "010", "disarm": "000"}
BYPASS_CODES = {"bypass": "1", "restore": "2"}
ARM_RESULTS = {
    "arm_away": {"001", "100"},
    "arm_home": {"010", "101", "110", "111"},
    "disarm": {"000"},
}


@dataclass(frozen=True)
class Command:
    serial: str
    section: str
    action: str
    zone: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "serial", identifier(self.serial))
        object.__setattr__(self, "section", identifier(self.section))
        if self.action in ARM_CODES and self.zone is None:
            return
        if self.action in BYPASS_CODES and self.zone is not None:
            object.__setattr__(self, "zone", identifier(self.zone))
            return
        raise CommandError("Invalid command or target")

    def payload(self):
        if self.zone is None:
            change = {"entity": "section", "type": "state",
                      "id": self.section, "state": ARM_CODES[self.action]}
        else:
            change = {"entity": "zone", "type": "bypass",
                      "sectionId": self.section, "id": self.zone,
                      "bypass": BYPASS_CODES[self.action]}
        return {"serial_number": self.serial, "change": change}

    def target(self, state):
        try:
            section = state.snapshot()[self.serial]["sections"][self.section]
            return section, section["zones"][self.zone] if self.zone is not None else section
        except KeyError:
            raise CommandError("Unknown panel, partition or zone") from None

    def validate(self, state):
        """Return False for a known, already-achieved state."""
        if not state.available(self.serial):
            raise CommandError("Panel unavailable or stale")
        section, target = self.target(state)
        if self.zone is not None:
            if target.get("bypass") not in ("1", "2"):
                raise CommandError("Unknown zone bypass state")
        elif alarm_state(section) is None:
            raise CommandError("Unknown partition state")
        if self.matches(state):
            return False
        if self.zone is not None:
            # Shared zone numbers can appear in more than one partition.
            sections = state.snapshot()[self.serial]["sections"].values()
            if any(alarm_state(s) != "disarmed" for s in sections if self.zone in s["zones"]):
                raise CommandError("Bypass changes require all affected partitions to be disarmed")
        elif self.action != "disarm":
            if alarm_state(section) != "disarmed":
                raise CommandError("Partition must be disarmed before arming")
            if arming_ready(section, self.action == "arm_home") is not True:
                raise CommandError("Partition is not ready to arm")
        return True

    def matches(self, state):
        if not state.available(self.serial):
            return False
        _, target = self.target(state)
        if self.zone is not None:
            return target.get("bypass") == BYPASS_CODES[self.action]
        return target.get("state") in ARM_RESULTS[self.action] and target.get("alarm") == "2"

    def observes(self, message):
        """Only a push explicitly mentioning the affected field can confirm."""
        if str(message.get("serial_number")) != self.serial:
            return False
        for section in message.get("changes", {}).get("sections", []):
            if str(section.get("id")) != self.section:
                continue
            if self.zone is None:
                return "state" in section or "alarm" in section
            return any(str(z.get("id")) == self.zone and "bypass" in z
                       for z in section.get("zones", []))
        return False


@dataclass(frozen=True)
class CommandResult:
    status: str
    value: str
