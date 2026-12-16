"""Offline-only tests: no network or credentials."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
import sys
import types
import unittest

package = types.ModuleType("sigma_cloud_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package

# The command tests exercise HTTP and push boundaries using fake sessions;
# legacy Socket.IO is not needed for this isolated test suite.
try:
    import socketio
except ImportError:
    sys.modules["socketio"] = types.ModuleType("socketio")
    engine = types.ModuleType("engineio")
    engine.client = types.SimpleNamespace()
    sys.modules["engineio"] = engine

from sigma_cloud_test.cloud_client import CloudClient
from sigma_cloud_test.cloud_commands import Command, CommandError, CommandUncertain


def panel(serial):
    return {"serial_number": serial, "status": 1,
            "lastDetect": datetime.now(timezone.utc).isoformat(),
            "sections": [{"id": sid, "state": "000", "alarm": "2",
                          "readyfullarm": "1", "readyperimarm": "1",
                          "zones": [{"id": "4", "state": "1", "bypass": "2"}]}
                         for sid in ("1", "2")]}


class Response:
    status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def read(self):
        return b""


class Session:
    closed = False

    def __init__(self):
        self.calls = []
        self.after_send = None

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if self.after_send:
            self.after_send()
        return Response()


class CommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = CloudClient("test", "test")
        self.client.state.replace([panel("A"), panel("B")])
        self.client.state.connected = True
        self.session = self.client._session = Session()
        self.client._token = "fake"

    def push(self, serial="A", section="1", **fields):
        data = {"serial_number": serial, "changes": {"sections": [
            {"id": section, **fields}]}}
        self.client.state.apply(data)
        self.client._observe_command(self.session, data)

    async def test_arm_confirmation_before_response(self):
        self.session.after_send = lambda: self.push(state="001")
        result = await self.client.execute(Command("A", "1", "arm_away"))
        self.assertEqual((result.status, result.value), ("confirmed", "001"))
        self.assertEqual(len(self.session.calls), 1)
        self.assertEqual(self.session.calls[0][2]["json"], {
            "serial_number": "A", "change": {
                "entity": "section", "type": "state", "id": "1", "state": "001"}})

    async def test_home_and_disarm(self):
        self.session.after_send = lambda: self.push(state="110")
        result = await self.client.execute(Command("A", "1", "arm_home"))
        self.assertEqual(result.value, "110")
        self.session.after_send = lambda: self.push(state="000")
        self.assertEqual((await self.client.execute(Command("A", "1", "disarm"))).value, "000")

    async def test_bypass_and_restore(self):
        for action, code in (("bypass", "1"), ("restore", "2")):
            self.session.after_send = lambda: self.push(zones=[{"id": "4", "bypass": code}])
            result = await self.client.execute(Command("A", "1", action, "4"))
            self.assertEqual(result.value, code)
            self.assertEqual(self.session.calls[-1][2]["json"]["change"], {
                "entity": "zone", "type": "bypass", "sectionId": "1", "id": "4", "bypass": code})

    async def test_other_panel_or_partition_cannot_confirm(self):
        def wrong():
            self.push(serial="B", state="001")
            self.push(section="2", state="001")
        self.session.after_send = wrong
        with self.assertRaises(CommandUncertain):
            await self.client.execute(Command("A", "1", "arm_away"), .01)
        self.assertEqual(len(self.session.calls), 1)

    async def test_http_alone_is_not_confirmation(self):
        with self.assertRaises(CommandUncertain):
            await self.client.execute(Command("A", "1", "arm_home"), .01)
        self.assertEqual(len(self.session.calls), 1)

    async def test_reconnect_never_replays(self):
        self.session.after_send = lambda: self.client._retire_command_session(self.session)
        with self.assertRaises(CommandUncertain):
            await self.client.execute(Command("A", "1", "arm_away"))
        self.assertEqual(len(self.session.calls), 1)

    async def test_not_ready_and_unavailable(self):
        self.push(readyfullarm="2")
        with self.assertRaises(CommandError):
            await self.client.execute(Command("A", "1", "arm_away"))
        self.client.state.connected = False
        with self.assertRaises(CommandError):
            await self.client.execute(Command("A", "1", "disarm"))
        self.assertEqual(self.session.calls, [])

    async def test_noop_and_unknown_target(self):
        result = await self.client.execute(Command("A", "1", "disarm"))
        self.assertEqual(result.status, "already_satisfied")
        with self.assertRaises(CommandError):
            await self.client.execute(Command("A", "2", "bypass", "99"))
        self.assertEqual(self.session.calls, [])

    async def test_concurrent_command_rejected(self):
        first = asyncio.create_task(self.client.execute(Command("A", "1", "arm_away"), .02))
        await asyncio.sleep(0)
        with self.assertRaises(CommandError):
            await self.client.execute(Command("B", "1", "arm_home"))
        with self.assertRaises(CommandUncertain):
            await first
        self.assertEqual(len(self.session.calls), 1)

    async def test_shared_zone_other_partition_armed(self):
        self.push(section="2", state="001")
        with self.assertRaises(CommandError):
            await self.client.execute(Command("A", "1", "bypass", "4"))
        self.assertEqual(self.session.calls, [])

    async def test_confirmation_after_response(self):
        task = asyncio.create_task(self.client.execute(Command("A", "1", "arm_home")))
        await asyncio.sleep(0)
        self.push(state="010")
        result = await task
        self.assertEqual(result.status, "confirmed")

    async def test_unrelated_zone_event_not_confirmation(self):
        self.session.after_send = lambda: self.push(zones=[{"id": "4", "state": "2"}])
        with self.assertRaises(CommandUncertain):
            await self.client.execute(Command("A", "1", "bypass", "4"), .01)
        self.assertEqual(len(self.session.calls), 1)


if __name__ == "__main__":
    unittest.main()
