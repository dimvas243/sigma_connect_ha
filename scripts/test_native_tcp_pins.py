#!/usr/bin/env python3
"""Probe two known authorized partition PINs without changing panel state."""
import argparse
import asyncio
from getpass import getpass

from test_native_tcp_live import tcp


async def inspect(client, partition):
    initial = await client.connect()
    print(f"P{partition} login: version={client.version}, "
          f"advertised={initial.partitions}, selected={initial.partition}")
    if partition not in initial.partitions:
        raise ValueError(f"Expected P{partition} not advertised; stopping")
    result = await client.status(partition)
    print(f"P{partition} read: selected={result.partition}, zones={len(result.zones)}, "
          f"state={result.partition_states[partition]}")
    return result


async def run(args, first, second):
    a = tcp.SigmaTcpClient(args.host, first, args.port)
    b = tcp.SigmaTcpClient(args.host, second, args.port)
    try:
        await inspect(a, 1)
        if not args.concurrent:
            await a.close()
            await asyncio.sleep(2)
        await inspect(b, 2)
        if args.concurrent:
            result = await a.status(1)
            print(f"First session still works: P{result.partition}")
            result = await b.status(2)
            print(f"Second session still works: P{result.partition}")
        print("Read-only probe completed")
    finally:
        await b.close()
        await a.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("--port", type=int, default=5052)
    parser.add_argument("--concurrent", action="store_true",
                        help="Keep first session open while opening second; opt in only after sequential success")
    args = parser.parse_args()
    first = getpass("Known valid partition 1 PIN: ")
    second = getpass("Known valid partition 2 PIN: ")
    if first == second:
        parser.error("This probe requires two distinct, already authorized PINs")
    try:
        asyncio.run(run(args, first, second))
    except (tcp.TcpProtocolError, OSError, TimeoutError, ValueError) as exc:
        print(f"Probe stopped: {type(exc).__name__}: {exc}")
        print("No automatic retry. Check normal panel access before further testing.")
        return 1
    except KeyboardInterrupt:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
