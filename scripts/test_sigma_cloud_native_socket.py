"""Loopback-only Engine.IO 3 / Socket.IO receiver tests, no real panel I/O."""
import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web

package = types.ModuleType("sigma_cloud_socket_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
from sigma_cloud_socket_test import cloud_client
from sigma_cloud_socket_test.cloud_coordinator import CloudCoordinator
from sigma_cloud_socket_test.cloud_socket import CloudSocket, SocketError


class Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.socket = None
        self.pings = 0
        self.acks = []
        self.end = asyncio.Event()
        self.command_calls = 0
        self.answer_pings = True
        self.bad_handshake = False
        self.state = "000"
        app = web.Application()
        app.router.add_get("/socket.io/", self.ws)
        app.router.add_post("/user/login/", self.login)
        app.router.add_get("/user/userInfo", self.info)
        app.router.add_post("/system/sectionHistory", self.history)
        app.router.add_post("/system/change", self.change)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        self.addAsyncCleanup(self.runner.cleanup)

    async def ws(self, request):
        if request.query.get("EIO") != "3" or request.query.get("transport") != "websocket":
            return web.Response(status=400)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.socket = ws
        if self.bad_handshake:
            await ws.send_str("0{}")
            await ws.close()
            return ws
        await ws.send_str("0" + json.dumps({"sid": "test", "pingInterval": 25, "pingTimeout": 100}))
        await ws.send_str("40")
        async for message in ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            if message.data == "2":
                self.pings += 1
                if self.answer_pings:
                    await ws.send_str("3")
            elif message.data.startswith("43"):
                self.acks.append(message.data)
            elif message.data == "41":
                await ws.close()
                break
        self.end.set()
        return ws

    async def login(self, request):
        return web.json_response({"token": "fake"}, status=201)

    async def info(self, request):
        return web.json_response({"token": "renewed", "systems": [
            {"serial_number": "A", "status": 1,
             "lastDetect": datetime.now(timezone.utc).isoformat(),
             "sections": [{"id": "1", "state": self.state, "alarm": "2",
                           "readyfullarm": "1", "readyperimarm": "1",
                           "zones": [{"id": "4", "state": "1", "bypass": "2"}]}]}]})

    async def history(self, request):
        return web.json_response({"history": []})

    async def change(self, request):
        self.command_calls += 1
        data = await request.json()
        self.state = data["change"]["state"]
        await self.socket.send_str("42" + json.dumps(["change", {
            "serial_number": "A", "changes": {"sections": [{"id": "1", "state": self.state}]}}]))
        return web.Response(status=200)

    async def test_native_client_handshake_push_commands_and_cleanup(self):
        with patch.object(cloud_client, "BASE", self.base):
            coordinator = CloudCoordinator("fake", "fake")
            self.addAsyncCleanup(coordinator.stop)
            await coordinator.start(timeout=3)
            self.assertTrue(coordinator.data.connected)
            self.assertFalse(coordinator.data.panels[0].partitions[0].zones[0].is_open)
            await self.socket.send_str('427["change",{"serial_number":"A","changes":{"sections":[{"id":"1","zones":[{"id":"4","state":"2"}]}]}}]')
            for _ in range(50):
                if self.acks:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(self.acks, ["437[]"])
            self.assertTrue(coordinator.data.panels[0].partitions[0].zones[0].is_open)
            result = await coordinator.execute("A", "1", "arm_away", timeout=1)
            self.assertEqual(result.status, "confirmed")
            self.assertEqual(self.command_calls, 1)
            self.assertEqual(coordinator.data.panels[0].partitions[0].alarm_state, "armed_away")
            await asyncio.sleep(.08)
            self.assertGreaterEqual(self.pings, 2)
            await coordinator.stop()
            self.assertFalse(coordinator.data.connected)
            self.assertEqual(coordinator.client.stats["cleanups"], 1)
            self.assertFalse(coordinator.client.stats["cleanup_failures"])

    async def test_reconnect_resynchronizes_without_command_replay(self):
        with patch.object(cloud_client, "BASE", self.base), \
                patch.object(cloud_client.RetryBackoff, "delays", (.01,)):
            coordinator = CloudCoordinator("fake", "fake")
            self.addAsyncCleanup(coordinator.stop)
            seen = []
            coordinator.subscribe(lambda view: seen.append(view.connected))
            await coordinator.start(timeout=3)
            old = self.socket
            self.state = "010"
            await old.close()
            for _ in range(150):
                if coordinator.client.stats["connections"] == 2 and coordinator.data.connected:
                    break
                await asyncio.sleep(.01)
            self.assertEqual(coordinator.client.stats["connections"], 2)
            self.assertIn(False, seen)
            self.assertEqual(coordinator.data.panels[0].partitions[0].alarm_state, "armed_home")
            self.assertEqual(self.command_calls, 0)
            await coordinator.stop()

    async def test_missing_pong_disconnects(self):
        self.answer_pings = False
        async with aiohttp.ClientSession() as session:
            transport = CloudSocket(session)
            disconnected = asyncio.Event()
            ready = asyncio.Event()
            @transport.event
            async def connect():
                ready.set()
            @transport.event
            async def disconnect():
                disconnected.set()
            try:
                await transport.connect(self.base, "fake")
                await asyncio.wait_for(ready.wait(), 1)
                await asyncio.wait_for(disconnected.wait(), 1)
                self.assertFalse(transport.connected)
            finally:
                await transport.close()

    async def test_invalid_handshake(self):
        self.bad_handshake = True
        async with aiohttp.ClientSession() as session:
            transport = CloudSocket(session)
            try:
                with self.assertRaises(SocketError):
                    await transport.connect(self.base, "fake")
            finally:
                await transport.close()

    async def test_server_disconnect(self):
        async with aiohttp.ClientSession() as session:
            transport = CloudSocket(session)
            disconnected = asyncio.Event()
            @transport.event
            async def disconnect():
                disconnected.set()
            try:
                await transport.connect(self.base, "fake")
                await self.socket.send_str("41")
                await asyncio.wait_for(disconnected.wait(), 1)
                self.assertFalse(transport.connected)
            finally:
                await transport.close()

    async def test_malformed_event_retires_session(self):
        async with aiohttp.ClientSession() as session:
            transport = CloudSocket(session)
            disconnected = asyncio.Event()
            @transport.event
            async def disconnect():
                disconnected.set()
            try:
                await transport.connect(self.base, "fake")
                await self.socket.send_str("42[bad")
                await asyncio.wait_for(disconnected.wait(), 1)
                self.assertFalse(transport.connected)
            finally:
                await transport.close()


if __name__ == "__main__":
    unittest.main()
