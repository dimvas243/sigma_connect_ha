"""Read-only panel, partition and zone discovery via cloud HTTPS."""
import argparse
import asyncio
import json
from pathlib import Path
import sys
import types

import aiohttp

from cloud_credentials import add_credentials_argument, read_credentials, CredentialError
from test_sigma_cloud import request, ProbeError

package = types.ModuleType("sigma_cloud_discovery_probe")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
from sigma_cloud_discovery_probe.cloud_state import CloudState, StateError
from sigma_cloud_discovery_probe.cloud_discovery import discover_topology


def label(name):
    # Quote names so arbitrary control characters cannot affect the terminal.
    return json.dumps(name, ensure_ascii=False)


async def run(email, password, show_names):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15),
                                     trust_env=False) as session:
        login = await request(session, "POST", "/user/login/",
                              body={"email": email, "password": password, "e": "1"})
        token = login.get("token")
        if not isinstance(token, str) or not token:
            raise ProbeError("Login response has no token")
        info = await request(session, "GET", "/user/userInfo", token=token)
        state = CloudState()
        state.replace(info.get("systems"))
    panels = discover_topology(state)
    print(f"Discovered {len(panels)} panel(s)")
    for i, panel in enumerate(panels, 1):
        name = f" — {label(panel.name)}" if show_names else ""
        print(f"Panel {i}{name}: {panel.registration}; "
              f"{len(panel.partitions)} partition(s), {panel.zone_count} distinct zone(s)")
        for partition in panel.partitions:
            name = f" — {label(partition.name)}" if show_names else ""
            print(f"  Partition {partition.id}{name}: {len(partition.zones)} zone(s)")
            for zone in partition.zones:
                name = f" — {label(zone.name)}" if show_names else ""
                shared = (" [shared: partitions " + ", ".join(zone.partition_ids) + "]"
                          if zone.shared else "")
                print(f"    Zone {zone.id}{name}{shared}")
    print("Discovery complete; no panel commands sent.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_credentials_argument(parser)
    parser.add_argument("--show-names", action="store_true",
                        help="Show private panel, partition and zone names locally")
    args = parser.parse_args()
    try:
        asyncio.run(run(*read_credentials(args.credentials), args.show_names))
    except (CredentialError, ProbeError, StateError) as exc:
        print(f"Discovery failed: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(f"Discovery failed: {type(exc).__name__} (details redacted)", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
