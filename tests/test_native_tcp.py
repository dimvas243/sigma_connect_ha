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


class SocketTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.commands = []
        self.connections = 0
        self.mode = "normal"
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
            self.commands.append((await reader.readline()).decode().strip())
            if self.mode == "busy":
                await reply("ERROR:Busy\r\n")
                return
            if self.mode == "denied":
                await reply("ERROR:Acces Denied\r\n")
                return
            await reply(STATUS + "\r\n")
            while raw := await reader.readline():
                cmd = raw.decode().strip()
                self.commands.append(cmd)
                if self.mode == "timeout":
                    continue
                if self.mode == "disconnect":
                    return
                if cmd == "partition=1" and self.mode != "wrong_partition":
                    await reply(P1)
                elif cmd.startswith("partition=") or cmd == "status":
                    await reply(STATUS)
                elif cmd.startswith("zones="):
                    await reply("#ZonesStart#\r\n 4 Ζώνη  4\r\n#ZonesEnd#\r\n")
                elif cmd == "unique":
                    await reply("\r\nUNIQUE=SIMULATOR-ONLY\r\n")
        finally:
            writer.close()
            await writer.wait_closed()
            self.handlers.discard(task)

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
