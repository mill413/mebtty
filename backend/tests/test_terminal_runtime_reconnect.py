import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from app.terminal.host_runtime import HostRuntime


class TerminalRuntimeReconnectTest(unittest.IsolatedAsyncioTestCase):
    async def _read_until(self, runtime: HostRuntime, marker: bytes) -> bytes:
        output = bytearray()
        reader = runtime.read()
        try:
            while marker not in output:
                output.extend(await asyncio.wait_for(anext(reader), timeout=2))
        finally:
            await reader.aclose()
        return bytes(output)

    async def test_failed_exec_does_not_publish_a_runtime(self):
        runtime = HostRuntime()
        with tempfile.TemporaryDirectory() as temp:
            missing_shell = Path(temp) / "missing-shell"
            with self.assertRaisesRegex(RuntimeError, "Could not start the terminal shell"):
                await runtime.start(str(missing_shell))
        self.assertFalse(runtime.is_alive)
        self.assertIsNone(runtime.file_identity)

    async def test_closing_a_pane_after_shell_exit_reaps_the_process_and_pty(self):
        runtime = HostRuntime()
        await runtime.start("/bin/sh")
        self.addAsyncCleanup(runtime.stop)
        pid = runtime._pid
        await runtime.write(b"exit\n")
        async with asyncio.timeout(3):
            async for _ in runtime.read():
                pass
        self.assertFalse(runtime.is_alive)
        await runtime.stop()
        self.assertIsNone(runtime._master_fd)
        with self.assertRaises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)

    async def test_output_is_buffered_without_a_websocket_reader(self):
        runtime = HostRuntime()
        await runtime.start("/bin/sh")

        try:
            await runtime.write(b"printf '__attached__\\n'\n")
            await self._read_until(runtime, b"__attached__")

            # Simulate a detached WebSocket: the PTY keeps running without a
            # consumer, and output must remain available to the next reader.
            await runtime.write(b"printf '__while_detached__\\n'\n")
            output = await self._read_until(runtime, b"__while_detached__")

            self.assertIn(b"__while_detached__", output)
            self.assertTrue(runtime.is_alive)
        finally:
            await runtime.stop()


if __name__ == "__main__":
    unittest.main()
