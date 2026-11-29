"""Standalone socket simulator tests for the experimental TCP client."""
import asyncio
from contextlib import aclosing
import types
import importlib.util
from pathlib import Path
import sys
import unittest

# Avoid importing Home Assistant when running these protocol-only tests.
path = Path(__file__).resolve().parents[1] / "custom_components/sigma_connect_ha/tcp_client.py"
package = types.ModuleType("sigma_tcp_test_package")
package.__path__ = [str(path.parent)]
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location("sigma_tcp_test_package.tcp_client", path)
tcp = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = tcp
spec.loader.exec_module(tcp)
from sigma_tcp_test_package.tcp_poller import TcpPoller
from sigma_tcp_test_package.tcp_entity import panel_device_info, partition_device_info, zone_unique_id
from sigma_tcp_test_package.tcp_settings import polling_interval, partition_name, tcp_interval

STATUS = (
    "PARMASK=03\r\nPART=00,00,00,00\r\n"
    "MASK=00,00,00,00,00,00,00,07,7F,C8\r\n"
    "ZONES=00,00,00,00,00,00,00,01,00,00\r\n"
    "BYPASS=00,00,00,00,00,00,00,00,00,00\r\n"
    "PGMMASK=00,00,00\r\nPGM=00,00,00\r\nPartition: 2\r\n"
    "TEMPMSK=00\r\nTEMP=21,21,00,00,00,00,00,00\r\n"
    "THERMSK=00\r\nTHERM=00\r\n"
)
P1 = STATUS.replace("00,07,7F,C8", "01,F8,00,3F").replace(
    "00,01,00,00\r\n", "00,00,00,00\r\n"
).replace("Partition: 2", "Partition: 1")


from sigma_tcp_test_package.tcp_diagnostics import TcpDiagnostics


class TcpDiagnosticsTests(unittest.TestCase):
    def test_initial_connection_requires_all_partitions(self):
        d = TcpDiagnostics(partitions=(1, 2))
        d.success(1, 120.123)
        self.assertFalse(d.connected)
        self.assertEqual(d.latency_ms, 120.1)
        d.success(2, 200)
        self.assertTrue(d.connected)
        self.assertEqual(d.recoveries, 0)
        self.assertEqual(d.samples, 2)

    def test_repeated_failures_count_one_complete_recovery(self):
        d = TcpDiagnostics(partitions=(1, 2))
        d.success(1, 100)
        d.success(2, 100)
        d.failure("connection", 5)
        d.failure("busy", 15)
        self.assertFalse(d.connected)
        self.assertEqual(d.failures, 2)
        self.assertIsNone(d.latency_ms)
        self.assertEqual(d.retry_in, 15)
        d.success(1, 120)
        self.assertFalse(d.connected)
        self.assertEqual(d.recoveries, 0)
        d.success(2, 150)
        self.assertTrue(d.connected)
        self.assertEqual(d.recoveries, 1)
        self.assertIsNone(d.error)
        self.assertIsNone(d.retry_in)
        d.success(2, 160)
        self.assertEqual(d.recoveries, 1)

    def test_last_success_and_shutdown(self):
        d = TcpDiagnostics(partitions=(1,))
        d.success(1, 100)
        stamp = d.last_success
        d.failure("stopped", count=False)
        self.assertEqual(d.snapshot()["last_success"], stamp)
        self.assertEqual(d.failures, 0)
        self.assertFalse(d.connected)
        self.assertIsNotNone(stamp.tzinfo)


