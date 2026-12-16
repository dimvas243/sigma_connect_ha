#!/usr/bin/env python3
"""Exercise reusable cloud client without importing Home Assistant."""
import argparse
import asyncio
from cloud_credentials import add_credentials_argument, read_credentials, CredentialError
from pathlib import Path
import sys
import types

from test_sigma_cloud import check_dependencies, log

# Load the transport package without executing HA's integration __init__.
package = types.ModuleType("sigma_cloud_probe")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
from sigma_cloud_probe.cloud_client import CloudClient, AuthError, last_mains_event


async def run(args):
    previous = None
    indices = {}

    def report(client):
        nonlocal previous
        panels = client.state.snapshot()
        summary = []
        for key, panel in panels.items():
            index = indices.setdefault(key, len(indices) + 1)
            sections = tuple((sid, s.get("state"), len(s["zones"]),
                              sum(str(z.get("state")) == "2" for z in s["zones"].values()))
                             for sid, s in panel["sections"].items())
            power = tuple((sid, last_mains_event(client.history.get((key, sid), {})))
                          for sid in panel["sections"]
                          if (key, sid) in client.history_fresh)
            summary.append((index, client.state.available(key), sections, power))
        current = (client.state.connected, summary, client.last_error,
                   client.retry_in, client.cleanup_error)
        if current != previous:
            log(f"connected={current[0]}; error={current[2]}; "
                f"retry_in={current[3]}; cleanup_error={current[4]}; panels={summary}")
            previous = current

    client = CloudClient(*read_credentials(args.credentials), report)
    try:
        await asyncio.wait_for(client.run(), args.duration)
    except asyncio.TimeoutError:
        log("Requested duration completed")
    except AuthError:
        log("Authorization rejected; stopped")
        return 1
    finally:
        log(f"SUMMARY: {dict(client.stats)}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_credentials_argument(parser)
    parser.add_argument("--duration", type=int, default=300)
    args = parser.parse_args()
    if not 1 <= args.duration <= 86400:
        parser.error("duration must be 1..86400 seconds")
    try:
        check_dependencies()
        return asyncio.run(run(args))
    except CredentialError as exc:
        log(str(exc))
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        log(f"Probe failed: {type(exc).__name__} (details redacted)")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
