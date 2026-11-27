"""Experimental read-only IXION application protocol (TCP port 5052).

Framing has been observed on AEOLUS firmware 10.3. Other firmware and
alarm-triggered response layouts require validation before integration.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
import re


class TcpProtocolError(Exception):
    """Unexpected or incomplete panel response."""


class TcpBusyError(TcpProtocolError):
    """Panel is occupied by another client."""


class TcpAuthenticationError(TcpProtocolError):
    """Panel rejected authentication."""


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


class SigmaTcpClient:
    """Serialized, persistent async read-only session.

    No automatic authentication retries. The caller owns reconnect policy.
    After any interrupted transaction the connection is discarded.
    """

    def __init__(self, host: str, pin: str, port: int = 5052, timeout: float = 10):
        if not pin or not pin.isascii() or not pin.isdigit():
            raise ValueError("PIN must contain ASCII digits")
        if timeout <= 0:
            raise ValueError("Timeout must be positive")
        self.host, self.port, self.timeout = host, port, timeout
        self._pin = pin
        self._reader = None
        self._writer = None
        self._lock = asyncio.Lock()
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
        async with self._lock:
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
                raise TcpAuthenticationError("Panel rejected access")
            if "busy" in reason:
                raise TcpBusyError("Panel busy")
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

    async def _transaction(self, operation):
        async with self._lock:
            try:
                return await asyncio.wait_for(operation(), self.timeout)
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

        return await self._transaction(request)

    async def zone_names(self, partition: int) -> dict[int, str]:
        self._validate_partition(partition)

        async def request():
            await self._send(f"zones={partition}")
            return parse_zone_names(await self._frame("#ZonesStart#", "#ZonesEnd#"))

        return await self._transaction(request)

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
