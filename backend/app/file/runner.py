"""Run one filesystem request in a process with the terminal user's credentials."""

import asyncio
import json
import logging
import os
import subprocess
import sys
from contextlib import asynccontextmanager, suppress
from functools import cache
from pathlib import Path

from anyio import CancelScope
from fastapi import HTTPException, UploadFile

from app.config import settings
from app.local_users import TerminalFileIdentity
from app.terminal.manager import RuntimeManager

logger = logging.getLogger(__name__)

WORKER_ARG = "--mebtty-file-worker"
CHUNK_SIZE = 256 * 1024
MAX_REPLY_SIZE = 16 * 1024 * 1024
WORKER_TIMEOUT = 30
_worker_slots = asyncio.Semaphore(8)


def inactive_terminal() -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"code": "file_session_inactive", "message": "No live authenticated terminal session"},
    )


@cache
def _worker_command() -> tuple[str, ...]:
    if getattr(sys, "frozen", False):
        return sys.executable, WORKER_ARG
    # The service's source directory may not be readable by the terminal user.
    # Pass trusted stdlib-only code to an isolated interpreter, not user input.
    code = Path(__file__).with_name("worker.py").read_text(encoding="utf-8")
    return os.path.realpath(sys.executable), "-I", "-B", "-c", code


def _worker_credentials(identity: TerminalFileIdentity) -> dict:
    user = identity.user
    if user.uid <= 0:
        raise HTTPException(status_code=403, detail="Local file access requires an unprivileged user")
    if os.geteuid() == 0:
        return {"user": user.uid, "group": user.gid, "extra_groups": identity.groups}
    if (
        os.getresuid() != (user.uid,) * 3
        or os.getresgid() != (user.gid,) * 3
        or sorted(os.getgroups()) != sorted(identity.groups)
    ):
        raise HTTPException(status_code=403, detail="Cannot use the terminal user's file permissions")
    return {}


async def _send_request(writer: asyncio.StreamWriter, request: dict, upload: UploadFile | None) -> None:
    try:
        writer.write(json.dumps(request).encode("utf-8") + b"\n")
        await writer.drain()
        if upload is not None:
            while chunk := await upload.read(CHUNK_SIZE):
                writer.write(chunk)
                await writer.drain()
    except (BrokenPipeError, ConnectionResetError):
        # A rejected request can receive its reply before the worker reads the upload.
        pass
    finally:
        writer.close()


async def _wait_worker(process: subprocess.Popen, reader: asyncio.StreamReader | None) -> None:
    # Drain even on a disconnected download so a paused pipe cannot hold up wait().
    async with asyncio.timeout(2):
        if reader is not None:
            while await reader.read(CHUNK_SIZE):
                pass
        await asyncio.to_thread(process.wait, timeout=2)


async def _finish_worker(process: subprocess.Popen, reader: asyncio.StreamReader | None, completed: bool) -> None:
    if process.poll() is not None:
        return
    if completed:
        # Give the bundled bootloader a chance to clean up its extracted files.
        try:
            await _wait_worker(process, reader)
            return
        except (TimeoutError, subprocess.TimeoutExpired):
            pass
    with suppress(ProcessLookupError):
        process.terminate()
    try:
        await _wait_worker(process, reader)
    except (TimeoutError, subprocess.TimeoutExpired):
        with suppress(ProcessLookupError):
            process.kill()
        with suppress(TimeoutError, subprocess.TimeoutExpired):
            await _wait_worker(process, reader)


@asynccontextmanager
async def file_worker(
    identity: TerminalFileIdentity,
    op: str,
    path: str,
    *,
    session_id: str | None = None,
    upload: UploadFile | None = None,
    **fields,
):
    credentials = _worker_credentials(identity)
    user = identity.user
    request = {
        "op": op,
        "path": path,
        "root": settings.BROWSE_ROOT,
        "home": user.home,
        "uid": user.uid,
        "gid": user.gid,
        "groups": identity.groups,
        **fields,
    }
    env = {"PATH": os.defpath, "LC_ALL": "C.UTF-8"}
    if getattr(sys, "frozen", False):
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    try:
        async with asyncio.timeout(WORKER_TIMEOUT):
            await _worker_slots.acquire()
    except TimeoutError as exc:
        raise HTTPException(status_code=503, detail="File browser is busy") from exc

    process = None
    reader = None
    read_transport = None
    write_transport = None
    completed = False
    try:
        # A queued request must still belong to the same live terminal at launch.
        if session_id is not None and RuntimeManager().file_identity(session_id) is not identity:
            raise inactive_terminal()
        try:
            # uvloop doesn't expose Popen's credential arguments through
            # create_subprocess_exec. Popen sets them in the child before exec;
            # the active loop still drives both pipes asynchronously.
            process = subprocess.Popen(
                _worker_command(), cwd="/", env=env, umask=0o022,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                close_fds=True, **credentials,
            )
            loop = asyncio.get_running_loop()
            async with asyncio.timeout(WORKER_TIMEOUT):
                reply_reader = asyncio.StreamReader(limit=64 * 1024 if op == "download" else MAX_REPLY_SIZE)
                read_transport, _ = await loop.connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reply_reader), process.stdout,
                )
                reader = reply_reader
                write_transport, protocol = await loop.connect_write_pipe(asyncio.streams.FlowControlMixin, process.stdin)
                writer = asyncio.StreamWriter(write_transport, protocol, None, loop)
                await _send_request(writer, request, upload)
                reply = json.loads(await reader.readline())
            if not isinstance(reply, dict) or not isinstance(reply.get("ok"), bool):
                raise ValueError("Invalid file worker reply")
        except TimeoutError as exc:
            raise HTTPException(status_code=504, detail="File operation timed out") from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail="Cannot start the terminal user's file worker") from exc
        except (OSError, ValueError):
            logger.warning("File worker failed during %s", op, exc_info=True)
            raise HTTPException(status_code=500, detail="File worker could not complete the operation") from None

        if not reply["ok"]:
            completed = True
            status = reply.get("status")
            if status not in {400, 403, 404, 409, 413, 415, 416, 500, 501, 507}:
                status = 500
            size = reply.get("size")
            headers = {"Content-Range": f"bytes */{size}"} if status == 416 and isinstance(size, int) else None
            raise HTTPException(status_code=status, detail=reply.get("detail", "File operation failed"), headers=headers)
        yield reply["data"], reader
        completed = True
    finally:
        try:
            if process is not None:
                if write_transport is None:
                    process.stdin.close()
                else:
                    write_transport.close()
                try:
                    with CancelScope(shield=True):
                        await _finish_worker(process, reader, completed)
                finally:
                    if read_transport is None:
                        process.stdout.close()
                    else:
                        read_transport.close()
        finally:
            _worker_slots.release()


async def run_file_operation(identity: TerminalFileIdentity, op: str, path: str, **fields) -> dict:
    async with file_worker(identity, op, path, **fields) as (data, _):
        return data
