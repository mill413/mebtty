"""One-request, unprivileged Linux file worker (standalone or bundled).

The caller must exec trusted code with the target credentials, a sanitized
environment, cwd=/ and close_fds=True. The input is one UTF-8 JSON line, then
for upload exactly `size` bytes and EOF. The output is one JSON line, then on
successful download exactly `data.length` bytes. A failure after that line
ends the stream with a nonzero exit code, not a second JSON line.

Resolution is relative to a pinned root via openat2 (Linux 5.6+ on 64-bit
x86 or ARM). A configured root itself cannot use symlinks. Below it, relative
symlinks must remain beneath it and cannot cross mounts. With no configured
root, ordinary symlinks and mounts are allowed. Request paths never follow
proc-style magic links. Parent directories are authorized when opened; the
subsequent operations address those same directory objects even if renamed.
"""

import codecs
import ctypes
import errno
import json
import math
import mimetypes
import os
import posixpath
import re
import stat
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone


MAX_TEXT_FILE_SIZE = 2 * 1024 * 1024
MAX_HEADER_SIZE = 16 * 1024 * 1024
_CHUNK_SIZE = 256 * 1024
_MAX_BROWSE_ENTRIES = 10_000
_MAX_TEXT_SAMPLES = 64
_MAX_DELETE_DEPTH = 128
_O_PATH = os.O_PATH | os.O_CLOEXEC
_O_DIRECTORY = os.O_DIRECTORY | os.O_CLOEXEC
_O_DATA = os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOCTTY
_NO_XDEV = 0x01
_NO_MAGICLINKS = 0x02
_NO_SYMLINKS = 0x04
_BENEATH = 0x08
_IN_ROOT = 0x10
_AT_SYMLINK_FOLLOW = 0x400
_PROC_SUPER_MAGIC = 0x9FA0
_BINARY_MIME = "application/octet-stream"
_ACTIVE_MIME = {
    "application/ecmascript", "application/javascript", "application/pdf",
    "application/xhtml+xml", "application/xml", "image/svg+xml",
    "text/ecmascript", "text/html", "text/javascript", "text/xml",
}
_TEXT_MIME = {
    "application/javascript", "application/json", "application/toml",
    "application/xml", "application/x-sh", "application/x-yaml", "image/svg+xml",
}
_TEXT_EXTENSIONS = {
    ".bashrc", ".conf", ".css", ".csv", ".env", ".fish", ".gitignore", ".html",
    ".ini", ".js", ".json", ".jsx", ".log", ".lua", ".md", ".py", ".rs", ".sh",
    ".toml", ".ts", ".tsx", ".txt", ".vue", ".xml", ".yaml", ".yml", ".zsh",
}
_RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)", re.IGNORECASE | re.ASCII)


class _RequestError(Exception):
    def __init__(self, status, detail, **fields):
        super().__init__(detail)
        self.response = {"ok": False, "status": status, "detail": detail, **fields}


class _OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64),
                ("resolve", ctypes.c_uint64)]


class _CapHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]


class _CapData(ctypes.Structure):
    _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32),
                ("inheritable", ctypes.c_uint32)]


