import asyncio
import json
import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.auth.service import create_terminal_ws_token
from app.database import Base
from app.models import Session, User
from app.terminal import ws_handler as ws
from app.terminal.host_runtime import HostRuntime
from app.terminal.manager import RuntimeManager
from app.terminal.runtime import OutputOverrun, TerminalOutput


class _Socket:
    """Exercise the real WebSocket handler without TCP or a running server."""

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.close_code = None

    async def accept(self):
        pass

    async def close(self, code=1000, reason=""):
        self.close_code = code

    async def send_bytes(self, packet):
        opcode, body = ws.decode_packet(packet)
        if opcode not in (ws.OPCODE_CWD, ws.OPCODE_STATUS):
            self.outgoing.put_nowait((opcode, body))

    async def receive_bytes(self):
        return await self.incoming.get()

    def send(self, opcode, body=b""):
        self.incoming.put_nowait(ws.encode_packet(opcode, body))

    async def receive(self):
        return await asyncio.wait_for(self.outgoing.get(), 3)


class TerminalMultiDeviceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manager = RuntimeManager()
        self.enterContext(patch.object(self.manager, "_runtimes", {}))
        self.enterContext(patch.object(self.manager, "_layouts", []))
        shell = home / "echo-lines"
        shell.write_text(
            "#!/bin/sh\n"
            "stty -echo\n"
            "printf 'ready\\n'\n"
            "while IFS= read -r line; do\n"
            '  [ "$line" = exit ] && exit 0\n'
            '  printf "%s\\n" "$line"\n'
            "done\n"
        )
        shell.chmod(0o700)
        self.runtime = await self.manager.create_runtime(
            "test", str(shell), 80, 24, cwd=str(home),
        )
        self.addAsyncCleanup(self.manager.destroy_runtime, "test")
        async with asyncio.timeout(3):
            output = bytearray()
            async for data in self.runtime.read():
                output.extend(data)
                if b"ready\r\n" in output:
                    break
        self.assertEqual(output, b"ready\r\n")

        engine = create_async_engine(f"sqlite+aiosqlite:///{home}/test.db")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.factory = async_sessionmaker(engine, expire_on_commit=False)
        self.enterContext(patch.object(ws, "async_session_factory", self.factory))
        async with self.factory() as db:
            db.add(User(id="owner", username="owner", hashed_password="test"))
            db.add(Session(id="test", user_id="owner", status="detached", cwd=str(home)))
            await db.commit()
        self.ticket = create_terminal_ws_token("owner", "test")

    async def status(self):
        async with self.factory() as db:
            return (await db.get(Session, "test")).status

    async def connect(self, offset=0):
        socket = _Socket()
        task = asyncio.create_task(ws.websocket_endpoint(socket, "test", self.ticket, offset))

        async def cleanup():
            socket.send(ws.OPCODE_CLOSE)
            await asyncio.wait_for(task, 3)

        self.addAsyncCleanup(cleanup)
        opcode, body = await socket.receive()
        self.assertEqual(opcode, ws.OPCODE_REPLAY)
        return socket, task, json.loads(body)

    async def test_independent_replay_live_output_and_last_disconnect(self):
        first, first_task, header = await self.connect()
        self.assertEqual(header, {"offset": 0, "end": 7})
        self.assertEqual(await first.receive(), (ws.OPCODE_OUTPUT, b"ready\r\n"))
        self.assertEqual(await self.status(), "running")
        first.send(ws.OPCODE_INPUT, b"one\n")
        self.assertEqual(await first.receive(), (ws.OPCODE_OUTPUT, b"one\r\n"))

        second, second_task, header = await self.connect()
        self.assertEqual(header, {"offset": 0, "end": 12})
        self.assertEqual(await second.receive(), (ws.OPCODE_OUTPUT, b"ready\r\none\r\n"))
        second.send(ws.OPCODE_INPUT, b"two\n")
        for socket in (first, second):
            self.assertEqual(await socket.receive(), (ws.OPCODE_OUTPUT, b"two\r\n"))

        first.send(ws.OPCODE_CLOSE)
        await asyncio.wait_for(first_task, 3)
        self.assertEqual(await self.status(), "running")
        second.send(ws.OPCODE_INPUT, b"three\n")
        self.assertEqual(await second.receive(), (ws.OPCODE_OUTPUT, b"three\r\n"))
        second.send(ws.OPCODE_CLOSE)
        await asyncio.wait_for(second_task, 3)
        self.assertEqual(await self.status(), "detached")
        self.assertTrue(self.runtime.is_alive)

        again, task, header = await self.connect(offset=17)
        self.assertEqual(header, {"offset": 17, "end": 24})
        self.assertEqual(await again.receive(), (ws.OPCODE_OUTPUT, b"three\r\n"))
        self.assertEqual(await self.status(), "running")
        again.send(ws.OPCODE_INPUT, b"exit\n")
        self.assertEqual(await again.receive(), (ws.OPCODE_CLOSE, b""))
        await asyncio.wait_for(task, 3)
        self.assertEqual(await self.status(), "stopped")
        self.assertIsNone(await self.manager.get_runtime("test"))
        self.assertIsNone(self.runtime._master_fd)

    async def test_last_typing_device_controls_size_and_terminal_replies(self):
        desktop, _, _ = await self.connect(7)
        phone, phone_task, _ = await self.connect(7)

        async def check_size(client, expected):
            # Wait until this client's earlier messages have reached the PTY.
            client.send(ws.OPCODE_HEARTBEAT)
            self.assertEqual(await client.receive(), (ws.OPCODE_HEARTBEAT, b""))
            self.assertEqual(os.get_terminal_size(self.runtime._master_fd), expected)

        desktop.send(ws.OPCODE_RESIZE, struct.pack("!HH", 120, 40))
        await check_size(desktop, (120, 40))
        phone.send(ws.OPCODE_RESIZE, struct.pack("!HH", 40, 30))
        phone.send(ws.OPCODE_RESIZE, struct.pack("!HH", 45, 32))
        phone.send(ws.OPCODE_TERMINAL_REPLY, b"\x1b[0n")
        await check_size(phone, (120, 40))
        desktop.send(ws.OPCODE_TERMINAL_REPLY, b"\x1b[0n")
        await check_size(desktop, (120, 40))

        # Shift+F3 has the same bytes as a cursor report. Real keystrokes
        # must never be mistaken for auto-generated query replies.
        phone.send(ws.OPCODE_INPUT, b"\x1b[1;2R")
        await check_size(phone, (45, 32))
        desktop.send(ws.OPCODE_RESIZE, struct.pack("!HH", 105, 35))
        desktop.send(ws.OPCODE_TERMINAL_REPLY, b"\x1b[?1;2c")
        await check_size(desktop, (45, 32))
        phone.send(ws.OPCODE_TERMINAL_REPLY, b"\x1b[?1;2c")
        phone.send(ws.OPCODE_INPUT, b"\n")
        for client in (desktop, phone):
            self.assertEqual(
                await client.receive(),
                (ws.OPCODE_OUTPUT, b"\x1b[0n\x1b[1;2R\x1b[?1;2c\r\n"),
            )

        phone.send(ws.OPCODE_CLOSE)
        await asyncio.wait_for(phone_task, 3)
        await check_size(desktop, (105, 35))

    async def test_split_exit_deletes_only_the_exited_pane_before_notifying_clients(self):
        parent = await self.manager.create_runtime("parent", "/bin/sh", 80, 24)
        self.addAsyncCleanup(self.manager.destroy_runtime, "parent")
        async with self.factory() as db:
            db.add(Session(id="parent", user_id="owner", status="running"))
            await db.commit()
        self.manager.group_split("parent", "test", "down")
        first, second = await self.connect(7), await self.connect(7)
        with patch.object(
            ws.SessionService, "delete_session", wraps=ws.SessionService.delete_session,
        ) as delete:
            first[0].send(ws.OPCODE_INPUT, b"exit\n")
            for socket, task, _ in (first, second):
                self.assertEqual(await socket.receive(), (ws.OPCODE_CLOSE, b"deleted"))
                async with self.factory() as db:
                    self.assertIsNone(await db.get(Session, "test"))
                    self.assertIsNotNone(await db.get(Session, "parent"))
                await asyncio.wait_for(task, 3)
            delete.assert_awaited_once()
        self.assertTrue(parent.is_alive)
        self.assertIsNone(await self.manager.get_runtime("test"))
        self.assertEqual(self.manager._layouts, [])

    async def test_explicit_delete_closes_all_devices(self):
        connections = [await self.connect(7), await self.connect(7)]
        await self.manager.destroy_runtime("test")
        for socket, task, header in connections:
            self.assertEqual(header, {"offset": 7, "end": 7})
            self.assertEqual(await socket.receive(), (ws.OPCODE_CLOSE, b"deleted"))
            await asyncio.wait_for(task, 3)
            self.assertEqual(socket.close_code, 1000)


