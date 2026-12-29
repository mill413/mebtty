import os
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, mock_open, patch

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.local_users import LocalUser, TerminalFileIdentity
from app.models import Session
from app.session import router
from app.session.service import SessionService
from app.terminal.host_runtime import HostRuntime
from app.terminal.manager import RuntimeManager


class TerminalSplitTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.db = async_sessionmaker(engine, expire_on_commit=False)()
        self.addAsyncCleanup(self.db.close)

        self.owner = SimpleNamespace(id="web-owner")
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.user = LocalUser("test-user", os.getuid(), os.getgid(), home, "/bin/sh")
        self.source = Session(
            id="source", user_id=self.owner.id, title="test", shell="/bin/sh",
            local_user=self.user.username, cwd="/stale", status="running",
        )
        self.db.add(self.source)
        await self.db.commit()

        self.manager = RuntimeManager()
        self.enterContext(patch.object(self.manager, "_runtimes", {}))
        self.enterContext(patch.object(self.manager, "_layouts", []))
        self.resolve = self.enterContext(patch.object(router, "resolve_local_user", return_value=self.user))
        self.runtime = Mock(spec=HostRuntime, is_alive=True, shell="/bin/sh")
        self.runtime.file_identity = TerminalFileIdentity(self.user, tuple(os.getgroups()))
        self.runtime.current_cwd.return_value = "/tmp"
        self.manager._runtimes["source"] = self.runtime

    async def split(self):
        return await router.split_session("source", current_user=self.owner, db=self.db)

    async def assert_rejected(self, status):
        with self.assertRaises(HTTPException) as raised:
            await self.split()
        self.assertEqual(raised.exception.status_code, status)
        self.assertEqual(set(await self.manager.get_all_runtimes()), {"source"})

    def test_client_cannot_override_shell_identity_or_path(self):
        for field in ("shell", "local_user", "local_password", "cwd", "user_id"):
            with self.assertRaises(ValidationError):
                router.SessionSplit.model_validate({field: "override"})

    async def test_shell_order_uses_current_account_and_keeps_exact_login_path(self):
        self.owner.username = "web-user"
        self.owner.login_shell = "/bin/bash"
        self.source.shell = "/bin/bash"  # Previous manual selection.
        self.db.add(Session(id="other", user_id="other", local_user="other", status="running"))
        await self.db.commit()
        account_shells = {
            self.user.username: "/usr/bin/zsh",
            "web-user": "/bin/sh",
            "custom": "/opt/custom-shell",
        }

        def lookup(name):
            if name not in account_shells:
                raise ValueError("Unavailable")
            return replace(self.user, username=name, shell=account_shells[name])

        with (
            patch("app.session.service.resolve_local_user", side_effect=lookup),
            patch.object(router, "open", mock_open(read_data="/bin/bash\n/bin/zsh\n/bin/sh\n")),
            patch.object(router.shutil, "which", return_value=None),
            patch.object(router.os.path, "isfile", return_value=True),
            patch.object(router.os, "access", return_value=True),
        ):
            shells = await router.list_available_shells(current_user=self.owner, db=self.db)
            self.assertEqual([s["path"] for s in shells], ["/usr/bin/zsh", "/bin/bash", "/bin/sh"])
            self.assertEqual([s["is_default"] for s in shells], [True, False, False])

            custom = await router.list_available_shells("custom", self.owner, self.db)
            self.assertEqual(custom[0]["path"], "/opt/custom-shell")
            self.assertTrue(custom[0]["is_default"])

            unknown = await router.list_available_shells("missing", self.owner, self.db)
            self.assertFalse(any(s["is_default"] for s in unknown))

            await self.db.delete(self.source)
            await self.db.commit()
            fresh = await router.list_available_shells(current_user=self.owner, db=self.db)
            self.assertEqual(fresh[0]["path"], "/bin/sh")

    async def test_new_terminal_defaults_to_authenticated_local_shell_and_allows_override(self):
        self.owner.login_shell = "/bin/bash"
        self.resolve.return_value = replace(self.user, shell="/opt/shells/custom")
        request = SimpleNamespace(client=None)
        for fields, expected, title in (
            ({}, "/opt/shells/custom", "custom session"),
            ({"shell": ""}, "/opt/shells/custom", "custom session"),
            ({"shell": "/bin/sh", "title": "Manual"}, "/bin/sh", "Manual"),
        ):
            with (
                self.subTest(fields=fields),
                patch.object(router, "authenticate_local_user", return_value=True),
                patch.object(self.manager, "create_runtime") as start,
            ):
                body = router.SessionCreate(
                    local_user=self.user.username, local_password="fixture", **fields,
                )
                data = await router.create_session(body, request, self.owner, self.db)
                self.assertEqual(data["shell"], expected)
                self.assertEqual(data["title"], title)
                self.assertEqual(start.await_args.kwargs["shell"], expected)

    async def test_live_sessions_match_the_owner_and_actual_pty_not_stored_status(self):
        self.source.status = "detached"
        for session_id, user_id in [
            ("stale", self.owner.id), ("dead", self.owner.id), ("private", "someone-else"),
        ]:
            self.db.add(Session(id=session_id, user_id=user_id, status="running"))
        await self.db.commit()
        self.manager._runtimes["dead"] = Mock(spec=HostRuntime, is_alive=False)
        self.manager._runtimes["private"] = Mock(spec=HostRuntime, is_alive=True)
        with patch.object(self.manager, "create_runtime") as start:
            result = await router.list_live_sessions(self.owner, self.db)
            start.assert_not_awaited()
        live = router.LiveSessions.model_validate(result)
        self.assertEqual(live.user_id, self.owner.id)
        self.assertEqual([s.id for s in live.sessions], ["source"])
        self.assertEqual(live.sessions[0].cwd, "/tmp")
        self.assertEqual(live.layouts, [])
        self.assertEqual(len(await SessionService.list_user_sessions(self.db, self.owner.id)), 3)
        self.manager._runtimes["private"].current_cwd.assert_not_called()

    async def test_nested_splits_follow_the_account_and_collapse_when_panes_close(self):
        for key in ("b", "c"):
            self.db.add(Session(id=key, user_id=self.owner.id, status="running"))
            self.manager._runtimes[key] = self.runtime
        await self.db.commit()
        self.manager.group_split("source", "b", "down")
        self.manager.group_split("b", "c", "right")

        async def layouts():
            state = await router.list_live_sessions(self.owner, self.db)
            return router.LiveSessions.model_validate(state).model_dump()["layouts"]

        nested = {"direction": "right", "first": "b", "second": "c"}
        self.assertEqual(await layouts(), [
            {"direction": "down", "first": "source", "second": nested},
        ])
        await self.manager.destroy_runtime("source")
        self.assertEqual(await layouts(), [nested])
        await self.manager.destroy_runtime("b")
        self.assertEqual(await layouts(), [])
        self.assertEqual(self.manager._layouts, [])

    async def test_only_owner_can_split_an_existing_terminal(self):
        self.owner.id = "other-user"
        await self.assert_rejected(403)
        await self.db.delete(self.source)
        await self.db.commit()
        await self.assert_rejected(404)
        self.resolve.assert_not_called()

    async def test_dead_or_restarted_runtime_requires_fresh_login(self):
        self.runtime.is_alive = False
        await self.assert_rejected(409)
        self.runtime.is_alive = True
        self.runtime.file_identity = None
        await self.assert_rejected(409)
        self.resolve.assert_not_called()

    async def test_changed_identity_or_groups_cannot_be_inherited(self):
        self.resolve.return_value = replace(self.user, uid=self.user.uid + 1)
        await self.assert_rejected(409)
        self.resolve.return_value = self.user
        self.runtime.file_identity = TerminalFileIdentity(self.user, (-1,))
        with patch("app.terminal.host_runtime.pty.fork") as fork:
            await self.assert_rejected(409)
            fork.assert_not_called()

    async def test_failed_exec_leaves_no_reconnectable_row(self):
        self.runtime.shell = os.path.join(self.user.home, "missing-shell")
        with self.assertLogs(router.logger, level="ERROR"):
            await self.assert_rejected(500)
        self.assertEqual(await SessionService.list_user_sessions(self.db, self.owner.id), [self.source])

    async def test_lost_source_during_startup_destroys_new_runtime(self):
        child = Mock(spec=HostRuntime)

        async def replace_source(session_id, **kwargs):
            self.runtime.file_identity = None
            self.manager._runtimes[session_id] = child
            return child

        with patch.object(self.manager, "create_runtime", side_effect=replace_source):
            await self.assert_rejected(409)
        child.stop.assert_awaited_once()

    async def test_persistence_failure_stops_new_runtime(self):
        child = Mock(spec=HostRuntime)

        async def start_child(session_id, **kwargs):
            self.manager._runtimes[session_id] = child
            return child

        with (
            patch.object(self.manager, "create_runtime", side_effect=start_child),
            patch.object(self.db, "commit", AsyncMock(side_effect=RuntimeError("commit failed"))),
        ):
            with self.assertRaisesRegex(RuntimeError, "commit failed"):
                await self.split()
        child.stop.assert_awaited_once()
        self.assertEqual(set(await self.manager.get_all_runtimes()), {"source"})
        self.assertEqual(self.manager._layouts, [])

    @unittest.skipIf(os.geteuid() == 0, "requires an unprivileged test account")
    async def test_independent_ptys_inherit_live_directory_and_login_permissions(self):
        with tempfile.TemporaryDirectory() as cwd:
            del self.manager._runtimes["source"]
            source = await self.manager.create_runtime(
                "source", "/bin/sh", 80, 24, cwd=cwd, local_user=self.user, allow_files=True,
            )
            self.addAsyncCleanup(self.manager.destroy_runtime, "source")
            data = await self.split()
            self.addAsyncCleanup(self.manager.destroy_runtime, data["id"])
            self.assertNotEqual(data["id"], self.source.id)
            self.assertEqual(data["status"], "running")
            self.assertEqual(data["username"], self.user.username)
            self.assertEqual(data["shell"], "/bin/sh")
            self.assertEqual(data["cwd"], cwd)
            child = await self.manager.get_runtime(data["id"])
            self.assertIsNot(child, source)
            self.assertEqual(child.current_cwd(), cwd)
            self.assertEqual(child.file_identity.user, source.file_identity.user)
            self.assertEqual(child.file_identity.groups, source.file_identity.groups)
            self.assertNotEqual(child.file_identity.generation, source.file_identity.generation)
            await self.manager.destroy_runtime(data["id"])
            self.assertTrue(source.is_alive)


if __name__ == "__main__":
    unittest.main()