class _Linux:
    def __init__(self):
        numbers = {"x86_64": (437, 316, 125), "aarch64": (437, 276, 90)}
        machine = os.uname().machine
        if machine not in numbers or ctypes.sizeof(ctypes.c_void_p) != 8:
            raise _RequestError(501, "Unsupported file worker architecture")
        self.open_nr, self.rename_nr, self.capget_nr = numbers[machine]
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.syscall.restype = ctypes.c_long
        self.libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
        self.libc.prctl.restype = ctypes.c_int
        self.libc.fstatfs.argtypes = [ctypes.c_int, ctypes.c_void_p]
        self.libc.fstatfs.restype = ctypes.c_int
        self.libc.linkat.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                                     ctypes.c_char_p, ctypes.c_int]
        self.libc.linkat.restype = ctypes.c_int

    @staticmethod
    def checked(result):
        if result < 0:
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number))
        return result

    def syscall(self, number, *args):
        return self.checked(self.libc.syscall(ctypes.c_long(number), *args))

    def restrict(self):
        self.checked(self.libc.prctl(38, 1, 0, 0, 0))  # PR_SET_NO_NEW_PRIVS
        header = _CapHeader(0x20080522, 0)  # Linux capability ABI v3
        data = (_CapData * 2)()
        self.syscall(self.capget_nr, ctypes.byref(header), ctypes.byref(data))
        if any(entry.permitted or entry.effective for entry in data):
            raise _RequestError(403, "Unexpected file worker capabilities")

    def open(self, fd, path, flags, resolve):
        how = _OpenHow(flags, 0, resolve)
        encoded = ctypes.c_char_p(os.fsencode(path))
        for attempt in range(3):
            try:
                return self.syscall(self.open_nr, ctypes.c_int(fd), encoded,
                                    ctypes.byref(how), ctypes.c_size_t(ctypes.sizeof(how)))
            except OSError as error:
                if error.errno != errno.EAGAIN or attempt == 2:
                    raise

    def proc_fds(self, system_root):
        # Only this verified procfs directory, never a user-selected path, can
        # be used to turn an O_PATH regular-file pin into a read/write FD.
        resolve = _BENEATH | _NO_MAGICLINKS
        with _closed(self.open(system_root, "proc", _O_PATH | os.O_DIRECTORY,
                               resolve | _NO_SYMLINKS)) as proc:
            # f_type is the first native long in struct statfs on these ABIs.
            result = (ctypes.c_long * 32)()
            self.checked(self.libc.fstatfs(proc, ctypes.byref(result)))
            if result[0] != _PROC_SUPER_MAGIC:
                raise _RequestError(501, "File worker needs procfs")
            return self.open(proc, "self/fd", _O_PATH | os.O_DIRECTORY,
                             resolve | _NO_XDEV)

    def rename(self, fd, name, new_name):
        self.syscall(self.rename_nr, ctypes.c_int(fd), ctypes.c_char_p(os.fsencode(name)),
                     ctypes.c_int(fd), ctypes.c_char_p(os.fsencode(new_name)),
                     ctypes.c_uint(1))  # RENAME_NOREPLACE

    def publish_upload(self, proc_fds, temporary, directory, name):
        # O_TMPFILE has no pathname. Follow only our own kernel-generated FD
        # reference so linkat can publish it without CAP_DAC_READ_SEARCH.
        self.checked(self.libc.linkat(proc_fds, str(temporary).encode("ascii"), directory,
                                      os.fsencode(name), _AT_SYMLINK_FOLLOW))


@contextmanager
def _closed(fd):
    try:
        yield fd
    finally:
        os.close(fd)


def _id_valid(value):
    return type(value) is int and 0 <= value < 2**32 - 1


def _verify_identity(request):
    uid, gid, groups = (request.get(key) for key in ("uid", "gid", "groups"))
    if (not _id_valid(uid) or uid == 0 or not _id_valid(gid)
            or not isinstance(groups, list) or not all(map(_id_valid, groups))
            or os.getresuid() != (uid, uid, uid) or os.getresgid() != (gid, gid, gid)
            or sorted(os.getgroups()) != sorted(groups)):
        raise _RequestError(403, "Unexpected file worker identity")


def _path_string(value, detail="Invalid path"):
    if not isinstance(value, str) or "\x00" in value:
        raise _RequestError(400, detail)
    try:
        os.fsencode(value)
    except UnicodeError:
        raise _RequestError(400, detail) from None
    return value


def _child_name(request, key, field=None):
    detail = f"Invalid {field or key}"
    value = _path_string(request.get(key), detail)
    if value in {"", ".", ".."} or "/" in value or "\\" in value:
        raise _RequestError(400, detail)
    return value


def _absolute(path):
    # Linux treats multiple leading slashes as one; posixpath preserves //.
    return posixpath.normpath("/" + path.lstrip("/"))


