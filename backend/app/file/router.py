import asyncio
import os
import pathlib
from datetime import datetime, timezone
from urllib.parse import quote_from_bytes, urlencode
from uuid import UUID

import aiofiles
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.auth.service import create_file_download_token, decode_token
from app.config import settings
from app.database import get_db
from app.file.runner import CHUNK_SIZE, WORKER_TIMEOUT, file_worker, inactive_terminal, run_file_operation
from app.local_users import TerminalFileIdentity
from app.models import Session, User
from app.terminal.manager import RuntimeManager

router = APIRouter(prefix="/api/files", tags=["files"])


class FileTarget(BaseModel):
    session_id: str
    path: str = Field(max_length=4096)


class FileWriteRequest(FileTarget):
    content: str = Field(max_length=2 * 1024 * 1024)
    mtime: float | None = None


async def _require_owned_session(db: AsyncSession, user_id: str, session_id: str) -> Session:
    session = await db.get(Session, session_id)
    if session is None or session.user_id != user_id:
        raise HTTPException(status_code=404, detail="Terminal session not found")
    return session


async def _require_terminal_identity(db: AsyncSession, user_id: str, session_id: str) -> TerminalFileIdentity:
    session = await _require_owned_session(db, user_id, session_id)
    identity = RuntimeManager().file_identity(session_id)
    if identity is None or identity.user.username != session.local_user:
        raise inactive_terminal()
    return identity


# These endpoints manage MebTTY's own uploads, not the local filesystem browser.
def _session_upload_dir(user_id: str, session_id: str) -> pathlib.Path:
    try:
        if str(UUID(user_id)) != user_id or str(UUID(session_id)) != session_id:
            raise ValueError("Noncanonical ID")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid upload session") from None
    base = pathlib.Path(settings.UPLOAD_DIR).resolve()
    target = base / user_id / session_id
    if target.resolve() != target:
        raise HTTPException(status_code=403, detail="Invalid upload directory")
    return target


def _validate_child_name(name: str, field: str = "name") -> str:
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        raise HTTPException(status_code=400, detail=f"Invalid {field}")
    if pathlib.PurePath(name).name != name:
        raise HTTPException(status_code=400, detail=f"Invalid {field}")
    return name


@router.post("/upload")
async def upload_file(
    session_id: str = Form(...),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_owned_session(db, current_user.id, session_id)
    dest_dir = _session_upload_dir(current_user.id, session_id)
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    filename = _validate_child_name(file.filename, "filename")
    file_path = dest_dir / filename
    size = 0

    if file.size is None or file.size > settings.MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail="Uploaded file is too large")
    try:
        async with aiofiles.open(file_path, "xb") as f:
            while chunk := await file.read(CHUNK_SIZE):
                await f.write(chunk)
                size += len(chunk)
    except FileExistsError:
        raise HTTPException(status_code=409, detail="Upload already exists") from None
    return {"filename": filename, "size": size}