class NativeSettingsTests(unittest.TestCase):
    def test_default_interval_ignores_http_setting(self):
        entry = types.SimpleNamespace(options={"update_interval": 60}, data={})
        self.assertEqual(polling_interval(entry), 2.0)

    def test_options_override_initial_settings(self):
        entry = types.SimpleNamespace(options={"tcp_interval": 3.5}, data={"tcp_interval": 5})
        self.assertEqual(polling_interval(entry), 3.5)
        entry.options.clear()
        self.assertEqual(polling_interval(entry), 5.0)

    def test_interval_validation(self):
        for invalid in (0, 0.9, 61, float("nan"), float("inf"), None, True, "bad"):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                tcp_interval(invalid)
        self.assertEqual(tcp_interval(1), 1.0)
        self.assertEqual(tcp_interval(60), 60.0)

    def test_partition_labels_preserve_identity(self):
        entry = types.SimpleNamespace(
            entry_id="example", data={"partition_1_name": "Ground floor"},
            options={"partition_2_name": "  First floor  "},
        )
        before = partition_device_info(entry, "2")
        self.assertEqual(partition_name(entry, 1), "Ground floor")
        self.assertEqual(before["name"], "First floor")
        entry.options["partition_2_name"] = " "
        after = partition_device_info(entry, "2")
        self.assertEqual(after["name"], "Sigma Alarm Partition 2")
        self.assertEqual(before["identifiers"], after["identifiers"])
        self.assertEqual(before["via_device"], after["via_device"])


class EntityMetadataTests(unittest.TestCase):
    def test_partition_devices_are_distinct_children(self):
        entry = types.SimpleNamespace(entry_id="example", options={}, data={})
        first = partition_device_info(entry, "1")
        second = partition_device_info(entry, "2")
        self.assertNotEqual(first["identifiers"], second["identifiers"])
        self.assertEqual(first["via_device"], ("sigma_connect_ha", "example"))
        self.assertEqual(first["via_device"], second["via_device"])
        modern = partition_device_info(entry, "1", "parent-id")
        self.assertEqual(modern["via_device_id"], "parent-id")
        self.assertNotIn("via_device", modern)

    def test_zone_identifier_is_stable_and_partition_specific(self):
        entry = types.SimpleNamespace(entry_id="example", options={}, data={})
        self.assertEqual(zone_unique_id(entry, "1", "04", "opening"),
                         zone_unique_id(entry, "1", 4, "opening"))
        self.assertNotEqual(zone_unique_id(entry, "1", 4, "opening"),
                            zone_unique_id(entry, "2", 4, "opening"))
        self.assertEqual(zone_unique_id(entry, "2", 17, "bypass_control"),
                         "sigma_connect_ha_example_p2_zone_17_bypass_control")

    def test_firmware_metadata_comes_from_handshake(self):
        entry = types.SimpleNamespace(entry_id="example", options={}, data={})
        coordinator = types.SimpleNamespace(client=types.SimpleNamespace(version="10.3"))
        self.assertEqual(panel_device_info(coordinator, entry)["sw_version"], "10.3")


class HistoryParserTests(unittest.TestCase):
    def test_empty_history(self):
        page = tcp.parse_history(["#EventsContinue#", "#EventsEnd#"], "events")
        self.assertEqual(page.records, ())
        self.assertFalse(page.has_more)

    def test_unicode_and_more(self):
        page = tcp.parse_history(["#ActionsStart#", "001 27-11-2026 21:37 2 42 ΕΠΑΝΑΦΟΡΑ BYPASS", "#ActionsMore#"], "actions")
        self.assertTrue(page.has_more)
        self.assertEqual(page.records[0].description, "ΕΠΑΝΑΦΟΡΑ BYPASS")
        self.assertEqual(page.records[0].panel_time, "2026-11-27T21:37:00")
        self.assertEqual(page.records[0].index, 1)

    def test_malformed_history(self):
        for lines in (["#EventsStart#", "#ActionsEnd#"],
                      ["#EventsStart#", "invalid", "#EventsEnd#"],
                      ["#EventsStart#", "1 31-02-2026 21:37 2 42 Test", "#EventsEnd#"]):
            with self.assertRaises(tcp.TcpProtocolError):
                tcp.parse_history(lines, "events")


