"""Experimental asynchronous Sigma Cloud transport, independent of HA."""
import asyncio
from collections import Counter
from datetime import datetime
from time import monotonic
from urllib.parse import urlencode

import aiohttp
import socketio
from engineio import client as engineio_registry

from .cloud_state import CloudState, StateError, registration_status
from .cloud_diagnostics import DiagnosticHistory
from .cloud_commands import Command, CommandError, CommandUncertain, CommandResult

BASE = "https://cloud.sigmasec.eu:3001"
# Labels based on APK icon names; not verified server-side descriptions.
EVENT_CODES = {
    17: "PIR tamper", 18: "PIR tamper recovery",
    24: "Siren fault", 25: "Siren recovery",
    26: "Peripheral fault", 27: "Peripheral recovery",
    28: "Telephone fault", 29: "Telephone recovery",
    31: "Mains failure", 32: "Mains restored",
    33: "Low battery", 34: "Battery restored",
    35: "Electrical board fault", 36: "Electrical board recovery",
    37: "Successful periodic communication test",
    55: "Security connection error",
    58: "GPRS fault", 59: "LAN fault",
    60: "GPRS restored", 61: "LAN restored",
    63: "Receiver tamper", 64: "Receiver tamper recovery",
    65: "Wireless peripheral alarm", 66: "Wireless peripheral recovery",
    67: "Wireless peripheral low battery", 68: "Wireless battery recovery",
    69: "Receiver warning", 70: "Receiver OK",
    71: "Wireless peripheral fault", 72: "Wireless peripheral recovery",
    75: "Battery test failure", 76: "Battery test success",
}


class CloudError(Exception):
    pass


class AuthError(CloudError):
    pass


class SessionExpired(AuthError):
    pass


def classify_response(status, value, authenticated):
    code = str(value.get("error")) if isinstance(value, dict) else ""
    if code in ("401101", "401102", "401103"):
        raise AuthError("Account authorization rejected: " + code)
    if code in ("400112", "401100"):
        if authenticated:
            raise SessionExpired("Session rejected: " + code)
        raise AuthError("Login rejected: " + code)
    if status in (401, 403):
        raise AuthError("Authorization rejected")
    if not 200 <= status < 300:
        raise CloudError(f"HTTP {status}")
    if not isinstance(value, dict) or value.get("error"):
        raise CloudError("Invalid or rejected response")
    return value


async def close_socket(sio, session, graceful):
    """Retire one legacy socket and its owned HTTP session.

    Engine.IO 3.14.2 closes even externally supplied sessions in _reset.
    Its ping loop can swallow cancellation while connected, so change state
    before cancelling. Never reuse this session for the next attempt.
    """
    engine = sio.eio
    error = None
    if graceful and (sio.connected or engine.state == "connected"):
        try:
            await asyncio.wait_for(sio.disconnect(), 3)
        except Exception as exc:
            error = type(exc).__name__
    engine.state = "disconnecting"
    sio.connected = False
    tasks = {getattr(engine, name, None) for name in
             ("read_loop_task", "write_loop_task", "ping_loop_task")}
    tasks.discard(None)
    tasks.discard(asyncio.current_task())
    if engine.ping_loop_event:
        engine.ping_loop_event.set()
    for task in tasks:
        if not task.done():
            task.cancel()
    # Closing the connector aborts in-flight websocket and polling I/O.
    await session.close()
    if tasks:
        _, pending = await asyncio.wait(tasks, timeout=3)
        for task in tasks - pending:
            if not task.cancelled():
                task.exception()
        if pending:
            error = "BackgroundTasksPending"
            for task in pending:
                task.cancel()
    engine.state = "disconnected"
    try:
        engineio_registry.connected_clients.remove(engine)
    except ValueError:
        pass
    return error


class RetryBackoff:
    """Bounded retry schedule for consecutive connection failures."""
    delays = (5, 5, 10, 10, 15, 20, 30)

    def __init__(self):
        self.reset()

    def reset(self):
        self._index = 0

    def next_delay(self):
        delay = self.delays[self._index]
        self._index = min(self._index + 1, len(self.delays) - 1)
        return delay


