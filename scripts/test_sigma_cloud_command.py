"""Interactive cloud command probe. Dry-run unless --execute is supplied."""
import argparse
import asyncio
from cloud_credentials import add_credentials_argument, read_credentials, CredentialError
from pathlib import Path
import sys
import types

package = types.ModuleType("sigma_cloud_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
from sigma_cloud_test.cloud_client import CloudClient
from sigma_cloud_test.cloud_commands import Command, CommandError, CommandUncertain


async def prompt(label):
    return await asyncio.to_thread(input, label)


async def main(args):
    email, password = read_credentials(args.credentials)
    ready = asyncio.Event()
    client = CloudClient(email, password,
                         lambda c: ready.set() if c.state.connected else None)
    runner = asyncio.create_task(client.run())
    waiter = asyncio.create_task(ready.wait())
    try:
        done, _ = await asyncio.wait({runner, waiter}, timeout=60,
                                     return_when=asyncio.FIRST_COMPLETED)
        if runner in done:
            await runner
            raise RuntimeError("Cloud runner stopped")
        if waiter not in done:
            raise TimeoutError("Cloud connection unavailable")
        panels = list(client.state.snapshot().items())
        for i, (serial, panel) in enumerate(panels, 1):
            print(f"Panel {i}: {panel.get('name', '(unnamed)')} — "
                  f"partitions: {', '.join(panel['sections'])}")
        index = int(await prompt("Select panel number: "))
        if not 1 <= index <= len(panels):
            raise CommandError("Invalid panel selection")
        serial, panel = panels[index - 1]
        section = await prompt("Partition ID: ")
        zone = await prompt("Zone ID: ") if args.action in ("bypass", "restore") else None
        command = Command(serial, section, args.action, zone)
        send = command.validate(client.state)
        print(f"Selected panel {index}, partition {section},"
              f" action={args.action}" + (f", zone={zone}" if zone else ""))
        print("Validation: " + ("ready" if send else "already satisfied"))
        if not args.execute:
            print("DRY RUN — no command sent. Use --execute for an intentional live test.")
            return
        if not send:
            return
        if await prompt("Type EXECUTE to send this command once: ") != "EXECUTE":
            print("Cancelled; nothing sent")
            return
        result = await client.execute(command)
        print(f"Result: {result.status}; observed value={result.value}")
    finally:
        waiter.cancel()
        runner.cancel()
        await asyncio.gather(waiter, runner, return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_credentials_argument(parser)
    parser.add_argument("action", choices=("arm_away", "arm_home", "disarm", "bypass", "restore"))
    parser.add_argument("--execute", action="store_true", help="Enable live command after confirmation")
    try:
        asyncio.run(main(parser.parse_args()))
    except CommandUncertain:
        print("Outcome uncertain; verify in the official app before trying again.", file=sys.stderr)
        sys.exit(2)
    except (CommandError, CredentialError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        sys.exit(1)
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Probe stopped: {type(exc).__name__} (details redacted)", file=sys.stderr)
        sys.exit(1)
