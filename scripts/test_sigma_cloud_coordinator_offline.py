"""Offline-only coordinator lifecycle, state and command tests."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from time import monotonic
import types
import unittest

package = types.ModuleType("sigma_cloud_coord_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
try:
    import socketio
except ImportError:
    sys.modules["socketio"] = types.ModuleType("socketio")
    engine = types.ModuleType("engineio")
    engine.client = types.SimpleNamespace()
    sys.modules["engineio"] = engine

from sigma_cloud_coord_test.cloud_client import AuthError
from sigma_cloud_coord_test.cloud_commands import CommandError, CommandResult, CommandUncertain
from sigma_cloud_coord_test.cloud_coordinator import CloudCoordinator, CoordinatorError, build_view
from sigma_cloud_coord_test.cloud_diagnostics import DiagnosticHistory
from sigma_cloud_coord_test.cloud_state import CloudState


def panel(serial):
    return {"serial_number": serial, "name": serial, "status": 1,
            "lastDetect": datetime.now(timezone.utc).isoformat(),
            "sections": [{"id": sid, "state": "000", "alarm": "2",
                          "readyfullarm": "1", "readyperimarm": "2",
                          "zones": [{"id": "4", "state": "1", "bypass": "2"}]}
                         for sid in ("1", "2")]}


class FakeClient:
    def __init__(self, email, password, callback, metadata_interval, history_interval):
        self.callback = callback
        self.state = CloudState()
        self.history_fresh = {}
        self.history_interval = history_interval
        self.diagnostics = DiagnosticHistory()
        self.commands = []
        self.failure = None
        self.stopped = False

    async def run(self):
        try:
            if self.failure:
                raise self.failure
            self.state.replace([panel("A"), panel("B")])
            self.state.connected = True
            self.callback(self)
            await asyncio.Event().wait()
        finally:
            self.stopped = True
            self.state.connected = False
            self.callback(self)

    def push(self, serial="A", sid="1", **fields):
        self.state.apply({"serial_number": serial, "changes": {"sections": [
            {"id": sid, **fields}]}})
        self.callback(self)

    async def execute(self, command, timeout):
        self.commands.append((command, timeout))
        return CommandResult("confirmed", "001")


class Tests(unittest.IsolatedAsyncioTestCase):
    def make(self, **kwargs):
        c = CloudCoordinator("fake", "fake", client_factory=FakeClient, **kwargs)
        self.addAsyncCleanup(c.stop)
        return c

    async def test_start_stop_and_restart(self):
        c = self.make()
        await c.start()
        self.assertTrue(c.data.connected)
        self.assertEqual(len(c.data.panels), 2)
        with self.assertRaises(CoordinatorError):
            await c.start()
        await c.stop()
        self.assertTrue(c.client.stopped)
        self.assertFalse(c.data.connected)
        self.assertFalse(c.data.panels[0].available)
        self.assertIsNone(c.data.panels[0].partitions[0].zones[0].is_open)
        await c.start()
        self.assertTrue(c.data.connected)

    async def test_push_isolation_and_no_duplicate_notification(self):
        c = self.make()
        seen = []
        unsubscribe = c.subscribe(seen.append)
        await c.start()
        before = len(seen)
        c.client.push(zones=[{"id": "4", "state": "2"}])
        c.client.push(zones=[{"id": "4", "state": "2"}])
        self.assertEqual(len(seen), before + 1)
        a, b = c.data.panels
        self.assertTrue(a.partitions[0].zones[0].is_open)
        self.assertFalse(a.partitions[1].zones[0].is_open)
        self.assertFalse(b.partitions[0].zones[0].is_open)
        self.assertEqual(a.partitions[0].zones[0].partition_ids, ("1", "2"))
        unsubscribe()
        c.client.push(state="001")
        self.assertEqual(len(seen), before + 1)

    async def test_unknown_codes_and_alarm_override(self):
        c = self.make()
        await c.start()
        c.client.push(state="001", alarm="1", readyfullarm="9",
                      zones=[{"id": "4", "state": "9", "bypass": "1"}])
        part = c.data.panels[0].partitions[0]
        self.assertEqual(part.alarm_state, "triggered")
        self.assertIsNone(part.ready_away)
        self.assertIsNone(part.zones[0].is_open)
        self.assertTrue(part.zones[0].bypassed)

    async def test_disconnect_and_recovery(self):
        c = self.make()
        await c.start()
        c.client.state.connected = False
        c.client.callback(c.client)
        self.assertFalse(c.data.connected)
        self.assertIsNone(c.data.panels[0].partitions[0].alarm_state)
        c.client.state.replace([panel("A"), panel("B")])
        c.client.state.connected = True
        c.client.callback(c.client)
        self.assertTrue(c.data.panels[0].available)

    async def test_stale_panel_expires_without_network(self):
        c = self.make(freshness_interval=.01)
        await c.start()
        a = panel("A")
        a["lastDetect"] = (datetime.now(timezone.utc) - timedelta(seconds=130)).isoformat()
        c.client.state.update_metadata([a, panel("B")])
        await asyncio.sleep(.035)
        self.assertFalse(c.data.panels[0].available)
        self.assertTrue(c.data.panels[1].available)

    async def test_history_unknown_and_stale(self):
        c = self.make()
        await c.start()
        mains = c.data.panels[0].diagnostics[0]
        self.assertIsNone(mains.event)
        self.assertFalse(mains.fresh)
        c.client.diagnostics.ingest("A", Counter({(datetime(2026, 12, 15, 19, 4), 31): 1}))
        c.client.history_fresh[("A", "1")] = monotonic()
        c.client.callback(c.client)
        self.assertFalse(c.data.panels[0].diagnostics[0].fresh)
        c.client.history_fresh[("A", "2")] = monotonic()
        c.client.callback(c.client)
        self.assertTrue(c.data.panels[0].diagnostics[0].fresh)
        self.assertEqual(c.data.panels[0].diagnostics[0].event.state, "failed")
        view = build_view(c.client, clock=lambda: monotonic() + 200)
        self.assertFalse(view.panels[0].diagnostics[0].fresh)
        self.assertEqual(view.panels[0].diagnostics[0].event.state, "failed")

    async def test_selection_and_no_optimistic_command(self):
        c = self.make(selected_serials=["A"])
        await c.start()
        self.assertEqual([p.serial for p in c.data.panels], ["A"])
        with self.assertRaises(CommandError):
            await c.execute("B", "1", "arm_away")
        result = await c.execute("A", "1", "arm_away")
        self.assertEqual(result.status, "confirmed")
        self.assertEqual(len(c.client.commands), 1)
        self.assertEqual(c.data.panels[0].partitions[0].alarm_state, "disarmed")
        c.client.push(state="001")
        self.assertEqual(c.data.panels[0].partitions[0].alarm_state, "armed_away")
        await c.stop()
        with self.assertRaises(CommandError):
            await c.execute("A", "1", "disarm")

    async def test_auth_failure_and_missing_panel_cleanup(self):
        c = self.make()
        c.client.failure = AuthError("hidden")
        with self.assertRaises(AuthError):
            await c.start()
        self.assertTrue(c.client.stopped)
        self.assertEqual(c.data.failure, "authentication_failed")
        c = self.make(selected_serials=["missing"])
        with self.assertRaises(CoordinatorError):
            await c.start()
        self.assertTrue(c.client.stopped)

    async def test_timeout_cleans_up_runner(self):
        class Silent(FakeClient):
            async def run(self):
                try:
                    await asyncio.Event().wait()
                finally:
                    self.stopped = True
        c = CloudCoordinator("fake", "fake", client_factory=Silent)
        self.addAsyncCleanup(c.stop)
        with self.assertRaises(CoordinatorError):
            await c.start(.01)
        self.assertTrue(c.client.stopped)

    async def test_listener_failure_does_not_stop_updates(self):
        c = self.make()
        def bad(_):
            raise RuntimeError("test")
        unsubscribe = c.subscribe(bad)
        with self.assertLogs("sigma_cloud_coord_test.cloud_coordinator", level="WARNING"):
            await c.start()
            c.client.push(state="001")
        self.assertTrue(c.data.connected)
        unsubscribe()

    async def test_uncertain_command_propagates_without_replay(self):
        c = self.make()
        await c.start()
        calls = []
        async def uncertain(command, timeout):
            calls.append(command)
            raise CommandUncertain("verify panel")
        c.client.execute = uncertain
        with self.assertRaises(CommandUncertain):
            await c.execute("A", "1", "arm_away")
        self.assertEqual(len(calls), 1)
        self.assertEqual(c.data.panels[0].partitions[0].alarm_state, "disarmed")


if __name__ == "__main__":
    unittest.main()