@router.get("/download")
async def download_file(
    session_id: str = Query(...),
    path: str = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_owned_session(db, current_user.id, session_id)
    name = _validate_child_name(path, "filename")
    target = _session_upload_dir(current_user.id, session_id) / name
    if target.is_symlink() or not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return FileResponse(path=str(target), filename=target.name, media_type="application/octet-stream")


@router.get("/list")
async def list_files(
    session_id: str = Query(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _require_owned_session(db, current_user.id, session_id)
    session_dir = _session_upload_dir(current_user.id, session_id)
    if not session_dir.is_dir():
        return []

    files = []
    for entry in session_dir.iterdir():
        if not entry.is_symlink() and entry.is_file():
            stat = entry.stat()
            files.append({
                "filename": entry.name,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            })
    return files


# All browser I/O (including opening files for downloads) happens in the worker.
@router.get("/browse")
async def browse_directory(
    session_id: str = Query(...),
    path: str = Query("", max_length=4096),
    show_hidden: bool = Query(False),
    select_file: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, session_id)
    return await run_file_operation(
        identity, "browse", path, session_id=session_id, show_hidden=show_hidden, select_file=select_file,
    )


@router.get("/read")
async def read_text_file(
    session_id: str = Query(...),
    path: str = Query(..., max_length=4096),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, session_id)
    return await run_file_operation(identity, "read", path, session_id=session_id)


@router.put("/write")
async def write_text_file(
    body: FileWriteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, body.session_id)
    return await run_file_operation(identity, "write", body.path, session_id=body.session_id, content=body.content, mtime=body.mtime)


@router.post("/upload-browse")
async def upload_to_browse_dir(
    session_id: str = Form(...),
    target_dir: str = Form("", max_length=4096),
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, session_id)
    name = _validate_child_name(file.filename, "filename")
    if file.size is None or file.size > settings.MAX_UPLOAD_SIZE:
        raise HTTPException(status_code=413, detail="Uploaded file is too large")
    return await run_file_operation(
        identity, "upload", target_dir, session_id=session_id, upload=file, name=name,
        size=file.size, max_upload_size=settings.MAX_UPLOAD_SIZE,
    )


@router.post("/mkdir")
async def create_directory(
    session_id: str = Form(...),
    path: str = Form("", max_length=4096),
    name: str = Form(..., max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, session_id)
    return await run_file_operation(identity, "mkdir", path, session_id=session_id, name=name)


@router.post("/rename")
async def rename_file(
    session_id: str = Form(...),
    path: str = Form(..., max_length=4096),
    new_name: str = Form(..., max_length=255),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, session_id)
    return await run_file_operation(identity, "rename", path, session_id=session_id, new_name=new_name)


@router.post("/delete")
async def delete_file(
    session_id: str = Form(...),
    path: str = Form(..., max_length=4096),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, session_id)
    return await run_file_operation(identity, "delete", path, session_id=session_id)


@router.post("/download-browse-ticket")
async def create_browse_download_ticket(
    body: FileTarget,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    identity = await _require_terminal_identity(db, current_user.id, body.session_id)
    await run_file_operation(identity, "stat", body.path, session_id=body.session_id)
    token = create_file_download_token(current_user.id, body.session_id, identity.generation, body.path)
    relative_url = "download-browse?" + urlencode({"token": token})
    return {"url": "/api/files/" + relative_url, "relative_url": relative_url}


class _FileDownload(Response):
    def __init__(self, identity: TerminalFileIdentity, session_id: str, path: str, byte_range: str | None):
        super().__init__()
        self.identity = identity
        self.session_id = session_id
        self.path = path
        self.byte_range = byte_range

    async def __call__(self, scope, receive, send) -> None:
        async with file_worker(self.identity, "download", self.path, session_id=self.session_id, range=self.byte_range) as (data, pipe):
            length = data["length"]
            headers = {
                "Content-Length": str(length),
                "Content-Disposition": "attachment; filename*=UTF-8''" + quote_from_bytes(os.fsencode(data["name"]), safe=""),
                "Accept-Ranges": "bytes",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "Cache-Control": "private, no-store",
            }
            if self.byte_range is not None:
                offset = data["offset"]
                headers["Content-Range"] = f"bytes {offset}-{offset + length - 1}/{data['size']}"

            async def stream():
                remaining = length
                while remaining:
                    chunk = await asyncio.wait_for(pipe.read(min(CHUNK_SIZE, remaining)), WORKER_TIMEOUT)
                    if not chunk:
                        raise OSError("File download ended before all bytes were sent")
                    remaining -= len(chunk)
                    yield chunk

            mime = data["mime"]
            if not mime.startswith("image/"):
                mime = "application/octet-stream"
            response = StreamingResponse(
                stream(), status_code=206 if self.byte_range is not None else 200,
                media_type=mime, headers=headers,
            )
            await response(scope, receive, send)


@router.get("/download-browse", response_class=StreamingResponse)
async def download_from_browse(
    request: Request,
    token: str = Query(...),
    db: AsyncSession = Depends(get_db),
):
    try:
        payload = decode_token(token)
        if payload.get("type") != "file_download":
            raise ValueError("Invalid download ticket type")
        user_id, session_id, generation, path = (payload[key] for key in ("sub", "sid", "generation", "path"))
        if not all(isinstance(value, str) and value for value in (user_id, session_id, generation, path)):
            raise ValueError("Incomplete download ticket")
    except (KeyError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid file download ticket") from None

    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="Authentication required")
    identity = await _require_terminal_identity(db, user_id, session_id)
    if generation != identity.generation:
        raise HTTPException(status_code=401, detail="File download ticket has expired")
    return _FileDownload(identity, session_id, path, request.headers.get("range"))