class CloudClient:
    """Single runner, bounded reconnects, snapshot plus buffered push updates.

    Explicit commands only; no mobile notification registration. Callback receives the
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
        self.diagnostics = DiagnosticHistory()
        self.history_fresh = {}
        self.last_error = None
        self.stage = "idle"
        self.retry_in = None
        self._backoff = RetryBackoff()
        self.cleanup_error = None
        self._running = False
        self._token = None
        self._session = None
        self._command = None
        self._token_lock = asyncio.Lock()

    async def execute(self, command: Command, timeout=30):
        """Send once and require a matching fresh push from the same connection.

        Commands are deliberately not queued or replayed after reconnect.
        """
        if not isinstance(command, Command) or not 0 < timeout <= 120:
            raise CommandError("Invalid command or timeout")
        if self._command is not None:
            raise CommandError("Another cloud command is in progress")
        session = self._session
        if session is None or session.closed or not self._token:
            raise CommandError("Cloud session unavailable")
        if not command.validate(self.state):
            _, target = command.target(self.state)
            return CommandResult("already_satisfied", target["state" if command.zone is None else "bypass"])
        event = asyncio.Event()
        self._command = (command, event, session)
        submitted = False
        try:
            async with self._token_lock:
                if session is not self._session or session.closed or not self._token:
                    raise CommandError("Cloud session changed")
                if not command.validate(self.state):
                    _, target = command.target(self.state)
                    return CommandResult("already_satisfied", target["state" if command.zone is None else "bypass"])
                event.clear()
                submitted = True
                self.stats["commands_sent"] += 1
                await self._send_command(session, command)
            # A change may arrive before the HTTP response. Do not lose it.
            await asyncio.wait_for(event.wait(), timeout)
            if session is not self._session or not command.matches(self.state):
                raise CommandUncertain("Command confirmation lost; verify panel state")
            _, target = command.target(self.state)
            self.stats["commands_confirmed"] += 1
            return CommandResult("confirmed", target["state" if command.zone is None else "bypass"])
        except (CloudError, aiohttp.ClientError, TimeoutError, ValueError, CommandError) as exc:
            if submitted:
                self.stats["commands_uncertain"] += 1
                raise CommandUncertain("Command outcome uncertain; verify before retrying") from None
            raise
        except asyncio.CancelledError:
            if submitted:
                self.stats["commands_uncertain"] += 1
            raise
        finally:
            self._command = None

    async def _send_command(self, session, command):
        headers = {"Authorization": "Bearer " + self._token}
        async with session.request("POST", BASE + "/system/change",
                                   headers=headers, json=command.payload(),
                                   allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=15)) as response:
            body = await response.read()
            if not body.strip():
                if not 200 <= response.status < 300:
                    raise CloudError(f"HTTP {response.status}")
                return
            try:
                value = await response.json(content_type=None)
            except (ValueError, UnicodeError):
                raise CloudError("Unexpected command response") from None
            classify_response(response.status, value, True)

    def _observe_command(self, session, data):
        if self._command is not None:
            command, event, owner = self._command
            if owner is session and command.observes(data) and command.matches(self.state):
                event.set()

    def _retire_command_session(self, session):
        if self._session is session:
            self._session = None
        if self._command is not None and self._command[2] is session:
            self._command[1].set()

    async def _request(self, session, method, path, body=None):
        headers = {"Authorization": "Bearer " + self._token} if self._token else {}
        async with session.request(method, BASE + path, headers=headers,
                                   json=body, allow_redirects=False) as response:
            try:
                value = await response.json()
            except (ValueError, aiohttp.ContentTypeError):
                value = None
            return classify_response(response.status, value, bool(self._token))

    async def _snapshot(self, session):
        async with self._token_lock:
            return await self._snapshot_locked(session)

    async def _snapshot_locked(self, session):
        value = await self._request(session, "GET", "/user/userInfo")
        systems = value.get("systems")
        if not isinstance(systems, list):
            raise CloudError("Missing systems")
        token = value.get("token")
        if isinstance(token, str) and token and token != self._token:
            self._token = token
            self.stats["token_rotations"] += 1
        return systems

    async def _history(self, session):
        for serial, panel in self.state.snapshot().items():
            if registration_status(panel) != "registered":
                continue
            for section in panel["sections"]:
                key = (serial, section)
                try:
                    value = await self._request(session, "POST", "/system/sectionHistory",
                        {"type": "1", "serial_number": panel["serial_number"],
                         "section_id": section, "date": 0})
                    rows = parse_history(value.get("history"))
                    old = self.history.get(key)
                    self.history[key] = rows
                    self.diagnostics.ingest(serial, rows)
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
        self.stage = "login"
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
        retired = False
        healthy = False

        @sio.event
        async def connect():
            if not retired:
                ready.set()

        @sio.event
        async def disconnect():
            if not retired:
                self.state.connected = False
                self._retire_command_session(session)
                self.history_fresh.clear()
                stopped.set()
                self.callback(self)

        @sio.on("changestructure")
        async def structure(*args):
            nonlocal invalid
            if retired:
                return
            invalid = True
            self.state.connected = False
            self._retire_command_session(session)
            stopped.set()

        @sio.on("change")
        async def change(data):
            nonlocal invalid
            if retired or stopped.is_set():
                return
            self.stats["push_messages"] += 1
            if buffering:
                if len(pending) >= 4096:
                    invalid = True
                    stopped.set()
                else:
                    pending.append(data)
                return
            try:
                changed = self.state.apply(data)
                self._observe_command(session, data)
                if changed:
                    self.stats["state_changes"] += 1
                    self.callback(self)
            except StateError:
                invalid = True
                self.state.connected = False
                self._retire_command_session(session)
                stopped.set()

        try:
            self.stage = "socket_connect"
            await asyncio.wait_for(sio.connect(BASE + "?" + urlencode({"token": token})), 15)
            await asyncio.wait_for(ready.wait(), 15)
            # Subscribe first to avoid losing updates during the snapshot.
            self.stage = "snapshot"
            self.state.replace(await self._snapshot(session))
            for data in pending:
                self.state.apply(data)
            pending.clear()
            buffering = False
            if invalid or stopped.is_set():
                raise CloudError("Connection invalid during snapshot")
            self.diagnostics.retain_panels(self.state.snapshot())
            self.state.connected = True
            self._session = session
            self.stats["connections"] += 1
            self._backoff.reset()
            self.last_error = None
            self.retry_in = None
            self.stage = "connected"
            self.callback(self)
            next_metadata = monotonic() + self.metadata_interval
            next_history = monotonic()
            while not stopped.is_set():
                now = monotonic()
                if now >= next_metadata:
                    self.stage = "metadata"
                    self.state.update_metadata(await self._snapshot(session))
                    self.stage = "connected"
                    self.stats["metadata_requests"] += 1
                    next_metadata = monotonic() + self.metadata_interval
                    self.callback(self)
                if stopped.is_set():
                    break
                if now >= next_history:
                    self.stage = "history"
                    await self._history(session)
                    self.stage = "connected"
                    next_history = monotonic() + self.history_interval
                    self.callback(self)
                try:
                    await asyncio.wait_for(stopped.wait(), 1)
                except asyncio.TimeoutError:
                    pass
            self.stage = "socket_lost"
            raise CloudError("Socket disconnected or structure changed")
        except asyncio.CancelledError:
            healthy = self.state.connected and not stopped.is_set()
            raise
        finally:
            retired = True
            self._retire_command_session(session)
            self.state.connected = False
            self.history_fresh.clear()
            self.callback(self)
            self.cleanup_error = await close_socket(sio, session, graceful=healthy)
            if self.cleanup_error:
                self.stats["cleanup_failures"] += 1
                self.callback(self)
            else:
                self.stats["cleanups"] += 1

    async def run(self):
        if self._running:
            raise RuntimeError("Cloud client already running")
        self._running = True
        self._backoff.reset()
        session_retry_used = False
        try:
            while True:
                attempt_start = monotonic()
                self.cleanup_error = None
                self.retry_in = None
                try:
                    # Engine.IO 3 owns and closes its supplied HTTP session.
                    # Allocate a fresh session for every connection attempt.
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20),
                                                     trust_env=False) as session:
                        await self._connection(session)
                except SessionExpired:
                    # One reauthentication per five-minute stability window.
                    if monotonic() - attempt_start >= 300:
                        session_retry_used = False
                    if session_retry_used:
                        self.last_error = "Repeated session rejection; stopped"
                        self.callback(self)
                        raise
                    session_retry_used = True
                    self.stats["session_reauthentications"] += 1
                    self.last_error = "Session rejected; reauthenticating"
                    self.retry_in = 5
                    self.callback(self)
                    await asyncio.sleep(5)
                except AuthError:
                    self.last_error = f"{self.stage}: authorization failed"
                    self.callback(self)
                    raise
                except (CloudError, StateError, aiohttp.ClientError,
                        socketio.exceptions.ConnectionError, TimeoutError) as exc:
                    self.stats["failures"] += 1
                    self.last_error = f"{self.stage}: {type(exc).__name__}"
                    delay = self._backoff.next_delay()
                    self.stats["retries"] += 1
                    self.retry_in = delay
                    self.callback(self)
                    await asyncio.sleep(delay)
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

