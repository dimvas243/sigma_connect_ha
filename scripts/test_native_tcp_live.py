#!/usr/bin/env python3
"""Read-only live hardware validation of the native TCP client."""
import argparse
import asyncio
from getpass import getpass
import importlib.util
from pathlib import Path
import sys
from time import monotonic

path = Path(__file__).resolve().parents[1] / "custom_components/sigma_connect_ha/tcp_client.py"
spec = importlib.util.spec_from_file_location("sigma_tcp_live_client", path)
tcp = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tcp
spec.loader.exec_module(tcp)


async def run(args, pin):
    client = tcp.SigmaTcpClient(args.host, pin, args.port)
    previous = {}
    cycles = 0
    latencies = []
    overruns = 0
    try:
        initial = await client.connect()
        print(f"Authenticated: firmware {client.version}; partitions {initial.partitions}")
        partitions = args.partitions or initial.partitions
        if not set(partitions) <= set(initial.partitions):
            raise ValueError("Requested partition not advertised")
        identifier = await client.unique()
        print(f"Hardware identifier retrieved ({len(identifier)} characters; redacted)")
        for partition in partitions:
            names = await client.zone_names(partition)
            print(f"P{partition}: {len(names)} zone names retrieved")
        started = monotonic()
        while monotonic() - started < args.duration:
            cycle = monotonic()
            for partition in partitions:
                before = monotonic()
                status = await client.status(partition)
                elapsed = monotonic() - before
                latencies.append(elapsed)
                current = {z.number: (z.is_open, z.bypassed) for z in status.zones}
                old = previous.get(partition)
                if old is None:
                    print(f"P{partition}: baseline, {len(current)} zones")
                else:
                    for number, state in current.items():
                        if old.get(number) != state:
                            print(f"+{monotonic()-started:.3f}s P{partition} zone {number}: "
                                  f"{'OPEN' if state[0] else 'CLOSED'}, bypass={state[1]}")
                    if old.keys() != current.keys():
                        print(f"P{partition}: zone membership changed")
                previous[partition] = current
                if args.verbose:
                    print(f"P{partition}: {elapsed*1000:.0f} ms; PART={status.partition_bytes}")
            cycles += 1
            remaining = args.interval - (monotonic() - cycle)
            if remaining < 0:
                overruns += 1
            await asyncio.sleep(max(0, remaining))
    finally:
        await client.close()
        print(f"Completed cycles: {cycles}; requests: {len(latencies)}; overruns: {overruns}")
        if latencies:
            print(f"Latency ms: min={min(latencies)*1000:.0f}, "
                  f"avg={sum(latencies)/len(latencies)*1000:.0f}, "
                  f"max={max(latencies)*1000:.0f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("--port", type=int, default=5052)
    parser.add_argument("--partitions", type=int, nargs="+")
    parser.add_argument("--interval", type=float, default=2)
    parser.add_argument("--duration", type=float, default=120)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args()
    if args.interval < 1 or args.duration <= 0:
        parser.error("Interval must be at least 1 second and duration positive")
    try:
        asyncio.run(run(args, getpass("Alarm user code: ")))
    except KeyboardInterrupt:
        print("Stopped by user")
    except (tcp.TcpProtocolError, OSError, TimeoutError, ValueError) as exc:
        print(f"Validation stopped: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
