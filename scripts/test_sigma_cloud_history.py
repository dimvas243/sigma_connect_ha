#!/usr/bin/env python3
"""Read-only Sigma Cloud history experiment. No panel commands."""
import argparse
import asyncio
from collections import Counter
from datetime import date
from getpass import getpass
import re

import aiohttp

from test_sigma_cloud import request, ProbeError, Discovery, log, scalar

ICONS = {
    31: "Mains power failure", 32: "Mains power restored",
    33: "Low battery", 34: "Battery restored",
    35: "Electrical board fault", 36: "Electrical board recovery",
    58: "GPRS connection problem", 59: "LAN connection problem",
    60: "GPRS connection restored", 61: "LAN connection restored",
    67: "Wireless peripheral low battery", 68: "Wireless peripheral battery restored",
    75: "Battery test failure", 76: "Battery test success",
}


def safe_timestamp(value):
    if isinstance(value, str) and len(value) <= 40 and re.fullmatch(
        r"[0-9TtZz :./+\-]+", value
    ):
        return value
    return "-"


def history_records(value, day="-"):
    """Support grouped event days and flat action records without guessing descriptions."""
    if isinstance(value, list):
        for item in value:
            yield from history_records(item, day)
    elif isinstance(value, dict):
        day = safe_timestamp(value.get("date")) if "date" in value else day
        if "icon" in value:
            icon = scalar(value["icon"])
            if icon is not None and type(icon) is not bool:
                yield day, safe_timestamp(value.get("timestampHour", value.get("timestamp"))), int(icon)
        for key in ("items", "history"):
            if key in value:
                yield from history_records(value[key], day)


async def run(args, email, password):
    discovery = Discovery()
    failures = 0
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20), trust_env=False) as session:
        login = await request(session, "POST", "/user/login/",
                              body={"email": email, "password": password, "e": "1"})
        token = login.get("token")
        if not isinstance(token, str) or not token:
            raise ProbeError("Login response has no token")
        log("Login accepted (token redacted)")
        info = await request(session, "GET", "/user/userInfo", token=token)
        systems = info.get("systems")
        if not isinstance(systems, list):
            raise ProbeError("Missing systems list")
        log(f"Discovered {len(systems)} panel(s)")
        if args.panel and args.panel > len(systems):
            raise ProbeError("Requested panel not found")
        for index, system in enumerate(systems, 1):
            if args.panel and index != args.panel:
                continue
            if not isinstance(system, dict):
                continue
            serial = system.get("serial_number")
            if not isinstance(serial, (str, int)):
                log(f"Panel {index}: missing identifier, skipped")
                failures += 1
                continue
            log(f"Panel {index}: status={scalar(system.get('status'))}; "
                f"lastDetect={safe_timestamp(system.get('lastDetect'))}")
            if args.check_online:
                try:
                    online = await request(session, "POST", "/system/checkOnline",
                                           token=token, body={"serial_number": serial})
                    discovery.inspect("checkOnline", online)
                    log(f"Panel {index}: checkOnline accepted")
                except ProbeError as exc:
                    log(f"Panel {index}: checkOnline: {exc}")
                    failures += 1
            for section in system.get("sections") or []:
                if not isinstance(section, dict):
                    continue
                section_id = scalar(section.get("id"))
                if section_id is None or type(section_id) is bool:
                    continue
                for kind in (("1", "2") if args.kind == "both" else
                             ("1",) if args.kind == "events" else ("2",)):
                    label = f"Panel {index} partition {section_id} history type {kind}"
                    try:
                        result = await request(session, "POST", "/system/sectionHistory",
                                               token=token, body={"type": kind, "serial_number": serial,
                                               "section_id": str(section_id), "date": args.date or 0})
                        discovery.inspect("history:" + kind, result)
                        history = result.get("history")
                        if not isinstance(history, list):
                            raise ProbeError("Missing history array")
                        rows = list(history_records(history))
                        counts = Counter(icon for _, _, icon in rows)
                        log(f"{label}: groups/rows={len(history)}, decoded={len(rows)}, icons={dict(sorted(counts.items()))}")
                        if history and not rows:
                            log("Nonempty history with unrecognized record layout; inspect FIELD output")
                            failures += 1
                        for day, clock, icon in rows:
                            if args.all or icon in ICONS:
                                log(f"{label}: {day} {clock} icon={icon} {ICONS.get(icon, 'unmapped')}")
                    except ProbeError as exc:
                        log(f"{label}: {exc}")
                        failures += 1
                    await asyncio.sleep(0.5)
        log(f"SUMMARY: failed_queries={failures}")
    return int(bool(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", type=int, choices=range(1, 100), help="Snapshot panel index")
    parser.add_argument("--kind", choices=("events", "actions", "both"), default="both")
    parser.add_argument("--date", type=lambda s: date.fromisoformat(s).isoformat(),
                        help="Experimental date filter (YYYY-MM-DD); omit for app default date=0")
    parser.add_argument("--all", action="store_true", help="Show all icon codes, not just diagnostic ones")
    parser.add_argument("--check-online", action="store_true", help="Request app connectivity check once per panel")
    args = parser.parse_args()
    try:
        return asyncio.run(run(args, input("Sigma Cloud email: ").strip(),
                               getpass("Sigma Cloud password: ")))
    except KeyboardInterrupt:
        log("Stopped")
        return 130
    except ProbeError as exc:
        log(str(exc))
        return 1
    except Exception as exc:
        log(f"Probe failed: {type(exc).__name__} (details redacted)")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
