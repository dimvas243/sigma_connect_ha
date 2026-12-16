"""Read-only live test of the account-level cloud coordinator."""
import argparse
import asyncio
from datetime import datetime
from pathlib import Path
import sys
import types

from cloud_credentials import add_credentials_argument, read_credentials, CredentialError


package = types.ModuleType("sigma_cloud_coord_probe")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
from sigma_cloud_coord_probe.cloud_client import AuthError
from sigma_cloud_coord_probe.cloud_coordinator import CloudCoordinator, CoordinatorError


def log(message):
    print(f"{datetime.now().astimezone().isoformat(timespec='milliseconds')} {message}", flush=True)


async def run(args):
    coordinator = CloudCoordinator(*read_credentials(args.credentials))
    indices = {}
    finished = asyncio.Event()
    updates = 0

    def report(view):
        nonlocal updates
        updates += 1
        panels = []
        for panel in view.panels:
            index = indices.setdefault(panel.serial, len(indices) + 1)
            parts = [(p.id, p.alarm_state, len(p.zones),
                      sum(z.is_open is True for z in p.zones),
                      sum(z.bypassed is True for z in p.zones),
                      sum(z.is_open is None for z in p.zones))
                     for p in panel.partitions]
            diagnostics = {d.kind: (d.event.state if d.event else "unknown", d.fresh)
                           for d in panel.diagnostics}
            panels.append((index, panel.available, parts, diagnostics))
        log(f"connected={view.connected}; failure={view.failure}; "
            f"panels={panels}")
        if view.failure:
            finished.set()

    unsubscribe = coordinator.subscribe(report)
    try:
        view = await coordinator.start()
        log(f"Coordinator synchronized: {len(view.panels)} panel(s)")
        log("Partition rows: id, alarm state, zone count, open, bypassed, unknown")
        try:
            await asyncio.wait_for(finished.wait(), args.duration)
        except asyncio.TimeoutError:
            pass
        return int(coordinator.data.failure is not None)
    finally:
        unsubscribe()
        await coordinator.stop()
        log(f"SUMMARY: view_updates={updates}; transport={dict(coordinator.client.stats)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_credentials_argument(parser)
    parser.add_argument("--duration", type=int, default=300)
    args = parser.parse_args()
    if not 1 <= args.duration <= 86400:
        parser.error("duration must be 1..86400 seconds")
    try:
        return asyncio.run(run(args))
    except (CredentialError, CoordinatorError, AuthError) as exc:
        log(str(exc))
        return 1
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        log(f"Probe failed: {type(exc).__name__} (details redacted)")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