class ParserTests(unittest.TestCase):
    def test_hardware_partition_states(self):
        for raw, expected in (("00", "disarmed"), ("08", "armed_away"), ("0E", "armed_home")):
            for selected in (1, 2):
                fixture = P1 if selected == 1 else STATUS
                status = tcp.parse_status(fixture.replace("PART=00,00,00,00", f"PART=00,{raw},00,00").splitlines())
                self.assertEqual(status.partition_states, {1: "disarmed", 2: expected})

    def test_all_partition_state_bytes(self):
        for value in range(256):
            high, low = divmod(value, 16)
            expected = (
                "triggered" if high in (2, 3, 6, 7, 10, 11, 14, 15)
                else "disarmed" if low in (0, 1)
                else "armed_away" if low in (2, 3, 6, 7, 8, 9)
                else "armed_home"
            )
            self.assertEqual(tcp.decode_partition_state(value), expected)

    def test_missing_partition_byte(self):
        with self.assertRaises(tcp.TcpProtocolError):
            tcp.parse_status(STATUS.replace("PART=00,00,00,00", "PART=00").splitlines())

    def test_mask_and_shared_zone(self):
        p2 = tcp.parse_status(STATUS.splitlines())
        p1 = tcp.parse_status(P1.splitlines())
        self.assertEqual(p2.partitions, (1, 2))
        self.assertEqual([z.number for z in p2.zones if z.is_open], [17])
        self.assertEqual([z.number for z in p1.zones], [1, 2, 3, 4, 5, 6, 20, 21, 22, 23, 24, 25])
        self.assertIn(4, [z.number for z in p2.zones])
        self.assertEqual(len(p2.zones), 13)

    def test_bypass_independent_from_open(self):
        status = STATUS.replace(
            "BYPASS=00,00,00,00,00,00,00,00,00,00",
            "BYPASS=00,00,00,00,00,00,00,01,00,00",
        )
        zone = next(z for z in tcp.parse_status(status.splitlines()).zones if z.number == 17)
        self.assertTrue(zone.is_open)
        self.assertTrue(zone.bypassed)

    def test_invalid_mask(self):
        with self.assertRaises(tcp.TcpProtocolError):
            tcp.parse_status(STATUS.replace("07,7F,C8", "ZZ,7F,C8").splitlines())

    def test_incomplete_status(self):
        with self.assertRaises(tcp.TcpProtocolError):
            tcp.parse_status(["PARMASK=03"])

    def test_names_and_blank(self):
        self.assertEqual(tcp.parse_zone_names(
            ["#ZonesStart#", " 4 Ζώνη  4", "17 TPAΠEZAPIA", "18", "#ZonesEnd#"]
        ), {4: "Ζώνη  4", 17: "TPAΠEZAPIA", 18: ""})

    def test_duplicate_names(self):
        with self.assertRaises(tcp.TcpProtocolError):
            tcp.parse_zone_names(["#ZonesStart#", "4 a", "4 b", "#ZonesEnd#"])


class TransactionGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_control_overtakes_queued_poll(self):
        gate = tcp.TransactionGate()
        order = []

        async def work(label, priority=False):
            async with gate.hold(priority=priority):
                order.append(label)

        async with gate.hold():
            pending_read = asyncio.create_task(work("poll"))
            await asyncio.sleep(0)
            first = asyncio.create_task(work("control1", True))
            second = asyncio.create_task(work("control2", True))
            await asyncio.sleep(0)
            self.assertEqual(order, [])
        await asyncio.gather(pending_read, first, second)
        self.assertEqual(order, ["control1", "control2", "poll"])

    async def test_cancelled_priority_waiter_does_not_block_poll(self):
        gate = tcp.TransactionGate()
        async with gate.hold():
            async def wait():
                async with gate.hold(priority=True):
                    self.fail("Cancelled waiter acquired gate")
            task = asyncio.create_task(wait())
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        async with asyncio.timeout(1):
            async with gate.hold():
                pass

    async def test_cancelled_active_holder_releases_gate(self):
        gate = tcp.TransactionGate()
        started = asyncio.Event()

        async def work():
            async with gate.hold():
                started.set()
                await asyncio.Event().wait()

        task = asyncio.create_task(work())
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(1):
            async with gate.hold(priority=True):
                pass


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.commands = []
        self.connections = 0
        self.mode = "normal"
        self.arm_modes = [0, 0, 0, 0]
        self.bypass_mask = 0
        self.handlers = set()
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.client = tcp.SigmaTcpClient(
            "127.0.0.1", "1234", self.server.sockets[0].getsockname()[1], timeout=0.5
        )

    async def asyncTearDown(self):
        await self.client.close()
        self.server.close()
        await self.server.wait_closed()
        for task in list(self.handlers):
            task.cancel()
        await asyncio.gather(*self.handlers, return_exceptions=True)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.handlers.add(task)
        self.connections += 1

        selected = 2

        def snapshot():
            fixture = P1 if selected == 1 else STATUS
            raw = ",".join(f"{v:02X}" for v in self.arm_modes)
            bypass = ",".join(f"{v:02X}" for v in self.bypass_mask.to_bytes(10, "big"))
            if self.mode in ("scoped", "scoped_denied"):
                fixture = fixture.replace("PARMASK=03", f"PARMASK={1 << (selected - 1):02X}")
            return fixture.replace("PART=00,00,00,00", f"PART={raw}").replace(
                "BYPASS=00,00,00,00,00,00,00,00,00,00", f"BYPASS={bypass}"
            )

        async def reply(message):
            # Fragment replies, including CRLF and multibyte characters.
            for part in message.encode("utf-8"):
                writer.write(bytes([part]))
                await writer.drain()
            await asyncio.sleep(0)

        try:
            await reply("ID:\r\n")
            await reader.readline()
            await reply("Version 10.3 OK\r\n")
            login = (await reader.readline()).decode().strip()
            self.commands.append(login)
            scoped = self.mode in ("scoped", "scoped_denied")
            allowed = 2 if login == "code=5678" else 1
            if scoped:
                selected = allowed
                if self.mode == "scoped_denied" and allowed == 2:
                    await reply("ERROR:Acces Denied\r\n")
                    return
            if self.mode == "busy":
                await reply("ERROR:Busy\r\n")
                return
            if self.mode == "denied":
                await reply("ERROR:Acces Denied\r\n")
                return
            await reply(snapshot() + "\r\n")
            while raw := await reader.readline():
                cmd = raw.decode().strip()
                self.commands.append(cmd)
                if self.mode == "timeout":
                    continue
                if self.mode == "disconnect":
                    return
                if scoped and cmd.split("=")[0] in ("partition", "zones", "arm", "home", "disarm") and int(cmd.split("=")[1]) != allowed:
                    await reply("ERROR:Acces Denied\r\n")
                    return
                if cmd.startswith("partition="):
                    selected = 2 if self.mode == "wrong_partition" else int(cmd.split("=")[1])
                    await reply(snapshot())
                elif cmd == "action_from=2,1":
                    await reply("#ActionsContinue#\r\n001 27-11-2026 21:37 2 42 ΕΠΑΝΑΦΟΡΑ BYPASS ΖΩΝΗΣ 19\r\n#ActionsEnd#\r\n")
                elif cmd == "events=1,27-11-2026":
                    await reply("#EventsStart#\r\n#EventsEnd#\r\n")
                elif cmd == "event_from=1,1":
                    await reply("#EventsContinue#\r\n#EventsEnd#\r\n")
                elif cmd == "status":
                    await reply(snapshot())
                elif cmd.split("=")[0] in ("arm", "home", "disarm", "bypass_on", "bypass_off"):
                    action, raw = cmd.split("=")
                    if self.mode == "reject_control":
                        await reply("ERROR:Open Zones\r\n")
                        return
                    if self.mode != "ignore_control":
                        if action in ("arm", "home", "disarm"):
                            self.arm_modes[int(raw)-1] = {"arm": 8, "home": 14, "disarm": 0}[action]
                        elif action == "bypass_on":
                            self.bypass_mask |= 1 << (int(raw)-1)
                        else:
                            self.bypass_mask &= ~(1 << (int(raw)-1))
                    if self.mode == "drop_control_reply":
                        return
                    await reply(snapshot())
                elif cmd.startswith("zones="):
                    await reply("#ZonesStart#\r\n 4 Ζώνη  4\r\n#ZonesEnd#\r\n")
                elif cmd == "unique":
                    await reply("\r\nUNIQUE=SIMULATOR-ONLY\r\n")
        finally:
            writer.close()
            await writer.wait_closed()
            self.handlers.discard(task)

    async def test_independent_pin_sessions(self):
        self.mode = "scoped"
        self.client = tcp.SigmaTcpClient("127.0.0.1", "1234", self.server.sockets[0].getsockname()[1],
                                        timeout=0.5, second_pin="5678")
        self.client._pin_switch_delay = 0.01
        initial = await self.client.connect()
        self.assertEqual(initial.partitions, (1,))
        self.assertEqual((await self.client.status(1)).partition, 1)
        self.assertEqual((await self.client.status(2)).partition, 2)
        self.assertEqual(await self.client.zone_names(2), {4: "Ζώνη  4"})
        self.assertEqual((await self.client.set_alarm_state(1, "armed_away")).partition, 1)
        self.assertEqual((await self.client.set_zone_bypass(2, 17, True)).partition, 2)
        self.assertEqual((await self.client.history(1, "events")).records, ())
        self.assertEqual([cmd for cmd in self.commands if cmd.startswith("code=")],
                         ["code=1234", "code=5678", "code=1234", "code=5678", "code=1234"])

    async def test_independent_pin_rejection_never_retries(self):
        self.mode = "scoped_denied"
        self.client = tcp.SigmaTcpClient("127.0.0.1", "1234", self.server.sockets[0].getsockname()[1],
                                        timeout=0.5, second_pin="5678")
        self.client._pin_switch_delay = 0.01
        await self.client.connect()
        with self.assertRaises(tcp.TcpAuthenticationError):
            await self.client.status(2)
        with self.assertRaises(tcp.TcpAuthenticationError):
            await self.client.status(1)
        self.assertEqual(self.commands.count("code=5678"), 1)
        self.assertEqual(self.connections, 2)

    async def test_scoped_poller_accepts_per_pin_masks(self):
        self.mode = "scoped"
        self.client = tcp.SigmaTcpClient("127.0.0.1", "1234", self.server.sockets[0].getsockname()[1],
                                        timeout=0.5, second_pin="5678")
        self.client._pin_switch_delay = 0.01
        async with aclosing(TcpPoller(self.client, (1, 2), scoped_pins=True).updates()) as updates:
            self.assertEqual((await anext(updates)).status.partition, 1)
            self.assertEqual((await anext(updates)).status.partition, 2)
            self.assertEqual(self.connections, 2)
            self.assertEqual((await anext(updates)).status.partition, 2)
            self.assertEqual((await anext(updates)).status.partition, 1)
            self.assertEqual(self.connections, 3)

    async def test_persistent_session(self):
        await self.client.connect()
        p1, p2 = await asyncio.gather(self.client.status(1), self.client.status(2))
        self.assertEqual((p1.partition, p2.partition), (1, 2))
        self.assertEqual(await self.client.zone_names(1), {4: "Ζώνη  4"})
        self.assertEqual(await self.client.unique(), "SIMULATOR-ONLY")
        self.assertEqual(self.connections, 1)
        self.assertEqual(self.commands.count("code=1234"), 1)

    async def test_identifier_after_status_separator(self):
        await self.client.connect()
        self.assertEqual(await self.client.unique(), "SIMULATOR-ONLY")
        self.assertEqual((await self.client.status(2)).partition, 2)
        self.assertEqual(self.connections, 1)

    async def test_wrong_partition_discards_session(self):
        await self.client.connect()
        self.mode = "wrong_partition"
        with self.assertRaises(tcp.TcpProtocolError):
            await self.client.status(1)
        self.assertIsNone(self.client._writer)

    async def test_auth_failure(self):
        self.mode = "denied"
        with self.assertRaises(tcp.TcpAuthenticationError):
            await self.client.connect()
        self.assertEqual(self.connections, 1)

    async def test_timeout(self):
        await self.client.connect()
        self.mode = "timeout"
        with self.assertRaises(TimeoutError):
            await self.client.status()
        self.assertIsNone(self.client._writer)

    async def test_disconnect(self):
        await self.client.connect()
        self.mode = "disconnect"
        with self.assertRaises(tcp.TcpProtocolError):
            await self.client.status()
        self.assertIsNone(self.client._writer)

    def poller(self):
        return TcpPoller(
            self.client, (1, 2), interval=1,
            backoff_initial=0.01, backoff_max=0.04, busy_min=0.02,
        )

    async def test_poller_reuses_discovery_connection(self):
        initial = await self.client.connect()
        await self.client.zone_names(1)
        async with aclosing(self.poller().updates(connected_status=initial)) as updates:
            self.assertEqual((await anext(updates)).status.partition, 1)
            self.assertEqual((await anext(updates)).status.partition, 2)
            self.assertEqual(self.connections, 1)
            self.assertEqual(self.commands.count("code=1234"), 1)
        self.assertIsNone(self.client._writer)

    async def test_poller_recovers_disconnect(self):
        async with aclosing(self.poller().updates()) as updates:
            first = await anext(updates)
            self.assertEqual(first.status.partition, 1)
            self.mode = "disconnect"
            failed = await anext(updates)
            self.assertEqual(failed.error, "connection")
            self.assertEqual(failed.retry_in, 0.01)
            self.mode = "normal"
            self.assertEqual((await anext(updates)).status.partition, 1)
            self.assertEqual((await anext(updates)).status.partition, 2)
            self.assertEqual(self.connections, 2)
        self.assertIsNone(self.client._writer)

    async def test_poller_busy_backoff_is_bounded(self):
        self.mode = "busy"
        async with aclosing(self.poller().updates()) as updates:
            for expected in (0.02, 0.04, 0.04):
                failure = await anext(updates)
                self.assertEqual(failure.error, "busy")
                self.assertEqual(failure.retry_in, expected)
            self.mode = "normal"
            self.assertEqual((await anext(updates)).status.partition, 1)
        self.assertIsNone(self.client._writer)

    async def test_poller_never_retries_rejected_pin(self):
        self.mode = "denied"
        async with aclosing(self.poller().updates()) as updates:
            failure = await anext(updates)
            self.assertEqual(failure.error, "authentication")
            self.assertIsNone(failure.retry_in)
            with self.assertRaises(tcp.TcpAuthenticationError):
                await anext(updates)
            self.assertEqual(self.connections, 1)

    async def test_poller_recovers_timeout(self):
        async with aclosing(self.poller().updates()) as updates:
            self.assertEqual((await anext(updates)).status.partition, 1)
            self.mode = "timeout"
            self.assertEqual((await anext(updates)).error, "connection")
            self.mode = "normal"
            self.assertEqual((await anext(updates)).status.partition, 1)
            self.assertEqual(self.connections, 2)

    async def test_poller_cancel_during_backoff(self):
        self.mode = "busy"
        poller = self.poller()
        async with aclosing(poller.updates()) as updates:
            self.assertEqual((await anext(updates)).error, "busy")
            task = asyncio.create_task(anext(updates))
            await asyncio.sleep(0)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertFalse(poller._running)
            self.assertIsNone(self.client._writer)

    async def test_poller_resets_backoff_after_full_sweep(self):
        self.mode = "busy"
        async with aclosing(self.poller().updates()) as updates:
            self.assertEqual((await anext(updates)).retry_in, 0.02)
            self.mode = "normal"
            self.assertEqual((await anext(updates)).status.partition, 1)
            self.assertEqual((await anext(updates)).status.partition, 2)
            self.mode = "disconnect"
            self.assertEqual((await anext(updates)).retry_in, 0.01)

    async def test_verified_alarm_modes(self):
        await self.client.connect()
        for state in ("armed_away", "armed_home", "disarmed"):
            result = await self.client.set_alarm_state(2, state)
            self.assertEqual(result.partition_states, {1: "disarmed", 2: state})
        self.assertEqual(self.commands.count("arm=2"), 1)
        self.assertEqual(self.commands.count("home=2"), 1)
        self.assertEqual(self.commands.count("disarm=2"), 1)

    async def test_verified_bypass(self):
        await self.client.connect()
        for desired in (True, False):
            status = await self.client.set_zone_bypass(2, 17, desired)
            zone = next(z for z in status.zones if z.number == 17)
            self.assertEqual(zone.bypassed, desired)
        self.assertEqual(self.commands.count("bypass_on=17"), 1)
        self.assertEqual(self.commands.count("bypass_off=17"), 1)

    async def test_unconfigured_zone_not_sent(self):
        await self.client.connect()
        with self.assertRaises(ValueError):
            await self.client.set_zone_bypass(1, 17, True)
        self.assertNotIn("bypass_on=17", self.commands)

    async def test_control_noop(self):
        await self.client.connect()
        await self.client.set_alarm_state(2, "disarmed")
        self.assertNotIn("disarm=2", self.commands)

    async def test_control_rejection(self):
        await self.client.connect()
        self.mode = "reject_control"
        with self.assertRaises(tcp.TcpCommandRejected):
            await self.client.set_alarm_state(2, "armed_away")
        self.assertEqual(self.commands.count("arm=2"), 1)

    async def test_unverified_control_not_replayed(self):
        await self.client.connect()
        self.mode = "ignore_control"
        with self.assertRaises(tcp.TcpCommandUncertain):
            await self.client.set_alarm_state(2, "armed_away")
        self.assertEqual(self.commands.count("arm=2"), 1)

    async def test_lost_control_reply_not_replayed(self):
        await self.client.connect()
        self.mode = "drop_control_reply"
        with self.assertRaises(tcp.TcpCommandUncertain):
            await self.client.set_alarm_state(2, "armed_away")
        self.mode = "normal"
        await self.client.connect()
        self.assertEqual((await self.client.status(2)).partition_states[2], "armed_away")
        self.assertEqual(self.commands.count("arm=2"), 1)

    async def test_history_and_status_share_connection(self):
        await self.client.connect()
        page = await self.client.history(2, "actions")
        self.assertEqual(page.records[0].partition, 2)
        self.assertEqual(page.records[0].icon, 42)
        empty = await self.client.history(1, "events", day=tcp.date(2026, 11, 27))
        self.assertFalse(empty.records)
        result = await self.client.status(1)
        self.assertEqual(result.partition, 1)
        self.assertEqual(self.connections, 1)

    async def test_history_input_validation(self):
        await self.client.connect()
        before = list(self.commands)
        for kwargs in ({"kind": "bad"}, {"kind": "events", "start": 0},
                       {"kind": "actions", "start": 2, "day": tcp.date(2026, 11, 27)}):
            with self.assertRaises(ValueError):
                await self.client.history(1, **kwargs)
        self.assertEqual(self.commands, before)

    async def test_queued_control_precedes_poll_on_wire(self):
        await self.client.connect()
        async with self.client._gate.hold():
            poll = asyncio.create_task(self.client.status(1))
            await asyncio.sleep(0)
            control = asyncio.create_task(self.client.set_alarm_state(2, "armed_away"))
            await asyncio.sleep(0)
        await asyncio.gather(poll, control)
        self.assertEqual(self.commands[-4:], [
            "partition=2", "arm=2", "partition=2", "partition=1",
        ])

    async def test_control_and_poll_serialized(self):
        await self.client.connect()
        await asyncio.gather(self.client.set_zone_bypass(2, 17, True), self.client.status(1))
        self.assertEqual(self.commands[-4:], ["partition=2", "bypass_on=17", "partition=2", "partition=1"])

    async def test_cancel(self):
        await self.client.connect()
        self.mode = "timeout"
        task = asyncio.create_task(self.client.status())
        await asyncio.sleep(0.02)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNone(self.client._writer)


