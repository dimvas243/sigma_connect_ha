#!/usr/bin/env python3
"""Read-only S-Mobile Cloud connectivity experiment (isolated from HA)."""
import argparse
import asyncio
from cloud_credentials import add_credentials_argument, read_credentials, CredentialError
from importlib.metadata import version, PackageNotFoundError
import json
from collections import Counter
from datetime import datetime
from time import monotonic
import re
from urllib.parse import urlencode

import aiohttp
import socketio

BASE = "https://cloud.sigmasec.eu:3001"


class ProbeError(Exception):
    pass


async def request(session, method, path, *, token=None, body=None):
    headers = {"Authorization": "Bearer " + token} if token else {}
    async with session.request(method, BASE + path, headers=headers,
                               json=body, allow_redirects=False) as response:
        if not 200 <= response.status < 300:
            raise ProbeError(f"{path}: HTTP {response.status}")
        value = await response.json()
        if not isinstance(value, dict) or value.get("error"):
            raise ProbeError(f"{path}: unexpected or rejected response")
        return value


def scalar(value):
    # Only protocol identifiers and numeric state codes, never free text.
    if type(value) in (int, bool):
        return value
    if isinstance(value, str) and len(value) <= 12 and value.isascii() and value.isdecimal():
        return value
    return None


def sections(value):
    result = []
    for section in value if isinstance(value, list) else []:
        if not isinstance(section, dict):
            continue
        row = {k: scalar(section[k]) for k in ("id", "state", "alarm", "alarmZone",
               "readyperimarm", "readyfullarm") if k in section}
        zones = section.get("zones")
        if isinstance(zones, list):
            row["zones"] = [{k: scalar(z[k]) for k in ("id", "state", "bypass") if k in z}
                            for z in zones if isinstance(z, dict)]
        result.append(row)
    return result


# Schema discovery never prints arbitrary string values or dynamic identifiers.
FIELD = re.compile(r"[A-Za-z_][A-Za-z_0-9-]{0,39}\Z")
SENSITIVE = re.compile(r"token|pass|secret|credential|serial|email|phone|address|username|cookie|session|api.?key|imei|uuid|macaddr|pin|notification.?key|name|location", re.I)
CANDIDATE = re.compile(r"power|battery|batt|voltage|mains|(^|_)ac($|_)|online|offline|connect|firmware|version|fault|trouble|(^|_)model($|_)", re.I)


def safe_key(key):
    return key if isinstance(key, str) and FIELD.fullmatch(key) else "<dynamic-key>"


def discover(value, path="$", found=None, depth=0):
    """Collect paths and types from every array member; only safe candidate values."""
    if found is None:
        found = {}
    if depth > 16:
        return found
    kind = type(value).__name__
    found.setdefault(path, set()).add(kind)
    if isinstance(value, dict):
        for key, child in value.items():
            label = safe_key(key)
            child_path = f"{path}.{label}"
            if label == "<dynamic-key>" or (label != "bypass" and SENSITIVE.search(label)):
                found.setdefault(child_path, set()).add("redacted")
                continue
            if CANDIDATE.search(label):
                # Booleans and short numeric codes/voltages only; no free text.
                if type(child) is bool or (type(child) in (int, float) and abs(child) <= 1000):
                    found.setdefault(child_path, set()).add(f"value={child}")
                elif isinstance(child, str) and re.fullmatch(r"[0-9]{1,3}(?:[.,][0-9]{1,3}){0,3}", child):
                    found.setdefault(child_path, set()).add(f"value={child}")
            discover(child, child_path, found, depth + 1)
    elif isinstance(value, list):
        for item in value:
            discover(item, path + "[]", found, depth + 1)
    return found


def log(message):
    print(f"{datetime.now().astimezone().isoformat(timespec='milliseconds')} {message}", flush=True)


class Discovery:
    def __init__(self):
        self.seen = {}

    def inspect(self, source, value):
        known = self.seen.setdefault(source, {})
        for path, types in sorted(discover(value).items()):
            new = types - known.setdefault(path, set())
            if new:
                log(f"FIELD {source} {path}: {', '.join(sorted(new))}")
                known[path].update(new)


class ObservedClient(socketio.AsyncClient):
    """Observe every application EVENT packet using the pinned 4.6.1 API.

    Wildcard handlers are not assumed to be available on this legacy version.
    Forward packets unchanged to the original dispatch/acknowledgement logic.
    """
    def __init__(self, observer, **kwargs):
        super().__init__(**kwargs)
        self.observer = observer

    async def _handle_event(self, namespace, id, data):
        if isinstance(data, list) and data and isinstance(data[0], str):
            self.observer(data[0], data[1:])
        return await super()._handle_event(namespace, id, data)