def _same_inode(first, second):
    return (first.st_dev, first.st_ino) == (second.st_dev, second.st_ino)


class _Filesystem:
    def __init__(self, linux, root_fd, proc_fds, root, home):
        self.linux = linux
        self.root_fd = root_fd
        self.proc_fds = proc_fds
        self.root = root or "/"
        self.restricted = bool(root)
        self.home = home
        self.resolve = _NO_MAGICLINKS | (_BENEATH | _NO_XDEV if root else _IN_ROOT)

    def contains(self, path):
        return self.root == "/" or path == self.root or path.startswith(self.root + "/")

    def path(self, raw, *, allow_empty=False):
        if not raw:
            if not allow_empty:
                raise _RequestError(400, "Invalid path")
            return self.home if self.contains(self.home) else self.root
        base = self.root if self.restricted else self.home
        result = _absolute(posixpath.join(base, raw))
        if not self.contains(result):
            raise _RequestError(403, "Path is outside the file browser root")
        return result

    def open(self, path, flags):
        relative = path[len(self.root):].lstrip("/") or "."
        return self.linux.open(self.root_fd, relative, flags, self.resolve)

    def parent(self, path):
        if path == self.root or path == "/":
            raise _RequestError(403, "Cannot modify the file browser root")
        directory, name = posixpath.split(path)
        return self.open(directory, _O_PATH | os.O_DIRECTORY), name

    @contextmanager
    def regular(self, path, flags):
        with _closed(self.open(path, _O_PATH)) as pin:
            info = os.fstat(pin)
            if not stat.S_ISREG(info.st_mode):
                raise _RequestError(404, "File not found")
            with _closed(self.data_fd(pin, flags)) as fd:
                current = os.fstat(fd)
                if not _same_inode(info, current) or not stat.S_ISREG(current.st_mode):
                    raise _RequestError(409, "File changed on disk")
                yield fd, current

    def data_fd(self, pin, flags):
        # Call only after fstat on a live O_PATH FD has verified a regular file.
        return os.open(str(pin), flags | _O_DATA, dir_fd=self.proc_fds)

    def accessible(self, pin, mode):
        # All real/effective IDs agree; this check includes Linux ACLs.
        return os.access(str(pin), mode, dir_fd=self.proc_fds)


@contextmanager
def _filesystem(linux, request):
    home = _path_string(request.get("home"), "Invalid home directory")
    root = _path_string(request.get("root"), "Invalid file browser root")
    if not home.startswith("/"):
        raise _RequestError(400, "Invalid home directory")
    if root and not root.startswith("/"):
        raise _RequestError(400, "Invalid file browser root")
    home = _absolute(home)
    root = _absolute(root) if root else "/"
    if root == "/":
        root = ""  # A configured / has the same boundary as an unset root.
    with _closed(os.open("/", _O_DIRECTORY | os.O_PATH | os.O_NOFOLLOW)) as system_root:
        with _closed(linux.proc_fds(system_root)) as proc_fds:
            if root:
                flags = _O_PATH | os.O_DIRECTORY
                resolve = _BENEATH | _NO_MAGICLINKS | _NO_SYMLINKS
                with _closed(linux.open(system_root, root[1:], flags, resolve)) as root_fd:
                    yield _Filesystem(linux, root_fd, proc_fds, root, home)
            else:
                yield _Filesystem(linux, system_root, proc_fds, root, home)


def _mime(name):
    return mimetypes.guess_type(name)[0] or _BINARY_MIME


def _modified(info):
    return datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).isoformat()


def _metadata(path, info):
    name = posixpath.basename(path)
    return {"name": name, "path": path, "mime": _mime(name), "size": info.st_size,
            "mtime": info.st_mtime, "modified": _modified(info)}


def _text_name(name, mime):
    return (mime.startswith("text/") or mime in _TEXT_MIME
            or name.lower() in _TEXT_EXTENSIONS
            or posixpath.splitext(name)[1].lower() in _TEXT_EXTENSIONS)