class TerminalOutputTest(unittest.IsolatedAsyncioTestCase):
    async def test_truncated_replay_requests_one_redraw_at_the_active_size(self):
        runtime = HostRuntime()
        runtime.resize = AsyncMock()
        desktop, phone = object(), object()
        runtime.connections[desktop] = None
        await runtime.client_resize(desktop, 120, 40)
        runtime.output.append(b"x" * (TerminalOutput.MAX_BYTES + 1))
        runtime.connections[phone] = None
        await runtime.client_resize(phone, 45, 32)
        await runtime.client_resize(phone, 50, 33)
        self.assertEqual(runtime.resize.await_args_list, [call(120, 40), call(120, 40)])

    async def test_bounded_replay_and_slow_reader(self):
        output = TerminalOutput()
        output.append(b"abc")
        slow = output.read()
        self.assertEqual(await anext(slow), b"abc")
        latest = b"x" * output.MAX_BYTES
        output.append(b"discard" + latest)
        self.assertEqual(output.snapshot(0), (10, latest))
        self.assertEqual(output.snapshot(10 + len(latest) + 1), (10, latest))
        with self.assertRaises(OutputOverrun):
            await anext(slow)
        runtime = HostRuntime()
        runtime.output = output
        client = _Socket()
        output.close()
        await ws._runtime_reader(client, runtime, 3)
        opcode, body = await client.receive()
        self.assertEqual(opcode, ws.OPCODE_REPLAY)
        self.assertEqual(json.loads(body), {"offset": 10, "end": 10 + len(latest)})
        self.assertEqual(await client.receive(), (ws.OPCODE_OUTPUT, latest))

    async def test_live_output_during_handshake_is_sent_separately(self):
        runtime = HostRuntime()
        runtime.output.append(b"old")

        class Socket(_Socket):
            async def send_bytes(self, packet):
                await super().send_bytes(packet)
                if packet[0] == ws.OPCODE_REPLAY:
                    runtime.output.append(b"live")
                    runtime.output.close()

        client = Socket()
        await ws._runtime_reader(client, runtime, 1)
        opcode, body = await client.receive()
        self.assertEqual(opcode, ws.OPCODE_REPLAY)
        self.assertEqual(json.loads(body), {"offset": 1, "end": 3})
        self.assertEqual(await client.receive(), (ws.OPCODE_OUTPUT, b"ld"))
        self.assertEqual(await client.receive(), (ws.OPCODE_OUTPUT, b"live"))
