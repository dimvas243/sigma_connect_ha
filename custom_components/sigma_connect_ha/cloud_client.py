"""Experimental asynchronous Sigma Cloud transport, independent of HA."""
import asyncio
from collections import Counter
from datetime import datetime
from time import monotonic
from urllib.parse import urlencode

import aiohttp
import socketio

from .cloud_state import CloudState, StateError

BASE = "https://cloud.sigmasec.eu:3001"
EVENT_CODES = {31: "Mains failure", 32: "Mains restored", 33: "Low battery",
               34: "Battery restored", 37: "Successful periodic communication test",
               59: "LAN failure", 61: "LAN restored"}


class CloudError(Exception):
    pass


class AuthError(CloudError):
    pass


class CloudClient:
    """Single runner, bounded reconnects, snapshot plus buffered push updates.

    No commands, no mobile notification registration. Callback receives the
    client, not credentials or raw payloads. Treat state as unavailable when
    disconnected. Server ordering across HTTP and socket is not guaranteed.
    """
    def __init__(self, email, password, callback=lambda client: None,
                 metadata_interval=30, history_interval=60):
        if metadata_interval < 15 or history_interval < 60:
            raise ValueError("Intervals too short")
        self.email = email
        self.password = password
        self.callback = callback
        self.metadata_interval = metadata_interval
        self.history_interval = history_interval
        self.state = CloudState()
        self.stats = Counter()
        self.history = {}
        self.history_fresh = {}
        self.last_error = None
        self._running = False
        self._token = None

    async def _request(self, session, method, path, body=None):
        headers = {"Authorization": "Bearer " + self._token} if self._token else {}
        async with session.request(method, BASE + path, headers=headers,
                                   json=body, allow_redirects=False) as response:
            if response.status in (401, 403):
                raise AuthError(f"{path}: HTTP {response.status}")
            if not 200 <= response.status < 300:
                raise CloudError(f"{path}: HTTP {response.status}")
            try:
                value = await response.json()
            except (ValueError, aiohttp.ContentTypeError):
                raise CloudError(f"{path}: invalid JSON") from None
            if not isinstance(value, dict) or value.get("error"):
                raise CloudError(f"{path}: rejected response")
            return value

    async def _snapshot(self, session):
        value = await self._request(session, "GET", "/user/userInfo")
        systems = value.get("systems")
        if not isinstance(systems, list):
            raise CloudError("Missing systems")
        return systems

    async def _history(self, session):
        for serial, panel in self.state.snapshot().items():
            for section in panel["sections"]:
                key = (serial, section)
                try:
                    value = await self._request(session, "POST", "/system/sectionHistory",
                        {"type": "1", "serial_number": panel["serial_number"],
                         "section_id": section, "date": 0})
                    rows = parse_history(value.get("history"))
                    old = self.history.get(key)
                    self.history[key] = rows
                    self.history_fresh[key] = monotonic()
                    self.stats["history_requests"] += 1
                    if old is not None:
                        self.stats["new_history_records"] += sum((rows - old).values())
                except AuthError:
                    raise
                except (CloudError, aiohttp.ClientError, TimeoutError, ValueError):
                    self.history_fresh.pop(key, None)
                    self.stats["history_failures"] += 1
                await asyncio.sleep(.5)

    async def _connection(self, session):
        self._token = None
        login = await self._request(session, "POST", "/user/login/",
                                    {"email": self.email, "password": self.password, "e": "1"})
        token = login.get("token")
        if not isinstance(token, str) or not token:
            raise AuthError("Login rejected")
        self._token = token
        sio = socketio.AsyncClient(http_session=session, reconnection=False,
                                   logger=False, engineio_logger=False)
        stopped = asyncio.Event()
        ready = asyncio.Event()
        pending = []
        buffering = True
        invalid = False

        @sio.event
        async def connect():
            ready.set()

        @sio.event
        async def disconnect():
            self.state.connected = False
            stopped.set()

        @sio.on("changestructure")
        async def structure(*args):
            nonlocal invalid
            invalid = True
            self.state.connected = False
            stopped.set()

        @sio.on("change")
        async def change(data):
            nonlocal invalid
            self.stats["push_messages"] += 1
            if buffering:
                if len(pending) >= 4096:
                    invalid = True
                    stopped.set()
                else:
                    pending.append(data)
                return
            try:
                if self.state.apply(data):
                    self.stats["state_changes"] += 1
                    self.callback(self)
            except StateError:
                invalid = True
                self.state.connected = False
                stopped.set()

        try:
            await asyncio.wait_for(sio.connect(BASE + "?" + urlencode({"token": token})), 15)
            await asyncio.wait_for(ready.wait(), 15)
            # Subscribe first to avoid losing updates during the snapshot.
            self.state.replace(await self._snapshot(session))
            for data in pending:
                self.state.apply(data)
            pending.clear()
            buffering = False
            if invalid or stopped.is_set():
                raise CloudError("Connection invalid during snapshot")
            self.state.connected = True
            self.stats["connections"] += 1
            self.last_error = None
            self.callback(self)
            next_metadata = monotonic() + self.metadata_interval
            next_history = monotonic()
            while not stopped.is_set():
                now = monotonic()
                if now >= next_metadata:
                    self.state.update_metadata(await self._snapshot(session))
                    self.stats["metadata_requests"] += 1
                    next_metadata = monotonic() + self.metadata_interval
                    self.callback(self)
                if stopped.is_set():
                    break
                if now >= next_history:
                    await self._history(session)
                    next_history = monotonic() + self.history_interval
                    self.callback(self)
                try:
                    await asyncio.wait_for(stopped.wait(), 1)
                except asyncio.TimeoutError:
                    pass
            raise CloudError("Socket disconnected or structure changed")
        finally:
            self.state.connected = False
            self.history_fresh.clear()
            try:
                if sio.connected or sio.eio.state != "disconnected":
                    await asyncio.wait_for(sio.disconnect(), 5)
            except Exception:
                self.stats["cleanup_failures"] += 1
            self.callback(self)

    async def run(self):
        if self._running:
            raise RuntimeError("Cloud client already running")
        self._running = True
        delay = 5
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                             trust_env=False) as session:
                while True:
                    began = monotonic()
                    try:
                        await self._connection(session)
                    except AuthError:
                        # Explicit authorization failures stop rather than hammering login.
                        self.last_error = "Authorization failed"
                        self.callback(self)
                        raise
                    except (CloudError, StateError, aiohttp.ClientError,
                            socketio.exceptions.ConnectionError, TimeoutError):
                        self.stats["failures"] += 1
                        self.last_error = "Connection or synchronization failed"
                        if monotonic() - began >= 120:
                            delay = 5
                        self.stats["retries"] += 1
                        self.callback(self)
                        await asyncio.sleep(delay)
                        delay = min(delay * 2, 120)
        finally:
            self._token = None
            self.state.connected = False
            self._running = False


def parse_history(groups):
    if not isinstance(groups, list):
        raise CloudError("Invalid history")
    rows = Counter()
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("items"), list):
            raise CloudError("Invalid history group")
        for item in group["items"]:
            try:
                stamp = datetime.strptime(group["date"] + " " + item["timestampHour"],
                                          "%d/%m/%Y %H:%M")
                icon = int(item["icon"])
            except (KeyError, TypeError, ValueError):
                raise CloudError("Invalid history record") from None
            rows[(stamp, icon)] += 1
    return rows


def last_mains_event(rows):
    power = [(stamp, icon) for stamp, icon in rows if icon in (31, 32)]
    if not power:
        return None
    latest = max(stamp for stamp, _ in power)
    codes = {icon for stamp, icon in power if stamp == latest}
    return (latest, "restored" if codes == {32} else "failed" if codes == {31}
            else "ambiguous")
