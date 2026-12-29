import asyncio
import json
import logging
import struct

from fastapi import WebSocket, WebSocketDisconnect

from app.auth.service import decode_token
from app.database import async_session_factory
from app.models import Session, User
from app.session.service import SessionService
from app.terminal.manager import RuntimeManager
from app.terminal.runtime import OutputOverrun, Runtime

logger = logging.getLogger(__name__)

# Opcodes
OPCODE_INPUT = 0x01
OPCODE_OUTPUT = 0x02
OPCODE_RESIZE = 0x03
OPCODE_HEARTBEAT = 0x04
OPCODE_CLOSE = 0x05
OPCODE_ERROR = 0x06
OPCODE_CWD = 0x07
OPCODE_STATUS = 0x08
OPCODE_REPLAY = 0x09
OPCODE_TERMINAL_REPLY = 0x0A


def encode_packet(opcode: int, payload: bytes) -> bytes:
    """Encode a packet: [opcode(1 byte)][length(4 bytes big-endian)][payload]."""
    header = struct.pack("!BI", opcode, len(payload))
    return header + payload


def decode_packet(data: bytes) -> tuple[int, bytes]:
    """Decode a packet, returning (opcode, payload)."""
    if len(data) < 5:
        raise ValueError("Packet too short: need at least 5 bytes")
    opcode, length = struct.unpack("!BI", data[:5])
    payload = data[5 : 5 + length]
    if len(payload) != length:
        raise ValueError(
            f"Packet payload mismatch: expected {length} bytes, got {len(payload)}"
        )
    return opcode, payload


async def _authorize_terminal_ws(session_id: str, ticket: str | None) -> bool:
    if not ticket:
        return False

    try:
        payload = decode_token(ticket)
    except ValueError:
        return False

    if payload.get("type") != "terminal_ws" or payload.get("sid") != session_id:
        return False

    user_id = payload.get("sub")
    if not user_id:
        return False

    async with async_session_factory() as db:
        session = await db.get(Session, session_id)
        if session is None or session.user_id != user_id:
            return False

        user = await db.get(User, user_id)
        return bool(user and user.is_active)


async def _update_connection_status(runtime: Runtime, session_id: str) -> None:
    # Serialize writes for a fast disconnect/reattach and use the latest count.
    async with runtime.connection_lock:
        if await RuntimeManager().get_runtime(session_id) is not runtime:
            return
        status = "running" if runtime.connections else "detached"
        if not runtime.is_alive:
            status = "stopped"
        try:
            async with async_session_factory() as db:
                await SessionService.update_session_status(db, session_id, status)
        except Exception:
            logger.warning("Failed to mark session '%s' %s", session_id, status, exc_info=True)


async def _close_exited_pane(runtime: Runtime, session_id: str) -> None:
    # A split pane closes on shell exit. Do this once on the server before
    # notifying any viewers, while standalone tabs keep their stopped history.
    manager = RuntimeManager()
    async with runtime.connection_lock:
        if (
            await manager.get_runtime(session_id) is not runtime
            or not manager.is_split_pane(session_id)
        ):
            return
        try:
            async with async_session_factory() as db:
                await SessionService.delete_session(db, session_id)
        except Exception:
            logger.exception("Failed to remove exited split pane '%s'", session_id)
            return
        if await manager.get_runtime(session_id) is runtime:
            await manager.destroy_runtime(session_id)