def _sample_text(fs, pin):
    try:
        with _closed(fs.data_fd(pin, os.O_RDONLY)) as fd:
            text = os.read(fd, 4096)
        if b"\x00" in text:
            return False
        codecs.getincrementaldecoder("utf-8")().decode(text, final=False)
        return True
    except (OSError, UnicodeError):
        return False


def _items(fs, path, directory, show_hidden):
    items = []
    samples_left = _MAX_TEXT_SAMPLES
    with os.scandir(directory) as entries:
        for count, entry in enumerate(entries, 1):
            if count > _MAX_BROWSE_ENTRIES:
                raise _RequestError(413, "Directory has too many entries")
            name = entry.name
            if not show_hidden and name.startswith("."):
                continue
            try:
                name.encode("utf-8")
            except UnicodeEncodeError:
                # Linux permits raw byte names that the HTTP JSON API cannot
                # represent. Do not make the whole directory unreadable.
                continue
            item_path = posixpath.join(path, name)
            item = {"name": name, "path": item_path, "is_dir": False, "size": None,
                    "mime": None, "is_text": False, "modified": None,
                    "permissions": None, "accessible": False}
            try:
                # Work from the opened directory. A symlink lookup uses the
                # root instead so links can target siblings within that root.
                resolve = _BENEATH | _NO_MAGICLINKS | (_NO_XDEV if fs.restricted else 0)
                with _closed(fs.linux.open(directory, name, _O_PATH | os.O_NOFOLLOW,
                                           resolve)) as pin:
                    info = os.fstat(pin)
                    if stat.S_ISLNK(info.st_mode):
                        with _closed(fs.open(item_path, _O_PATH)) as target:
                            samples_left = _fill_item(fs, item, target, samples_left)
                    else:
                        samples_left = _fill_item(fs, item, pin, samples_left, info)
            except OSError:
                # Retain the entry, even when its link is blocked, the name is
                # inaccessible, or it disappeared during the listing.
                try:
                    item["is_dir"] = entry.is_dir(follow_symlinks=False)
                except OSError:
                    pass
            items.append(item)
    items.sort(key=lambda item: (not item["is_dir"], item["name"].lower()))
    return items


def _fill_item(fs, item, pin, samples_left, info=None):
    info = info if info is not None else os.fstat(pin)
    is_dir = stat.S_ISDIR(info.st_mode)
    regular = stat.S_ISREG(info.st_mode)
    accessible = ((regular or is_dir)
                  and fs.accessible(pin, os.R_OK | (os.X_OK if is_dir else 0)))
    mime = _mime(item["name"]) if regular else None
    is_text = bool(regular and accessible and _text_name(item["name"], mime))
    if regular and accessible and not is_text and info.st_size <= MAX_TEXT_FILE_SIZE:
        if info.st_size == 0:
            is_text = True
        elif samples_left:
            samples_left -= 1
            is_text = _sample_text(fs, pin)
    item.update(is_dir=is_dir, size=info.st_size if regular else None, mime=mime,
                is_text=is_text, modified=_modified(info), accessible=accessible,
                permissions=f"{stat.S_IMODE(info.st_mode) & 0o777:03o}")
    return samples_left


def _browse(fs, path, request):
    hidden = request.get("show_hidden", False)
    if type(hidden) is not bool:
        raise _RequestError(400, "Invalid show_hidden")
    selected = None
    if request.get("select_file") and request["path"]:
        with _closed(fs.open(path, _O_PATH)) as pin:
            if stat.S_ISREG(os.fstat(pin).st_mode):
                selected = path
                path, name = posixpath.split(path)
                hidden = hidden or name.startswith(".")
    try:
        fd = fs.open(path, _O_DIRECTORY | os.O_RDONLY)
    except OSError as error:
        if (request["path"] or not fs.restricted or path == fs.root
                or error.errno not in {errno.EACCES, errno.EPERM, errno.ENOENT,
                                       errno.ENOTDIR, errno.ELOOP, errno.EXDEV}):
            raise
        path = fs.root
        fd = fs.open(path, _O_DIRECTORY | os.O_RDONLY)
    with _closed(fd) as directory:
        if not fs.accessible(directory, os.X_OK):
            raise _RequestError(403, "Permission denied")
        items = _items(fs, path, directory, hidden)
    result = {"root": fs.root, "path": path, "absolute_path": path,
              "parent": None if path == fs.root else posixpath.dirname(path), "items": items}
    if selected:
        item = next((entry for entry in items if entry["path"] == selected), None)
        if not item or item["is_dir"]:
            raise _RequestError(404, "File not found")
        if not item["accessible"]:
            raise _RequestError(403, "Permission denied")
        result["selected_path"] = selected
    return result


