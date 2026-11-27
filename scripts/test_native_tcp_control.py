#!/usr/bin/env python3
"""Manually validate one authorized native alarm operation."""
import argparse
import asyncio
from getpass import getpass

from test_native_tcp_live import tcp


async def run(args, pin):
    client = tcp.SigmaTcpClient(args.host, pin, args.port)
    try:
        initial = await client.connect()
        if args.partition not in initial.partitions:
            raise ValueError("Partition is not advertised")
        before = await client.status(args.partition)
        print(f"Before: P{args.partition} {before.partition_states[args.partition]}")
        if args.action in ("bypass", "unbypass"):
            zone = next((z for z in before.zones if z.number == args.zone), None)
            if zone is None:
                raise ValueError("Zone not configured in selected partition")
            print(f"Zone {zone.number}: bypass={zone.bypassed}")
        if input("Type CONFIRM to send the requested operation: ") != "CONFIRM":
            print("No command sent")
            return
        if args.action in ("bypass", "unbypass"):
            after = await client.set_zone_bypass(args.partition, args.zone, args.action == "bypass")
            zone = next(z for z in after.zones if z.number == args.zone)
            print(f"Verified: P{args.partition} zone {zone.number} bypass={zone.bypassed}")
        else:
            state = {"arm": "armed_away", "home": "armed_home", "disarm": "disarmed"}[args.action]
            after = await client.set_alarm_state(args.partition, state)
            print(f"Verified: P{args.partition} {after.partition_states[args.partition]}")
        print("PART:", ",".join(f"{v:02X}" for v in after.partition_bytes))
    finally:
        await client.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("action", choices=("arm", "home", "disarm", "bypass", "unbypass"))
    parser.add_argument("--partition", type=int, required=True, choices=range(1, 9))
    parser.add_argument("--zone", type=int)
    parser.add_argument("--port", type=int, default=5052)
    args = parser.parse_args()
    if args.action in ("bypass", "unbypass"):
        if args.zone is None or not 1 <= args.zone <= 80:
            parser.error("Bypass requires a zone from 1 to 80")
    elif args.zone is not None:
        parser.error("--zone applies only to bypass/unbypass")
    try:
        asyncio.run(run(args, getpass("Alarm user code: ")))
    except KeyboardInterrupt:
        print("Stopped; if a command was sent, inspect actual panel state")
        return 1
    except (tcp.TcpProtocolError, OSError, TimeoutError, ValueError) as exc:
        print(f"{type(exc).__name__}: {exc}")
        print("Check the panel using the normal keypad/app before another attempt.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
