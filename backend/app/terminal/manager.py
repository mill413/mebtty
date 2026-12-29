import asyncio
import logging
import os
import shutil
from dataclasses import dataclass
from typing import Callable, Literal

from app.local_users import LocalUser, TerminalFileIdentity
from app.terminal.host_runtime import HostRuntime
from app.terminal.runtime import Runtime

logger = logging.getLogger(__name__)


def _resolve_shell(shell: str) -> str:
    """Resolve shell name to full path."""
    if not shell:
        return "/bin/sh"
    if "/" in shell:
        return shell
    resolved = shutil.which(shell)
    if resolved:
        return resolved
    # Fallback: try common locations
    for path in [f"/bin/{shell}", f"/usr/bin/{shell}"]:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    # Ultimate fallback
    return "/bin/sh"


SplitDirection = Literal["right", "down"]


@dataclass(frozen=True)
class Split:
    direction: SplitDirection
    first: "str | Split"
    second: "str | Split"

    def map_panes(self, replace: Callable[[str], "str | Split | None"]) -> "str | Split | None":
        """Collapse an empty side when a pane closes or is absent from a snapshot."""
        def visit(node):
            return replace(node) if isinstance(node, str) else node.map_panes(replace)

        first, second = visit(self.first), visit(self.second)
        if not first or not second:
            return first or second
        return Split(self.direction, first, second)


class RuntimeManager:
    _instance: "RuntimeManager | None" = None
    _runtimes: dict[str, Runtime]
    _layouts: list[Split]
    _reapers: set[asyncio.Task]

    def __new__(cls) -> "RuntimeManager":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._runtimes = {}
            cls._instance._layouts = []
            cls._instance._reapers = set()
        return cls._instance

    async def create_runtime(
        self,
        session_id: str,
        shell: str,
        cols: int,
        rows: int,
        cwd: str | None = None,
        local_user: LocalUser | None = None,
        allow_files: bool = False,
        expected_groups: tuple[int, ...] | None = None,
    ) -> Runtime:
        if session_id in self._runtimes:
            existing = self._runtimes[session_id]
            if existing.is_alive:
                raise RuntimeError(
                    f"Runtime for session '{session_id}' already exists and is alive"
                )
            # Clean up dead runtime
            await self.destroy_runtime(session_id)

        resolved_shell = _resolve_shell(shell or (local_user.shell if local_user else ""))
        runtime = HostRuntime()
        await runtime.start(
            shell=resolved_shell,
            cols=cols,
            rows=rows,
            cwd=cwd,
            local_user=local_user,
            allow_files=allow_files,
            expected_groups=expected_groups,
        )

        def reap_detached():
            task = asyncio.create_task(self.reap_exited(session_id, runtime))
            self._reapers.add(task)
            task.add_done_callback(self._reapers.discard)

        runtime.on_exit = reap_detached
        self._runtimes[session_id] = runtime
        logger.info("Created runtime for session '%s'", session_id)
        return runtime

    async def get_runtime(self, session_id: str) -> Runtime | None:
        return self._runtimes.get(session_id)

    def file_identity(self, session_id: str) -> TerminalFileIdentity | None:
        runtime = self._runtimes.get(session_id)
        if isinstance(runtime, HostRuntime) and runtime.file_identity and runtime.is_alive:
            return runtime.file_identity
        return None

    async def reap_exited(self, session_id: str, runtime: Runtime) -> None:
        # An old socket or EOF callback must not stop a replacement shell.
        if self._runtimes.get(session_id) is not runtime or runtime.connections:
            return
        if not runtime.is_alive:
            await self.destroy_runtime(session_id)

    def group_split(self, source: str, child: str, direction: SplitDirection) -> None:
        # Only the topology belongs to the live PTYs. Divider sizes and focus
        # are device-specific, and single-pane tabs need no extra state.
        if source not in self._runtimes or child not in self._runtimes:
            return
        pair = Split(direction, source, child)
        for index, layout in enumerate(self._layouts):
            updated = layout.map_panes(lambda pane: pair if pane == source else pane)
            if updated != layout:
                self._layouts[index] = updated
                return
        self._layouts.append(pair)

    def is_split_pane(self, session_id: str) -> bool:
        def contains(node: Split | str) -> bool:
            if isinstance(node, str):
                return node == session_id
            return contains(node.first) or contains(node.second)

        return any(contains(layout) for layout in self._layouts)

    def split_layouts(self, session_ids: set[str]) -> list[Split]:
        result = []
        for layout in self._layouts:
            visible = layout.map_panes(lambda pane: pane if pane in session_ids else None)
            if isinstance(visible, Split):
                result.append(visible)
        return result

    async def destroy_runtime(self, session_id: str) -> None:
        runtime = self._runtimes.pop(session_id, None)
        if runtime is not None:
            self._layouts = self.split_layouts(set(self._runtimes))
            await runtime.stop()
            logger.info("Destroyed runtime for session '%s'", session_id)

    async def get_all_runtimes(self) -> dict[str, Runtime]:
        return dict(self._runtimes)
