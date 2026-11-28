"""Experimental IXION application protocol (TCP port 5052).

Framing has been observed on AEOLUS firmware 10.3. Other firmware and
alarm-triggered response layouts require validation before integration.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections import deque
from dataclasses import dataclass
from datetime import date, datetime
import re
import math


class TcpProtocolError(Exception):
    """Unexpected or incomplete panel response."""


class TcpBusyError(TcpProtocolError):
    """Panel is occupied by another client."""


class TcpCommandRejected(TcpProtocolError):
    """Panel explicitly rejected a control operation."""


class TcpCommandUncertain(TcpProtocolError):
    """Command may have executed; inspect state before another attempt."""


class TcpAuthenticationError(TcpProtocolError):
    """Panel rejected authentication."""


# Only fixed, locally generated messages may be logged. Never include wire data,
# credentials, raw exception text, URLs or traceback chains in failure reports.
_SAFE_FAILURE_MESSAGES = frozenset({
    "Invalid hexadecimal field", "Duplicate partition", "Invalid partition",
    "Duplicate status field", "Unexpected status line", "Incomplete status",
    "Mismatched zone mask lengths", "Selected partition not advertised",
    "Missing advertised partition state", "Incomplete zone list",
    "Invalid zone record", "Invalid or duplicate zone number",
    "Invalid history framing", "Invalid history record", "Invalid history record fields",
    "Not connected", "Invalid or incomplete panel line", "Panel rejected access",
    "Panel busy", "Panel returned an error", "Too many empty separator lines",
    "Unexpected response start", "Response exceeds line limit",
    "Authentication previously rejected; recreate client", "Unexpected handshake",
    "Unexpected version response", "Configured PIN cannot access partition",
    "Panel returned wrong partition", "Unexpected history start",
    "History response exceeds line limit", "Command response missing partition",
    "Requested state not verified", "Command outcome unknown; refresh before retry",
    "open zones", "is armed", "is disarmed", "Zone is not configured in this partition",
})


def failure_detail(exc: BaseException) -> str:
    """Return a diagnostic description without exposing exception payloads."""
    name = type(exc).__name__
    if isinstance(exc, TimeoutError):
        return f"{name}: deadline exceeded"
    if isinstance(exc, OSError):
        return f"{name}: errno={exc.errno}" if isinstance(exc.errno, int) else name
    if isinstance(exc, (TcpProtocolError, ValueError)) and len(exc.args) == 1:
        message = exc.args[0]
        if isinstance(message, str) and message in _SAFE_FAILURE_MESSAGES:
            return f"{name}: {message}"
    return name


def _bytes(value: str) -> bytes:
    parts = value.split(",")
    if not all(re.fullmatch(r"[0-9a-fA-F]{2}", p.strip()) for p in parts):
        raise TcpProtocolError("Invalid hexadecimal field")
    return bytes(int(p, 16) for p in parts)


def _mask(value: str) -> int:
    return int.from_bytes(_bytes(value), "big")


def decode_partition_state(value: int) -> str:
    """Classify a partition byte using observed S-Mobile protocol semantics."""
    if type(value) is not int or not 0 <= value <= 255:
        raise ValueError("Partition state must be a byte")
    if value & 0x20:
        return "triggered"
    mode = value & 0x0F
    if mode in (0, 1):
        return "disarmed"
    if mode in (2, 3, 6, 7, 8, 9):
        return "armed_away"
    return "armed_home"


@dataclass(frozen=True)
class ZoneState:
    number: int
    is_open: bool
    bypassed: bool


@dataclass(frozen=True)
class PanelStatus:
    partition: int
    partitions: tuple[int, ...]
    partition_bytes: tuple[int, ...]
    zones: tuple[ZoneState, ...]
    fields: dict[str, str]

    @property
    def partition_states(self) -> dict[int, str]:
        """Decode advertised partitions only, in wire order."""
        return {p: decode_partition_state(self.partition_bytes[p - 1]) for p in self.partitions}


def parse_status(lines: list[str]) -> PanelStatus:
    """Decode an observed firmware 10.3 status table."""
    fields = {}
    partition = None
    for line in lines:
        if line.startswith("Partition:"):
            if partition is not None:
                raise TcpProtocolError("Duplicate partition")
            value = line.split(":", 1)[1].strip()
            if not re.fullmatch(r"[1-9][0-9]*", value):
                raise TcpProtocolError("Invalid partition")
            partition = int(value)
        elif "=" in line:
            key, value = (part.strip() for part in line.split("=", 1))
            if key in fields:
                raise TcpProtocolError("Duplicate status field")
            fields[key] = value
        else:
            raise TcpProtocolError("Unexpected status line")
    required = {"PARMASK", "PART", "MASK", "ZONES", "BYPASS"}
    if partition is None or not required <= fields.keys():
        raise TcpProtocolError("Incomplete status")
    mask, states, bypass = (_bytes(fields[k]) for k in ("MASK", "ZONES", "BYPASS"))
    if not len(mask) == len(states) == len(bypass):
        raise TcpProtocolError("Mismatched zone mask lengths")
    available = _mask(fields["PARMASK"])
    partitions = tuple(i + 1 for i in range(available.bit_length()) if available & (1 << i))
    if partition not in partitions:
        raise TcpProtocolError("Selected partition not advertised")
    configured, opened, bypassed = (int.from_bytes(v, "big") for v in (mask, states, bypass))
    zones = tuple(
        ZoneState(i + 1, bool(opened & (1 << i)), bool(bypassed & (1 << i)))
        for i in range(configured.bit_length()) if configured & (1 << i)
    )
    partition_bytes = tuple(_bytes(fields["PART"]))
    if max(partitions) > len(partition_bytes):
        raise TcpProtocolError("Missing advertised partition state")
    return PanelStatus(partition, partitions, partition_bytes, zones, fields)


def parse_zone_names(lines: list[str]) -> dict[int, str]:
    """Parse zone descriptions, preserving original Greek/Latin spelling."""
    if not lines or lines[0] != "#ZonesStart#" or lines[-1] != "#ZonesEnd#":
        raise TcpProtocolError("Incomplete zone list")
    names = {}
    for line in lines[1:-1]:
        match = re.fullmatch(r"\s*(\d+)(?:[ \t]+(.*))?", line)
        if not match:
            raise TcpProtocolError("Invalid zone record")
        number = int(match[1])
        if number < 1 or number in names:
            raise TcpProtocolError("Invalid or duplicate zone number")
        names[number] = (match[2] or "").strip()
    return names


@dataclass(frozen=True)
class HistoryRecord:
    index: int
    panel_time: str
    partition: int
    icon: int
    description: str


@dataclass(frozen=True)
class HistoryPage:
    records: tuple[HistoryRecord, ...]
    has_more: bool


def parse_history(lines: list[str], kind: str) -> HistoryPage:
    """Parse a single panel history page; preserve panel-local timestamps."""
    if kind not in ("events", "actions"):
        raise ValueError("Invalid history kind")
    prefix = kind.capitalize()
    if (len(lines) < 2 or lines[0] not in (f"#{prefix}Start#", f"#{prefix}Continue#")
            or lines[-1] not in (f"#{prefix}End#", f"#{prefix}More#")):
        raise TcpProtocolError("Invalid history framing")
    records = []
    for line in lines[1:-1]:
        parts = line.split(maxsplit=5)
        if len(parts) != 6:
            raise TcpProtocolError("Invalid history record")
        index, day, clock, partition, icon, description = parts
        try:
            stamp = datetime.strptime(f"{day} {clock}", "%d-%m-%Y %H:%M")
            if not all(re.fullmatch(r"[0-9]+", v) for v in (index, partition, icon)):
                raise ValueError
            records.append(HistoryRecord(int(index), stamp.isoformat(), int(partition),
                                         int(icon), description))
        except ValueError:
            raise TcpProtocolError("Invalid history record fields") from None
    return HistoryPage(tuple(records), lines[-1] == f"#{prefix}More#")


class TransactionGate:
    """Non-preemptive priority gate; FIFO within each priority.

    A queued control overtakes queued polling, never an in-flight frame.
    Cancellation removes a waiter without touching the active transaction.
    """

    def __init__(self):
        self._condition = asyncio.Condition()
        self._active = False
        self._controls = deque()
        self._reads = deque()

    @asynccontextmanager
    async def hold(self, *, priority=False):
        queue = self._controls if priority else self._reads
        ticket = object()
        async with self._condition:
            queue.append(ticket)
            try:
                await self._condition.wait_for(
                    lambda: not self._active
                    and queue[0] is ticket
                    and (priority or not self._controls)
                )
            except BaseException:
                queue.remove(ticket)
                self._condition.notify_all()
                raise
            queue.popleft()
            self._active = True
        try:
            yield
        finally:
            async with self._condition:
                self._active = False
                self._condition.notify_all()


class SigmaTcpClient:
    """Serialized persistent async session with explicit verified controls.

    No automatic authentication retries. The caller owns reconnect policy.
    After any interrupted transaction the connection is discarded.
    """

    def __init__(self, host: str, pin: str, port: int = 5052, timeout: float = 10,
                 *, status_timeout: float | None = None, command_timeout: float = 15,
                 second_pin: str | None = None):
        if not pin or not pin.isascii() or not pin.isdigit():
            raise ValueError("PIN must contain ASCII digits")
        status_timeout = min(timeout, 5) if status_timeout is None else status_timeout
        if not all(math.isfinite(v) and v > 0 for v in (timeout, status_timeout, command_timeout)):
            raise ValueError("Timeouts must be positive and finite")
        self.status_timeout = status_timeout
        self.command_timeout = command_timeout
        self._auth_rejected = False
        self.host, self.port, self.timeout = host, port, timeout
        if second_pin and (not second_pin.isascii() or not second_pin.isdigit()):
            raise ValueError("Second PIN must contain ASCII digits")
        self._pin = pin
        self._partition_pins = {1: pin, 2: second_pin} if second_pin and second_pin != pin else {}
        self._pin_switch_delay = 1.0
        self._reader = None
        self._writer = None
        self._gate = TransactionGate()
        self.version = None

    async def _close(self):
        writer = self._writer
        self._reader = self._writer = None
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 1)
            except (OSError, TimeoutError):
                pass

    async def close(self):
        async with self._gate.hold(priority=True):
            await self._close()

    async def _line(self) -> str:
        if self._reader is None:
            raise TcpProtocolError("Not connected")
        try:
            raw = await self._reader.readuntil(b"\n")
            line = raw.decode("utf-8").strip("\r\n")
        except (UnicodeError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            raise TcpProtocolError("Invalid or incomplete panel line") from None
        if line.startswith("ERROR:"):
            reason = line.casefold()
            if any(word in reason for word in ("acces denied", "access denied", "security code", "blocked")):
                self._auth_rejected = True
                raise TcpAuthenticationError("Panel rejected access")
            if "busy" in reason:
                raise TcpBusyError("Panel busy")
            for message in ("open zones", "is armed", "is disarmed"):
                if message in reason:
                    raise TcpCommandRejected(message)
            raise TcpProtocolError("Panel returned an error")
        return line

    async def _nonblank_line(self) -> str:
        """Ignore empty separator lines, but never discard unexpected data."""
        for _ in range(512):
            line = await self._line()
            if line.strip():
                return line
        raise TcpProtocolError("Too many empty separator lines")

    async def _send(self, command: str):
        if self._writer is None:
            raise TcpProtocolError("Not connected")
        self._writer.write((command + "\n").encode("ascii"))
        await self._writer.drain()

    async def _frame(self, start: str, end: str) -> list[str]:
        lines = []
        for _ in range(512):
            line = await self._line()
            if not line.strip():
                continue
            if not lines and not line.startswith(start):
                raise TcpProtocolError("Unexpected response start")
            lines.append(line)
            if line.startswith(end):
                return lines
        raise TcpProtocolError("Response exceeds line limit")

    async def _status(self) -> PanelStatus:
        return parse_status(await self._frame("PARMASK=", "THERM="))

    async def _connect(self) -> PanelStatus:
        if self._auth_rejected:
            raise TcpAuthenticationError("Authentication previously rejected; recreate client")
        await self._close()
        self._reader, self._writer = await asyncio.open_connection(
            self.host, self.port, limit=16384
        )
        if await self._nonblank_line() != "ID:":
            raise TcpProtocolError("Unexpected handshake")
        await self._send(date.today().strftime("%d-%m-%Y"))
        match = re.fullmatch(r"Version\s+(.+?)\s+OK", await self._nonblank_line())
        if not match:
            raise TcpProtocolError("Unexpected version response")
        self.version = match[1]
        await self._send("code=" + self._pin)
        return await self._status()

    async def _ensure_partition_pin(self, partition):
        """Called only inside the transaction gate: never overlap PIN sessions."""
        if not self._partition_pins or partition is None:
            return
        pin = self._partition_pins.get(partition)
        if pin is None:
            raise ValueError("No PIN configured for partition")
        if self._auth_rejected:
            raise TcpAuthenticationError("Authentication previously rejected; recreate client")
        if self._pin != pin:
            await self._close()
            await asyncio.sleep(self._pin_switch_delay)
            self._pin = pin
        if self._writer is None:
            initial = await self._connect()
            if partition not in initial.partitions:
                self._auth_rejected = True
                raise TcpAuthenticationError("Configured PIN cannot access partition")

    async def _transaction(self, operation, timeout=None, *, priority=False, partition=None):
        async with self._gate.hold(priority=priority):
            try:
                if self._partition_pins and partition is not None:
                    await asyncio.wait_for(self._ensure_partition_pin(partition), self.timeout + self._pin_switch_delay)
                return await asyncio.wait_for(operation(), self.timeout if timeout is None else timeout)
            except BaseException:
                await self._close()
                raise

    async def connect(self) -> PanelStatus:
        return await self._transaction(self._connect)

    @staticmethod
    def _validate_partition(partition: int):
        if type(partition) is not int or not 1 <= partition <= 8:
            raise ValueError("Partition must be an integer from 1 to 8")

    async def status(self, partition: int | None = None) -> PanelStatus:
        if partition is not None:
            self._validate_partition(partition)

        async def request():
            await self._send("status" if partition is None else f"partition={partition}")
            result = await self._status()
            if partition is not None and result.partition != partition:
                raise TcpProtocolError("Panel returned wrong partition")
            return result

        return await self._transaction(request, self.status_timeout, partition=partition)

    async def zone_names(self, partition: int) -> dict[int, str]:
        self._validate_partition(partition)

        async def request():
            await self._send(f"zones={partition}")
            return parse_zone_names(await self._frame("#ZonesStart#", "#ZonesEnd#"))

        return await self._transaction(request, partition=partition)

    async def history(self, partition: int, kind: str, *, start: int = 1,
                      day: date | None = None) -> HistoryPage:
        """Read one history page, never auto-fetch further pages."""
        self._validate_partition(partition)
        if kind not in ("events", "actions"):
            raise ValueError("Invalid history kind")
        if type(start) is not int or not 1 <= start <= 100000:
            raise ValueError("Invalid history start index")
        if day is not None and (type(day) is not date or start != 1):
            raise ValueError("Date queries cannot include a start index")
        prefix = kind.capitalize()
        command = (f"{kind}={partition},{day:%d-%m-%Y}" if day is not None
                   else f"{'event' if kind == 'events' else 'action'}_from={partition},{start}")

        async def request():
            await self._send(command)
            lines = []
            for _ in range(512):
                line = await self._nonblank_line()
                if not lines and line not in (f"#{prefix}Start#", f"#{prefix}Continue#"):
                    raise TcpProtocolError("Unexpected history start")
                lines.append(line)
                if line in (f"#{prefix}End#", f"#{prefix}More#"):
                    return parse_history(lines, kind)
            raise TcpProtocolError("History response exceeds line limit")

        return await self._transaction(request, self.status_timeout, partition=partition)

    async def unique(self) -> str:
        async def request():
            await self._send("unique")
            line = await self._nonblank_line()
            if not line.startswith("UNIQUE=") or not line[7:].strip():
                # Report only known protocol field names, never arbitrary payloads.
                field = line.split("=", 1)[0].strip()
                known = {"PARMASK", "PART", "MASK", "ZONES", "BYPASS", "PGMMASK",
                         "PGM", "TEMPMSK", "TEMP", "THERMSK", "THERM", "ALARM", "UNIQUE"}
                kind = field if field in known else "unrecognized line"
                raise TcpProtocolError(f"Invalid identifier response ({kind})")
            return line[7:].strip()

        return await self._transaction(request)

    async def _control(self, partition, command, verified, *, zone=None):
        """Send at most once, then independently read and verify state.

        Selection and verification share the same transaction lock as polling.
        Do not reconnect or replay automatically after an uncertain outcome.
        """
        self._validate_partition(partition)
        sent = False

        async def request():
            nonlocal sent
            await self._send(f"partition={partition}")
            before = await self._status()
            if before.partition != partition:
                raise TcpProtocolError("Panel returned wrong partition")
            if zone is not None and not any(z.number == zone for z in before.zones):
                raise ValueError("Zone is not configured in this partition")
            if verified(before):
                return before
            sent = True
            await self._send(command)
            reply = await self._status()
            if partition not in reply.partitions:
                raise TcpProtocolError("Command response missing partition")
            await self._send(f"partition={partition}")
            after = await self._status()
            if after.partition != partition or not verified(after):
                raise TcpCommandUncertain("Requested state not verified")
            return after

        try:
            return await self._transaction(request, self.command_timeout, priority=True, partition=partition)
        except (TcpAuthenticationError, TcpCommandRejected, TcpBusyError):
            raise
        except (TcpProtocolError, OSError, TimeoutError) as exc:
            if sent:
                raise TcpCommandUncertain("Command outcome unknown; refresh before retry") from exc
            raise

    async def set_alarm_state(self, partition: int, state: str) -> PanelStatus:
        """Request an explicit partition state; never arm all partitions."""
        commands = {"armed_away": "arm", "armed_home": "home", "disarmed": "disarm"}
        if state not in commands:
            raise ValueError("Unsupported alarm state")
        self._validate_partition(partition)
        return await self._control(
            partition, f"{commands[state]}={partition}",
            lambda status: status.partition_states.get(partition) == state,
        )

    async def set_zone_bypass(self, partition: int, zone: int, bypassed: bool) -> PanelStatus:
        """Set one configured zone bypass using the selected partition."""
        if type(zone) is not int or not 1 <= zone <= 80 or type(bypassed) is not bool:
            raise ValueError("Invalid zone or bypass state")
        self._validate_partition(partition)
        command = "bypass_on" if bypassed else "bypass_off"
        return await self._control(
            partition, f"{command}={zone}",
            lambda status: any(z.number == zone and z.bypassed == bypassed for z in status.zones),
            zone=zone,
        )
