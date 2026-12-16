#!/usr/bin/env python3
"""Read-only Sigma Cloud history experiment. No panel commands."""
import argparse
import asyncio
from collections import Counter
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo
from cloud_credentials import add_credentials_argument, read_credentials, CredentialError
import re
import json
from time import monotonic

import aiohttp

from test_sigma_cloud import BASE, request, ProbeError, Discovery, log, scalar

ICONS = {
    17: "PIR tamper", 18: "PIR tamper recovery",
    24: "Siren fault", 25: "Siren recovery",
    26: "Peripheral fault", 27: "Peripheral recovery",
    28: "Telephone fault", 29: "Telephone recovery",
    55: "Security connection error",
    63: "Receiver tamper", 64: "Receiver tamper recovery",
    65: "Wireless peripheral alarm", 66: "Wireless peripheral recovery",
    69: "Receiver warning", 70: "Receiver OK",
    71: "Wireless peripheral fault", 72: "Wireless peripheral recovery",
    31: "Mains power failure", 32: "Mains power restored",
    33: "Low battery", 34: "Battery restored",
    35: "Electrical board fault", 36: "Electrical board recovery",
    37: "Successful periodic communication test",
    58: "GPRS connection problem", 59: "LAN connection problem",
    60: "GPRS connection restored", 61: "LAN connection restored",
    67: "Wireless peripheral low battery", 68: "Wireless peripheral battery restored",
    75: "Battery test failure", 76: "Battery test success",
}


def date_payload(day, zone):
    """Experimental app-style calendar range, local midnight as UTC ISO."""
    if not day:
        return 0
    stamp = datetime.combine(date.fromisoformat(day), time.min, ZoneInfo(zone))
    iso = stamp.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return [iso, iso]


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


async def check_online(session, token, serial, discovery):
    """Report transport acceptance, not inferred panel availability."""
    async with session.post(BASE + "/system/checkOnline",
                            headers={"Authorization": "Bearer " + token},
                            json={"serial_number": serial}, allow_redirects=False) as response:
        body = await response.read()
        log(f"checkOnline: HTTP {response.status}; content_type={response.content_type}; bytes={len(body)}")
        if not 200 <= response.status < 300:
            raise ProbeError(f"checkOnline HTTP {response.status}")
        if body.strip():
            try:
                value = json.loads(body)
            except (ValueError, UnicodeError):
                log("checkOnline returned non-JSON acknowledgement (body redacted)")
            else:
                discovery.inspect("checkOnline", value)
                if isinstance(value, dict) and value.get("error"):
                    raise ProbeError("checkOnline returned error")
        log("checkOnline request accepted; panel online state not established by this response")