async def websocket_endpoint(
    websocket: WebSocket, session_id: str, ticket: str | None, offset: int = 0,
) -> None:
    if not await _authorize_terminal_ws(session_id, ticket):
        await websocket.close(code=1008, reason="Unauthorized")
        logger.warning("WebSocket rejected: unauthorized session '%s'", session_id)
        return

    await websocket.accept()

    manager = RuntimeManager()
    runtime = await manager.get_runtime(session_id)

    if runtime is None or not runtime.is_alive:
        error_msg = f"No active runtime found for session '{session_id}'"
        error_packet = encode_packet(OPCODE_ERROR, error_msg.encode("utf-8"))
        await websocket.send_bytes(error_packet)
        await websocket.close(code=4001, reason=error_msg)
        logger.warning("WebSocket rejected: %s", error_msg)
        return

    logger.info("WebSocket connected for session '%s'", session_id)

    runtime.connections[websocket] = None
    try:
        if len(runtime.connections) == 1:
            await _update_connection_status(runtime, session_id)

        reader_task = asyncio.create_task(_runtime_reader(websocket, runtime, offset))
        writer_task = asyncio.create_task(_websocket_reader(websocket, runtime, session_id))
        status_task = asyncio.create_task(_status_watcher(websocket, runtime, session_id))
        tasks = [reader_task, writer_task, status_task]
        try:
            # A process may exit before its last PTY bytes have been drained.
            # Let the output reader, not the status poll, signal EOF.
            done, _ = await asyncio.wait(
                [reader_task, writer_task], return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            task.result()

        # Terminal exit and explicit deletion are final for every client.
        if writer_task not in done and not runtime.is_alive:
            await _close_exited_pane(runtime, session_id)
            deleted = await manager.get_runtime(session_id) is not runtime
            await websocket.send_bytes(encode_packet(OPCODE_CLOSE, b"deleted" if deleted else b""))
            await websocket.close()
    except OutputOverrun:
        # Reconnect with a new replay header instead of silently losing bytes.
        await websocket.close(code=1013, reason="Terminal output buffer exceeded")
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("Error in WebSocket handler for session '%s'", session_id)
    finally:
        await runtime.detach_client(websocket)
        if not runtime.connections:
            await _update_connection_status(runtime, session_id)
            await manager.reap_exited(session_id, runtime)


async def _runtime_reader(websocket: WebSocket, runtime: Runtime, offset: int) -> None:
    start, replay = runtime.output.snapshot(offset)
    end = start + len(replay)
    header = json.dumps({"offset": start, "end": end}, separators=(",", ":")).encode()
    await websocket.send_bytes(encode_packet(OPCODE_REPLAY, header))
    if replay:
        await websocket.send_bytes(encode_packet(OPCODE_OUTPUT, replay))
        del replay
    async for data in runtime.read(end):
        await websocket.send_bytes(encode_packet(OPCODE_OUTPUT, data))


async def _status_watcher(websocket: WebSocket, runtime, session_id: str) -> None:
    last_cwd: str | None = None
    last_status: dict[str, str] | None = None
    try:
        while runtime.is_alive:
            cwd = runtime.current_cwd()
            if cwd and cwd != last_cwd:
                last_cwd = cwd
                packet = encode_packet(OPCODE_CWD, cwd.encode("utf-8"))
                await websocket.send_bytes(packet)
                await _persist_session_cwd(session_id, cwd)

            status = {
                "cwd": cwd or "",
                "username": runtime.current_username() or "",
                "process": runtime.current_process_name() or "",
            }
            if status != last_status:
                last_status = status
                packet = encode_packet(
                    OPCODE_STATUS,
                    json.dumps(status, separators=(",", ":")).encode("utf-8"),
                )
                await websocket.send_bytes(packet)
            await asyncio.sleep(1)
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected while watching status for session '%s'", session_id)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Error watching status for session '%s'", session_id)


async def _persist_session_cwd(session_id: str, cwd: str) -> None:
    try:
        async with async_session_factory() as db:
            session = await db.get(Session, session_id)
            if session is not None and session.cwd != cwd:
                session.cwd = cwd
                await db.commit()
    except Exception:
        logger.debug("Failed to persist cwd for session '%s'", session_id, exc_info=True)


async def _websocket_reader(websocket: WebSocket, runtime, session_id: str) -> None:
    """Read from websocket and forward to runtime."""
    try:
        while True:
            data = await websocket.receive_bytes()
            opcode, payload = decode_packet(data)

            if opcode in (OPCODE_INPUT, OPCODE_TERMINAL_REPLY):
                await runtime.client_input(
                    websocket, payload, reply=opcode == OPCODE_TERMINAL_REPLY,
                )
            elif opcode == OPCODE_RESIZE:
                if len(payload) >= 4:
                    cols, rows = struct.unpack("!HH", payload[:4])
                    await runtime.client_resize(websocket, cols, rows)
                else:
                    logger.warning("Invalid RESIZE payload for session '%s'", session_id)
            elif opcode == OPCODE_HEARTBEAT:
                heartbeat_response = encode_packet(OPCODE_HEARTBEAT, payload)
                await websocket.send_bytes(heartbeat_response)
            elif opcode == OPCODE_CLOSE:
                logger.info("Received CLOSE for session '%s'", session_id)
                break
            else:
                logger.warning(
                    "Unknown opcode 0x%02x from session '%s'", opcode, session_id
                )
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected while reading for session '%s'", session_id)
