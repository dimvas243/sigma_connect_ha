#!/usr/bin/env python3
"""Read-only S-Mobile Cloud connectivity experiment (isolated from HA)."""
import argparse
import asyncio
from getpass import getpass
import json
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
    if type(value) is int:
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


async def run(email, password, duration):
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
        print("Stage 1: HTTPS account login", flush=True)
        login = await request(session, "POST", "/user/login/",
                              body={"email": email, "password": password, "e": "1"})
        token = login.get("token")
        if not isinstance(token, str) or not token:
            raise ProbeError("Login response has no token")
        print("Login accepted (token redacted)", flush=True)
        print("Stage 2: authenticated user snapshot", flush=True)
        info = await request(session, "GET", "/user/userInfo", token=token)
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
            print(f"Panel {index}: " + json.dumps(sections(system.get("sections"))), flush=True)
        print(f"Discovered {len(systems)} panel(s)", flush=True)
        sio = socketio.AsyncClient(http_session=session, reconnection=False,
                                   logger=False, engineio_logger=False)
        stopped = asyncio.Event()

        @sio.event
        async def connect():
            print("Socket.IO connected", flush=True)

        @sio.event
        async def disconnect():
            print("Socket.IO disconnected", flush=True)
            stopped.set()

        @sio.on("change")
        async def change(data):
            if not isinstance(data, dict):
                return
            index = known.get(str(data.get("serial_number")))
            changes = data.get("changes")
            if index is None or not isinstance(changes, dict):
                return
            print(f"Panel {index} change: " + json.dumps(sections(changes.get("sections"))), flush=True)

        @sio.on("changestructure")
        async def structure(*args):
            print("Panel structure changed; rerun for a fresh snapshot", flush=True)

        print("Stage 3: Socket.IO / Engine.IO 3 connection", flush=True)
        try:
            await asyncio.wait_for(sio.connect(BASE + "?" + urlencode({"token": token})), 15)
            # Legacy python-socketio may return before the namespace connects.
            print(f"Listening for up to {duration:g} seconds", flush=True)
            try:
                await asyncio.wait_for(stopped.wait(), duration)
            except asyncio.TimeoutError:
                pass
        finally:
            if sio.connected:
                await sio.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=float, default=120)
    args = parser.parse_args()
    if not 0 < args.duration <= 3600:
        parser.error("duration must be between 0 and 3600 seconds")
    try:
        asyncio.run(run(input("Sigma Cloud email: ").strip(),
                        getpass("Sigma Cloud password: "), args.duration))
    except KeyboardInterrupt:
        print("Stopped")
    except ProbeError as exc:
        print(str(exc))
        return 1
    except Exception as exc:
        # Socket/HTTP exceptions may contain a token-bearing URL.
        print(f"Probe failed: {type(exc).__name__} (details redacted)")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