def record_date(day):
    for fmt in ("%d/%m/%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(day, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def record_time(row):
    day, clock, _ = row
    try:
        return datetime.strptime(record_date(day) + " " + clock, "%Y-%m-%d %H:%M")
    except (ValueError, TypeError):
        return None


def new_records(rows, previous):
    """Multiset high-water mark, preserving multiple same-minute events.

    History has no verified record ID. Identical records are distinguishable
    only by their multiplicity; bounded to this diagnostic run.
    """
    counts = Counter(rows)
    added = list((counts - previous).elements())
    previous.update({row: count - previous[row] for row, count in counts.items()
                     if count > previous[row]})
    return added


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
        if isinstance(info.get("token"), str) and info["token"]:
            token = info["token"]
        log(f"Discovered {len(systems)} panel(s)")
        if args.panel and args.panel > len(systems):
            raise ProbeError("Requested panel not found")
        targets = []
        for index, system in enumerate(systems, 1):
            if args.panel and index != args.panel:
                continue
            if not isinstance(system, dict):
                continue
            serial = system.get("serial_number")
            if not isinstance(serial, (str, int)) or not serial:
                log(f"Panel {index}: missing identifier, skipped")
                failures += 1
                continue
            log(f"Panel {index}: status={scalar(system.get('status'))}; "
                f"lastDetect={safe_timestamp(system.get('lastDetect'))}")
            if args.check_online:
                try:
                    await check_online(session, token, serial, discovery)
                except (ProbeError, aiohttp.ClientError, TimeoutError) as exc:
                    log(f"Panel {index}: checkOnline failed: {type(exc).__name__}")
                    failures += 1
            for section in system.get("sections") or []:
                if not isinstance(section, dict):
                    continue
                section_id = scalar(section.get("id"))
                if section_id is None or type(section_id) is bool:
                    continue
                for kind in (("1", "2") if args.kind == "both" else
                             ("1",) if args.kind == "events" else ("2",)):
                    targets.append((index, serial, str(section_id), kind))
        if not targets:
            raise ProbeError("No accessible history targets")
        seen = {}
        sweeps = queries = new_count = 0
        started = monotonic()
        try:
            while True:
                sweep_start = monotonic()
                sweeps += 1
                for index, serial, section_id, kind in targets:
                    label = f"Panel {index} partition {section_id} history type {kind}"
                    key = (str(serial), section_id, kind)
                    queries += 1
                    try:
                        result = await request(session, "POST", "/system/sectionHistory",
                                               token=token, body={"type": kind, "serial_number": serial,
                                               "section_id": section_id, "date": date_payload(args.date, args.timezone)})
                        discovery.inspect("history:" + kind, result)
                        history = result.get("history")
                        if not isinstance(history, list):
                            raise ProbeError("Missing history array")
                        rows = list(history_records(history))
                        if history and not rows:
                            raise ProbeError("Nonempty history with unrecognized record layout")
                        if args.date:
                            dates = sorted({record_date(day) for day, _, _ in rows if record_date(day)})
                            matching = sum(record_date(day) == args.date for day, _, _ in rows)
                            log(f"{label}: server date filter requested={args.date}; "
                                f"matching={matching}/{len(rows)}; returned range={dates[0] if dates else '-'}"
                                f"..{dates[-1] if dates else '-'}")
                            if args.local_date_only:
                                rows = [row for row in rows if record_date(row[0]) == args.date]
                        baseline = key not in seen
                        added = new_records(rows, seen.setdefault(key, Counter()))
                        counts = Counter(icon for _, _, icon in rows)
                        log(f"{label}: {'baseline' if baseline else 'refresh'}; "
                            f"decoded={len(rows)}, new={len(added)}, icons={dict(sorted(counts.items()))}")
                        if not baseline:
                            new_count += len(added)
                        for day, clock, icon in added:
                            if args.all or icon in ICONS:
                                log(f"{label}: {'BASELINE' if baseline else 'NEW'} "
                                    f"{day} {clock} icon={icon} {ICONS.get(icon, 'unmapped')}")
                        if baseline and kind == "1":
                            power = [(record_time(row), row[2]) for row in rows if row[2] in (31, 32)]
                            power = [(stamp, icon) for stamp, icon in power if stamp is not None]
                            if power:
                                latest = max(stamp for stamp, _ in power)
                                codes = {icon for stamp, icon in power if stamp == latest}
                                state = ("restored" if codes == {32} else "failed" if codes == {31}
                                         else "ambiguous")
                                log(f"{label}: last recorded mains event={state} at {latest.isoformat()}; not live telemetry")
                            else:
                                log(f"{label}: last recorded mains event unknown")
                    except (ProbeError, aiohttp.ClientError, TimeoutError, ValueError) as exc:
                        log(f"{label}: query failed: {type(exc).__name__}"
                            + (f": {exc}" if isinstance(exc, ProbeError) else ""))
                        failures += 1
                    await asyncio.sleep(0.5)
                if not args.watch or monotonic() - started >= args.duration:
                    break
                await asyncio.sleep(min(max(0, args.watch - (monotonic() - sweep_start)),
                                        max(0, args.duration - (monotonic() - started))))
                if monotonic() - started >= args.duration:
                    break
        finally:
            log(f"SUMMARY: sweeps={sweeps}; queries={queries}; new_records={new_count}; failed_queries={failures}")

    return int(bool(failures))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_credentials_argument(parser)
    parser.add_argument("--panel", type=int, choices=range(1, 100), help="Snapshot panel index")
    parser.add_argument("--kind", choices=("events", "actions", "both"), default="both")
    parser.add_argument("--date", type=lambda s: date.fromisoformat(s).isoformat(),
                        help="Experimental date filter (YYYY-MM-DD); omit for app default date=0")
    parser.add_argument("--timezone", default="Europe/Athens", help="Calendar timezone for experimental date range")
    parser.add_argument("--all", action="store_true", help="Show all icon codes, not just diagnostic ones")
    parser.add_argument("--check-online", action="store_true", help="Request app connectivity check once per panel")
    parser.add_argument("--watch", type=int, default=0, help="Repeat history sweep every N seconds (minimum 60)")
    parser.add_argument("--duration", type=int, default=3600, help="Watch duration in seconds (maximum 86400)")
    parser.add_argument("--local-date-only", action="store_true", help="Filter returned records locally to --date")
    args = parser.parse_args()
    if args.watch != 0 and args.watch < 60:
        parser.error("--watch must be at least 60 seconds")
    if not 1 <= args.duration <= 86400:
        parser.error("--duration must be between 1 and 86400 seconds")
    if args.local_date_only and not args.date:
        parser.error("--local-date-only requires --date")
    try:
        return asyncio.run(run(args, *read_credentials(args.credentials)))
    except KeyboardInterrupt:
        log("Stopped")
        return 130
    except (ProbeError, CredentialError) as exc:
        log(str(exc))
        return 1
    except Exception as exc:
        log(f"Probe failed: {type(exc).__name__} (details redacted)")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