if __name__ == "__main__":
    unittest.main()

class AdditionalValidationTests(unittest.TestCase):
    def test_malformed_status_records(self):
        cases = (
            STATUS + "Partition: 2\r\n",
            STATUS.replace("Partition: 2", "Partition: 0"),
            STATUS + "PARMASK=03\r\n",
            STATUS + "unexpected\r\n",
            STATUS.replace("ZONES=00,00,00,00,00,00,00,01,00,00", "ZONES=00"),
            STATUS.replace("PARMASK=03", "PARMASK=01"),
        )
        for frame in cases:
            with self.subTest(frame=frame), self.assertRaises(tcp.TcpProtocolError):
                tcp.parse_status(frame.splitlines())

    def test_invalid_state_and_client_parameters(self):
        for value in (-1, 256, True, "08"):
            with self.assertRaises(ValueError):
                tcp.decode_partition_state(value)
        for pin in ("", "abc", "１２３４"):
            with self.assertRaises(ValueError):
                tcp.SigmaTcpClient("localhost", pin)
        for timeout in (0, float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                tcp.SigmaTcpClient("localhost", "1234", timeout=timeout)

    def test_malformed_zone_and_history_records(self):
        for lines in ([], ["#ZonesStart#", "bad", "#ZonesEnd#"]):
            with self.assertRaises(tcp.TcpProtocolError):
                tcp.parse_zone_names(lines)
        with self.assertRaises(ValueError):
            tcp.parse_history([], "invalid")
        with self.assertRaises(tcp.TcpProtocolError):
            tcp.parse_history(["#EventsStart#", "x 27-11-2026 21:37 2 42 Test", "#EventsEnd#"], "events")

    def test_invalid_poller_configuration(self):
        for partitions in ((), (1, 1), (0,), (9,), (True,)):
            with self.assertRaises(ValueError):
                TcpPoller(None, partitions)
        for interval in (0, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                TcpPoller(None, (1,), interval=interval)


class AdditionalAsyncValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_disconnected_io_and_invalid_controls(self):
        client = tcp.SigmaTcpClient("localhost", "1234")
        with self.assertRaises(tcp.TcpProtocolError):
            await client._line()
        with self.assertRaises(tcp.TcpProtocolError):
            await client._send("status")
        with self.assertRaises(ValueError):
            await client.status(0)
        with self.assertRaises(ValueError):
            await client.set_alarm_state(1, "invalid")
        with self.assertRaises(ValueError):
            await client.set_zone_bypass(1, 0, True)

    async def test_poller_rejects_missing_partition_and_second_consumer(self):
        from unittest.mock import AsyncMock
        status = tcp.parse_status(STATUS.splitlines())
        client = AsyncMock()
        client.connect.return_value = status
        client.status.return_value = status
        for initial in (None, status):
            poller = TcpPoller(client, (3,))
            async with aclosing(poller.updates(connected_status=initial)) as updates:
                with self.assertRaises(ValueError):
                    await anext(updates)
            self.assertFalse(poller._running)
        poller = TcpPoller(client, (2,))
        async with aclosing(poller.updates(connected_status=status)) as first:
            await anext(first)
            async with aclosing(poller.updates()) as second:
                with self.assertRaises(RuntimeError):
                    await anext(second)
        self.assertFalse(poller._running)



class FailureLoggingTests(unittest.IsolatedAsyncioTestCase):
    def test_sanitized_exception_details(self):
        self.assertEqual(tcp.failure_detail(tcp.TcpBusyError("Panel busy")), "TcpBusyError: Panel busy")
        self.assertEqual(tcp.failure_detail(TimeoutError("secret")), "TimeoutError: deadline exceeded")
        self.assertEqual(tcp.failure_detail(ConnectionRefusedError(111, "secret")),
                         "ConnectionRefusedError: errno=111")
        self.assertEqual(tcp.failure_detail(tcp.TcpProtocolError("code=1234")), "TcpProtocolError")
        self.assertEqual(tcp.failure_detail(ValueError("secret")), "ValueError")

    async def test_failure_and_recovery_logs_only(self):
        from unittest.mock import AsyncMock
        client = AsyncMock()
        p1 = tcp.parse_status(P1.splitlines())
        p2 = tcp.parse_status(STATUS.splitlines())
        client.connect.return_value = p1
        client.status.side_effect = [p1, TimeoutError("secret"), p1, p2, p1]
        poller = TcpPoller(client, (1, 2), interval=1, backoff_initial=0.01,
                           backoff_max=0.04, busy_min=0.02)
        with self.assertLogs("sigma_tcp_test_package.tcp_poller", level="INFO") as logs:
            async with aclosing(poller.updates()) as updates:
                self.assertIsNotNone((await anext(updates)).status)
                self.assertEqual((await anext(updates)).error, "connection")
                self.assertIsNotNone((await anext(updates)).status)
                self.assertIsNotNone((await anext(updates)).status)
                self.assertIsNotNone((await anext(updates)).status)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("phase=status partition=2", logs.output[0])
        self.assertIn("TimeoutError: deadline exceeded", logs.output[0])
        self.assertIn("retry=", logs.output[0])
        self.assertIn("recovered: failures=1", logs.output[1])
        self.assertNotIn("secret", " ".join(logs.output))