async def run(email, password, duration):
    discovery = Discovery()
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
        log("Stage 1: HTTPS account login")
        login = await request(session, "POST", "/user/login/",
                              body={"email": email, "password": password, "e": "1"})
        token = login.get("token")
        if not isinstance(token, str) or not token:
            raise ProbeError("Login response has no token")
        log("Login accepted (token redacted)")
        discovery.inspect("login", login)
        log("Stage 2: authenticated user snapshot")
        info = await request(session, "GET", "/user/userInfo", token=token)
        discovery.inspect("userInfo", info)
        systems = info.get("systems")
        if not isinstance(systems, list):
            raise ProbeError("User snapshot has no systems list")
        known = {}
        for index, system in enumerate(systems, 1):
            if not isinstance(system, dict):
                continue
            serial = system.get("serial_number")
            if isinstance(serial, (str, int)):
                known[str(serial)] = index
            log(f"Panel {index}: " + json.dumps(sections(system.get("sections"))))
        log(f"Discovered {len(systems)} panel(s)")
        counts = Counter()
        connected = asyncio.Event()
        stopped = asyncio.Event()
        connected_at = None
        disconnected_at = None
        ending = False
        outcome = "connection failed"

        def observe(event, args):
            label = safe_key(event)
            if SENSITIVE.search(label):
                label = "<redacted-event>"
            counts[label] += 1
            log(f"EVENT {label} #{counts[label]}")
            discovery.inspect("event:" + label, args)

        sio = ObservedClient(observe, http_session=session, reconnection=False,
                             logger=False, engineio_logger=False)

        @sio.event
        async def connect():
            nonlocal connected_at
            connected_at = monotonic()
            log("Socket.IO connected")
            connected.set()

        @sio.event
        async def disconnect():
            nonlocal disconnected_at
            disconnected_at = monotonic()
            log("Socket.IO disconnected (" + ("requested" if ending else "unexpected") + ")")
            stopped.set()

        @sio.on("change")
        async def change(data):
            if not isinstance(data, dict):
                return
            index = known.get(str(data.get("serial_number")))
            changes = data.get("changes")
            if index is None or not isinstance(changes, dict):
                log("Change for unknown panel or unexpected payload")
                return
            log(f"Panel {index} change: " + json.dumps(sections(changes.get("sections"))))

        @sio.on("changestructure")
        async def structure(*args):
            log("Panel structure changed; rerun for a fresh snapshot")

        log("Stage 3: Socket.IO / Engine.IO 3 connection")
        try:
            await asyncio.wait_for(sio.connect(BASE + "?" + urlencode({"token": token})), 15)
            await asyncio.wait_for(connected.wait(), 15)
            log(f"Listening for up to {duration:g} seconds")
            try:
                await asyncio.wait_for(stopped.wait(), duration)
                outcome = "unexpected disconnect"
                raise ProbeError(outcome)
            except asyncio.TimeoutError:
                outcome = "completed normally"
        except asyncio.CancelledError:
            outcome = "interrupted"
            raise
        finally:
            ending = True
            try:
                if sio.connected or sio.eio.state != "disconnected":
                    await asyncio.wait_for(sio.disconnect(), 5)
            except Exception:
                log("Socket cleanup failed (details redacted)")
            finally:
                elapsed = 0 if connected_at is None else (disconnected_at or monotonic()) - connected_at
                log(f"SUMMARY: {outcome}; connected_seconds={max(0, elapsed):.3f}; "
                    f"application_events={sum(counts.values())}; event_types={dict(counts)}")


def check_dependencies():
    for package, expected in (("python-socketio", "4.6.1"), ("python-engineio", "3.14.2")):
        try:
            actual = version(package)
        except PackageNotFoundError:
            actual = "not installed"
        if actual != expected:
            raise ProbeError(f"Incompatible {package}: {actual}; expected {expected}. "
                             "Install scripts/requirements-cloud.txt in .venv-cloud")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_credentials_argument(parser)
    parser.add_argument("--duration", type=float, default=120)
    args = parser.parse_args()
    if not 0 < args.duration <= 3600:
        parser.error("duration must be between 0 and 3600 seconds")
    try:
        check_dependencies()
        email, password = read_credentials(args.credentials)
        asyncio.run(run(email, password, args.duration))
    except KeyboardInterrupt:
        print("Stopped")
    except (ProbeError, CredentialError) as exc:
        print(str(exc))
        return 1
    except Exception as exc:
        # Socket/HTTP exceptions may contain a token-bearing URL.
        print(f"Probe failed: {type(exc).__name__} (details redacted)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