def _write_all(fd, data):
    pending = memoryview(data)
    while pending:
        count = os.write(fd, pending)
        if not count:
            raise OSError(errno.EIO, "Incomplete write")
        pending = pending[count:]


def _text_size_error():
    return _RequestError(413, "File is too large to edit")


def _read(fs, path):
    with fs.regular(path, os.O_RDONLY) as (fd, info):
        if info.st_size > MAX_TEXT_FILE_SIZE:
            raise _text_size_error()
        raw = bytearray()
        while len(raw) <= MAX_TEXT_FILE_SIZE:
            chunk = os.read(fd, min(_CHUNK_SIZE, MAX_TEXT_FILE_SIZE + 1 - len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        if len(raw) > MAX_TEXT_FILE_SIZE:
            raise _text_size_error()
        if b"\x00" in raw:
            raise _RequestError(415, "File is not a supported text file")
        try:
            content = raw.decode("utf-8-sig")
        except UnicodeError:
            raise _RequestError(415, "Only UTF-8 text files can be edited") from None
        return {**_metadata(path, info), "encoding": "utf-8", "is_text": True,
                "content": content}


def _write(fs, path, request):
    content = request.get("content")
    if not isinstance(content, str):
        raise _RequestError(400, "Invalid content")
    try:
        encoded = content.encode("utf-8")
    except UnicodeError:
        raise _RequestError(400, "Invalid content") from None
    if len(encoded) > MAX_TEXT_FILE_SIZE:
        raise _text_size_error()
    if b"\x00" in encoded:
        raise _RequestError(415, "File is not a supported text file")
    mtime = request.get("mtime")
    if mtime is not None:
        try:
            valid_mtime = type(mtime) in (int, float) and math.isfinite(mtime)
        except OverflowError:
            valid_mtime = False
        if not valid_mtime:
            raise _RequestError(400, "Invalid mtime")
    # Open without O_TRUNC to check write permission on the existing inode,
    # and check its version before making any changes. In-place I/O retains
    # ownership/ACLs and lets Linux apply its normal set-ID clearing rules.
    with fs.regular(path, os.O_WRONLY) as (fd, info):
        if info.st_size > MAX_TEXT_FILE_SIZE:
            raise _text_size_error()
        if mtime is not None and info.st_mtime != mtime:
            raise _RequestError(409, "File changed on disk")
        os.ftruncate(fd, 0)
        _write_all(fd, encoded)
        return {**_metadata(path, os.fstat(fd)), "encoding": "utf-8", "is_text": True,
                "saved": True}


def _copy_upload(source, out, size):
    remaining = size
    while remaining:
        chunk = source.read(min(_CHUNK_SIZE, remaining))
        if not chunk:
            raise _RequestError(400, "Incomplete upload")
        _write_all(out, chunk)
        remaining -= len(chunk)
    if source.read(1):
        raise _RequestError(400, "Upload size does not match the request")


def _upload(fs, path, request, source):
    name = _child_name(request, "name", "filename")
    size, limit = request.get("size"), request.get("max_upload_size")
    if type(size) is not int or size < 0 or type(limit) is not int or limit < 0:
        raise _RequestError(400, "Invalid upload size")
    if size > limit:
        raise _RequestError(413, "File is too large to upload")
    with _closed(fs.open(path, _O_PATH | os.O_DIRECTORY)) as directory:
        try:
            temporary_fd = os.open(".", os.O_TMPFILE | os.O_CLOEXEC | os.O_WRONLY,
                                   0o666, dir_fd=directory)
        except OSError as error:
            if error.errno not in {errno.EOPNOTSUPP, errno.EISDIR, errno.EINVAL}:
                raise
            temporary_fd = None
        if temporary_fd is not None:
            with _closed(temporary_fd) as temporary:
                _copy_upload(source, temporary, size)
                fs.linux.publish_upload(fs.proc_fds, temporary, directory, name)
        else:
            # On filesystems without O_TMPFILE, validate the framing in an
            # anonymous scratch file before exclusively creating the target.
            # A write error during the final copy may leave a partial file;
            # never unlink a name that another process may have replaced.
            with tempfile.TemporaryFile(dir="/tmp") as temporary:
                _copy_upload(source, temporary.fileno(), size)
                temporary.seek(0)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
                with _closed(os.open(name, flags, 0o666, dir_fd=directory)) as output:
                    while chunk := temporary.read(_CHUNK_SIZE):
                        _write_all(output, chunk)
    return {"filename": name, "size": size, "path": posixpath.join(path, name)}


def _mkdir(fs, path, request):
    name = _child_name(request, "name")
    with _closed(fs.open(path, _O_PATH | os.O_DIRECTORY)) as directory:
        os.mkdir(name, dir_fd=directory)
    return {"path": posixpath.join(path, name), "created": True}


def _rename(fs, path, request):
    new_name = _child_name(request, "new_name")
    directory, name = fs.parent(path)
    with _closed(directory):
        fs.linux.rename(directory, name, new_name)
    return {"old_path": request["path"], "new_path": posixpath.join(posixpath.dirname(path),
                                                                new_name),
            "renamed": True}


def _remove(linux, directory, name, depth=0):
    try:
        # unlinkat never follows the final component, including a symlink to a
        # directory. Only a real directory reaches the recursive branch.
        os.unlink(name, dir_fd=directory)
        return
    except IsADirectoryError:
        pass
    if depth >= _MAX_DELETE_DEPTH:
        raise _RequestError(400, "Directory nesting is too deep")
    resolve = _BENEATH | _NO_MAGICLINKS | _NO_SYMLINKS | _NO_XDEV
    with _closed(linux.open(directory, name, _O_DIRECTORY | os.O_RDONLY, resolve)) as child:
        with os.scandir(child) as entries:
            for entry in entries:
                try:
                    _remove(linux, child, entry.name, depth + 1)
                except FileNotFoundError:
                    continue
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if not _same_inode(os.fstat(child), current):
            raise _RequestError(409, "Directory changed on disk")
        os.rmdir(name, dir_fd=directory)


def _delete(fs, path):
    directory, name = fs.parent(path)
    with _closed(directory):
        _remove(fs.linux, directory, name)
    return {"deleted": True}


def _range(value, size):
    if value is None:
        return 0, size
    match = _RANGE.fullmatch(value.strip()) if isinstance(value, str) and len(value) <= 256 else None
    if match and size:
        first, last = match.groups()
        if first:
            offset = int(first)
            end = min(int(last), size - 1) if last else size - 1
            if offset <= end:
                return offset, end - offset + 1
        elif last and (length := min(int(last), size)):
            return size - length, length
    raise _RequestError(416, "Range not satisfiable", size=size)


def _stat(fs, path):
    with fs.regular(path, os.O_RDONLY) as (_, info):
        return _metadata(path, info)


def _download(fs, path, request, wire):
    with fs.regular(path, os.O_RDONLY) as (fd, info):
        offset, length = _range(request.get("range"), info.st_size)
        if offset:
            os.lseek(fd, offset, os.SEEK_SET)
        name = posixpath.basename(path)
        mime = _mime(name)
        if mime in _ACTIVE_MIME or mime.endswith("+xml"):
            mime = _BINARY_MIME
        wire.send({"ok": True, "data": {"name": name, "size": info.st_size, "mime": mime,
                                       "offset": offset, "length": length}})
        remaining = length
        while remaining:
            chunk = os.read(fd, min(remaining, _CHUNK_SIZE))
            if not chunk:
                raise OSError(errno.EIO, "Incomplete download")
            _write_all(wire.fd, chunk)
            remaining -= len(chunk)


def _os_error(error):
    match error.errno:
        case errno.EACCES | errno.EPERM | errno.EROFS:
            return _RequestError(403, "Permission denied")
        case errno.ENOENT:
            return _RequestError(404, "Path not found")
        case errno.ENOTDIR:
            return _RequestError(400, "Path is not a directory")
        case errno.ELOOP | errno.EXDEV:
            return _RequestError(403, "Path is not allowed")
        case errno.ENAMETOOLONG | errno.EINVAL:
            return _RequestError(400, "Invalid path or operation")
        case errno.EEXIST | errno.ENOTEMPTY | errno.EBUSY | errno.EAGAIN | errno.ESTALE:
            return _RequestError(409, "Path exists, is busy, or changed on disk")
        case errno.ENOSPC | errno.EDQUOT | errno.EFBIG:
            return _RequestError(507, "Insufficient storage")
        case errno.ENOSYS | errno.EOPNOTSUPP:
            return _RequestError(501, "File operation is not supported on this system")
        case _:
            return _RequestError(500, "File operation failed")


class _Wire:
    def __init__(self, fd):
        self.fd = fd
        self.started = False

    def send(self, value):
        line = (json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
        if len(line) > MAX_HEADER_SIZE:
            raise _RequestError(413, "File response is too large")
        self.started = True
        _write_all(self.fd, line)


def _request(source):
    line = source.readline(MAX_HEADER_SIZE + 1)
    if len(line) > MAX_HEADER_SIZE:
        raise _RequestError(413, "File request is too large")
    if not line.endswith(b"\n"):
        raise _RequestError(400, "Invalid file request")
    try:
        request = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _RequestError(400, "Invalid file request") from None
    if not isinstance(request, dict):
        raise _RequestError(400, "Invalid file request")
    return request


def _run(request, source, wire):
    _verify_identity(request)
    linux = _Linux()
    linux.restrict()
    op = request.get("op")
    allowed = ("browse", "read", "write", "upload", "mkdir", "rename", "delete",
               "download", "stat")
    if op not in allowed:
        raise _RequestError(400, "Invalid file operation")
    raw_path = _path_string(request.get("path"))
    with _filesystem(linux, request) as fs:
        if op == "browse" and (raw_path == "~" or raw_path.startswith("~/")):
            raw_path = fs.home + raw_path[1:]
        path = fs.path(raw_path, allow_empty=op in ("browse", "upload", "mkdir"))
        if op == "download":
            _download(fs, path, request, wire)
            return
        match op:
            case "browse":
                data = _browse(fs, path, request)
            case "read":
                data = _read(fs, path)
            case "write":
                data = _write(fs, path, request)
            case "upload":
                data = _upload(fs, path, request, source)
            case "mkdir":
                data = _mkdir(fs, path, request)
            case "rename":
                data = _rename(fs, path, request)
            case "delete":
                data = _delete(fs, path)
            case "stat":
                data = _stat(fs, path)
        wire.send({"ok": True, "data": data})


def main():
    """Run once and return a process exit status."""
    wire = _Wire(sys.stdout.fileno())
    source = sys.stdin.buffer
    try:
        if 0 in os.getresuid():
            raise _RequestError(403, "Unexpected file worker identity")
        _run(_request(source), source, wire)
        return 0
    except _RequestError as error:
        response = error.response
    except OSError as error:
        response = _os_error(error).response
    except Exception:
        response = {"ok": False, "status": 500, "detail": "File operation failed"}
    if wire.started:
        return 1
    try:
        wire.send(response)
    except OSError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
