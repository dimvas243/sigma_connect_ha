"""Small Engine.IO 3 / Socket.IO 2 WebSocket receiver using only aiohttp.

Supports the default namespace and JSON events used by Sigma Cloud. It does
not implement arbitrary binary events or the newer Engine.IO 4 protocol.
The CloudClient owns reconnection, snapshots, HTTP commands and session cleanup.
"""
import asyncio
import json
import math
import re

import aiohttp


class SocketError(Exception):
    """Redacted protocol or transport error."""


_EVENT = re.compile(r"^(\d*)(\[.*)$", re.DOTALL)


class CloudSocket:
    def __init__(self, session):
        self._session = session
        self._handlers = {}
        self._ws = None
        self._tasks = []
        self._ended = False
        self._pong = asyncio.Event()
        self.connected = False

    def on(self, name):
        def register(handler):
            self._handlers[name] = handler
            return handler
        return register

    def event(self, handler):
        return self.on(handler.__name__)(handler)

    async def _emit(self, name, *args):
        handler = self._handlers.get(name)
        if handler:
            await handler(*args)

    async def connect(self, base, token):
        # One Engine.IO packet per WebSocket frame; no polling/upgrade required
        # on servers that accept direct WebSocket transport.
        self._ws = await self._session.ws_connect(
            base.rstrip("/") + "/socket.io/",
            params={"EIO": "3", "transport": "websocket", "token": token},
            autoping=True,
            max_msg_size=4 * 1024 * 1024,
        )
        message = await self._ws.receive()
        if message.type != aiohttp.WSMsgType.TEXT or not message.data.startswith("0"):
            raise SocketError("Missing Engine.IO 3 open packet")
        try:
            handshake = json.loads(message.data[1:])
            if not isinstance(handshake["sid"], str) or not handshake["sid"]:
                raise ValueError
            interval = float(handshake["pingInterval"]) / 1000
            timeout = float(handshake["pingTimeout"]) / 1000
            if (not math.isfinite(interval) or not math.isfinite(timeout)
                    or not 0 < interval <= 300 or not 0 < timeout <= 300):
                raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError):
            raise SocketError("Invalid Engine.IO 3 handshake") from None
        self._tasks = [asyncio.create_task(self._reader()),
                       asyncio.create_task(self._heartbeat(interval, timeout))]

    async def _finish(self):
        if self._ended:
            return
        self._ended = True
        self.connected = False
        await self._emit("disconnect")

    async def _reader(self):
        try:
            async for message in self._ws:
                if self._ended:
                    break
                if message.type == aiohttp.WSMsgType.TEXT:
                    await self._packet(message.data)
                elif message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                       aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.BINARY):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            # Protocol failure or failed event dispatch: retire the session;
            # never emit raw packets or token-bearing URLs to logs.
            pass
        finally:
            await self._finish()

    async def _heartbeat(self, interval, timeout):
        try:
            # EIO3 pings originate from the client (EIO4 reverses this).
            loop = asyncio.get_running_loop()
            while not self._ended:
                started = loop.time()
                self._pong.clear()
                await self._ws.send_str("2")
                await asyncio.wait_for(self._pong.wait(), timeout)
                await asyncio.sleep(max(0, interval - (loop.time() - started)))
        except asyncio.CancelledError:
            raise
        except Exception:
            await self._finish()

    async def _packet(self, packet):
        if packet == "3":
            self._pong.set()
        elif packet.startswith("2"):
            await self._ws.send_str("3" + packet[1:])
        elif packet == "1":
            await self._finish()
        elif packet.startswith("4"):
            await self._socket_packet(packet[1:])
        elif packet == "6":
            return  # Engine.IO noop
        else:
            raise SocketError("Unexpected Engine.IO packet")

    async def _socket_packet(self, packet):
        if not packet:
            raise SocketError("Empty Socket.IO packet")
        kind, payload = packet[0], packet[1:]
        if payload.startswith("/"):
            # The integration subscribes to the default namespace only.
            return
        if kind == "0":
            if not self.connected:
                self.connected = True
                await self._emit("connect")
        elif kind in ("1", "4"):
            await self._finish()
        elif kind == "2":
            if not self.connected:
                raise SocketError("Event before namespace connection")
            match = _EVENT.fullmatch(payload)
            if not match:
                raise SocketError("Invalid Socket.IO event")
            ack, raw = match.groups()
            try:
                data = json.loads(raw)
            except ValueError:
                raise SocketError("Invalid JSON event") from None
            if not isinstance(data, list) or not data or not isinstance(data[0], str):
                raise SocketError("Invalid Socket.IO event")
            await self._emit(data[0], *data[1:])
            if ack:
                await self._ws.send_str("43" + ack + "[]")
        elif kind == "3":
            return  # no outgoing events require acknowledgements
        else:
            raise SocketError("Unsupported Socket.IO packet")

    async def close(self, graceful=False):
        self._ended = True
        self.connected = False
        error = None
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            _, pending = await asyncio.wait(self._tasks, timeout=3)
            for task in self._tasks:
                if task.done() and not task.cancelled():
                    task.exception()
            if pending:
                error = "BackgroundTasksPending"
        if self._ws is not None and not self._ws.closed:
            if graceful:
                try:
                    await asyncio.wait_for(self._ws.send_str("41"), 2)
                except Exception:
                    error = "WebSocketCleanupFailed"
            try:
                await asyncio.wait_for(self._ws.close(), 3)
            except Exception:
                error = "WebSocketCleanupFailed"
        return error
