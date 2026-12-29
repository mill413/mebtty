import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app.terminal.host_runtime import HostRuntime
from app.terminal.manager import RuntimeManager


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

    async def test_bundled_server_restores_library_path_for_host_shells(self):
        for original in (None, "/opt/host/lib"):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as directory:
                shell = Path(directory) / "show-library-path"
                shell.write_text(
                    "#!/bin/sh\n"
                    'echo "${LD_LIBRARY_PATH-unset}|${LD_LIBRARY_PATH_ORIG-unset}|done"\n'
                )
                shell.chmod(0o700)
                runtime = HostRuntime()
                self.addAsyncCleanup(runtime.stop)
                with (
                    patch("sys._MEIPASS", "/tmp/bundle", create=True),
                    patch.dict(os.environ, LD_LIBRARY_PATH="/tmp/bundle"),
                ):
                    os.environ.pop("LD_LIBRARY_PATH_ORIG", None)
                    if original is not None:
                        os.environ["LD_LIBRARY_PATH_ORIG"] = original
                    await runtime.start(str(shell), cwd=directory)
                    self.assertEqual(os.environ["LD_LIBRARY_PATH"], "/tmp/bundle")
                output = await self._read_until(runtime, b"done")
                self.assertEqual(output.decode().strip(), f"{original or 'unset'}|unset|done")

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

    async def test_detached_exit_releases_the_pty_without_waiting_for_a_browser(self):
        manager = RuntimeManager()
        self.enterContext(patch.object(manager, "_runtimes", {}))
        self.enterContext(patch.object(manager, "_layouts", []))
        runtime = await manager.create_runtime("detached", "/bin/sh", 80, 24)
        self.addAsyncCleanup(runtime.stop)
        await runtime.write(b"exit\n")
        async with asyncio.timeout(3):
            while runtime._master_fd is not None:
                await asyncio.sleep(0.01)
        self.assertIsNone(await manager.get_runtime("detached"))
        self.assertIsNone(runtime._pid)

        replacement = await manager.create_runtime("detached", "/bin/sh", 80, 24)
        self.addAsyncCleanup(manager.destroy_runtime, "detached")
        await manager.reap_exited("detached", runtime)
        self.assertTrue(replacement.is_alive)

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
