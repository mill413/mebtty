import asyncio
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import AsyncIterator


class OutputOverrun(Exception):
    """A slow client has fallen behind the retained PTY output."""


class TerminalOutput:
    """One bounded log per PTY, with an independent byte cursor per reader."""

    MAX_BYTES = 256 * 1024

    def __init__(self) -> None:
        self._data = bytearray()
        self._end = 0
        self._changed = asyncio.Event()
        self._closed = False

    def append(self, data: bytes) -> None:
        self._data.extend(data)
        self._end += len(data)
        if len(self._data) > self.MAX_BYTES:
            del self._data[:-self.MAX_BYTES]
        self._changed.set()

    def close(self) -> None:
        self._closed = True
        self._changed.set()

    @property
    def start(self) -> int:
        return self._end - len(self._data)

    def snapshot(self, offset: int = 0) -> tuple[int, bytes]:
        if not self.start <= offset <= self._end:
            offset = self.start
        return offset, memoryview(self._data)[offset - self.start:].tobytes()

    async def read(self, offset: int | None = None) -> AsyncIterator[bytes]:
        if offset is None:
            offset = self.start
        while True:
            if offset < self._end:
                start, data = self.snapshot(offset)
                if start != offset:
                    raise OutputOverrun
                offset += len(data)
                yield data
            elif self._closed:
                return
            else:
                # No await between checking the cursor and waiting. All readers
                # woken by set() see the new bytes, even if another clears first.
                self._changed.clear()
                await self._changed.wait()


class Runtime(ABC):
    def __init__(self) -> None:
        self.output = TerminalOutput()
        self.connection_lock = asyncio.Lock()
        # The first client controls the shared PTY. New viewers join at the
        # back. Typing moves a viewer to the front, preserving takeover order.
        self.connections: OrderedDict[object, tuple[int, int] | None] = OrderedDict()
        self._input_lock = asyncio.Lock()
        self._size: tuple[int, int] | None = None

    async def _apply_client_size(self) -> None:
        size = next(iter(self.connections.values()))
        if size and size != self._size:
            await self.resize(*size)
            self._size = size

    async def client_resize(self, client: object, cols: int, rows: int) -> None:
        async with self._input_lock:
            first_report = self.connections[client] is None
            self.connections[client] = (cols, rows)
            if client is next(iter(self.connections)):
                await self._apply_client_size()
            elif first_report and self._size and self.output.start:
                # A truncated replay may lack the current full-screen frame.
                # Request a redraw once without changing the active size.
                await self.resize(*self._size)

    async def client_input(self, client: object, data: bytes, *, reply: bool) -> None:
        async with self._input_lock:
            if client is not next(iter(self.connections)):
                if reply:
                    return
                self.connections.move_to_end(client, last=False)
                await self._apply_client_size()
            await self.write(data)

    async def detach_client(self, client: object) -> None:
        async with self._input_lock:
            was_active = client is next(iter(self.connections))
            del self.connections[client]
            if not self.connections:
                self._size = None
            elif was_active and self.is_alive:
                await self._apply_client_size()

    @abstractmethod
    async def start(
        self,
        shell: str,
        cols: int = 80,
        rows: int = 24,
        cwd: str | None = None,
        env: dict | None = None,
    ) -> None: ...

    @abstractmethod
    async def stop(self) -> None: ...

    @abstractmethod
    async def write(self, data: bytes) -> None: ...

    @abstractmethod
    async def resize(self, cols: int, rows: int) -> None: ...

    def read(self, offset: int | None = None) -> AsyncIterator[bytes]:
        return self.output.read(offset)

    @abstractmethod
    def current_cwd(self) -> str | None: ...

    def current_username(self) -> str | None:
        return None

    def current_process_name(self) -> str | None:
        return None

    @property
    @abstractmethod
    def is_alive(self) -> bool: ...
