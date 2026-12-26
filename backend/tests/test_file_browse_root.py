import os
import pwd
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException

from app.auth.service import decode_token
from app.file import router
from app.file.runner import file_worker, run_file_operation
from app.local_users import LocalUser, TerminalFileIdentity
from app.models import Session, User


class FileIdentityTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.session = SimpleNamespace(user_id="web-owner", local_user="shell-user")
        self.identity = TerminalFileIdentity(LocalUser("shell-user", 1000, 1000, "/home/shell-user", "/bin/sh"), (1000,))
        self.db = SimpleNamespace(get=AsyncMock(return_value=self.session))

    async def test_foreign_and_missing_sessions_do_not_reach_runtime(self):
        with patch.object(router, "RuntimeManager") as manager:
            with self.assertRaises(HTTPException) as raised:
                await router._require_terminal_identity(self.db, "another-user", "session")
            self.assertEqual(raised.exception.status_code, 404)
            manager.assert_not_called()

    async def test_managed_uploads_are_not_listed_for_an_unowned_session(self):
        with patch.object(router, "_session_upload_dir") as directory:
            with self.assertRaises(HTTPException) as raised:
                await router.list_files("session", SimpleNamespace(id="other-user"), self.db)
        self.assertEqual(raised.exception.status_code, 404)
        directory.assert_not_called()

    def test_managed_upload_directory_rejects_a_symlink(self):
        user_id, session_id = str(uuid4()), str(uuid4())
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / "uploads"
            outside = Path(temp) / "other"
            base.mkdir()
            outside.mkdir()
            (base / user_id).symlink_to(outside)
            with patch.object(router.settings, "UPLOAD_DIR", str(base)):
                with self.assertRaises(HTTPException) as raised:
                    router._session_upload_dir(user_id, session_id)
        self.assertEqual(raised.exception.status_code, 403)

    async def test_stored_login_without_a_live_authenticated_terminal_is_not_enough(self):
        with patch.object(router, "RuntimeManager") as manager:
            manager.return_value.file_identity.return_value = None
            with self.assertRaises(HTTPException) as raised:
                await router._require_terminal_identity(self.db, "web-owner", "session")
        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail["code"], "file_session_inactive")

    async def test_lookup_uses_owned_runtime_identity(self):
        with patch.object(router, "RuntimeManager") as manager:
            manager.return_value.file_identity.return_value = self.identity
            result = await router._require_terminal_identity(self.db, "web-owner", "session")
        self.assertIs(result, self.identity)
        self.db.get.assert_awaited_once_with(Session, "session")

    async def test_revoked_session_does_not_start_a_worker(self):
        with (
            patch("app.file.runner._worker_credentials", return_value={}),
            patch("app.file.runner.RuntimeManager") as manager,
            patch("app.file.runner.subprocess.Popen") as popen,
        ):
            manager.return_value.file_identity.return_value = None
            with self.assertRaises(HTTPException) as raised:
                await run_file_operation(self.identity, "browse", "/", session_id="session")
        self.assertEqual(raised.exception.detail["code"], "file_session_inactive")
        popen.assert_not_called()

    async def test_download_ticket_cannot_outlive_the_session_generation(self):
        payload = router.FileTarget(session_id="session", path="/home/shell-user/example.txt")
        user = SimpleNamespace(id="web-owner", is_active=True)
        with (
            patch.object(router, "_require_terminal_identity", return_value=self.identity),
            patch.object(router, "run_file_operation") as worker,
        ):
            result = await router.create_browse_download_ticket(payload, user, self.db)
            worker.assert_awaited_once_with(self.identity, "stat", payload.path, session_id="session")
        self.assertEqual(result["url"], "/api/files/" + result["relative_url"])
        token = result["url"].split("?token=", 1)[1]
        claims = decode_token(token)
        self.assertEqual(claims["type"], "file_download")
        self.assertEqual(claims["path"], payload.path)
        self.assertEqual(claims["sid"], payload.session_id)
        self.assertEqual(claims["generation"], self.identity.generation)
        self.db.get.return_value = user
        replaced = TerminalFileIdentity(self.identity.user, self.identity.groups)
        with patch.object(router, "_require_terminal_identity", return_value=replaced):
            with self.assertRaises(HTTPException) as raised:
                await router.download_from_browse(SimpleNamespace(headers={}), token, self.db)
        self.assertEqual(raised.exception.status_code, 401)
        self.db.get.assert_awaited_with(User, "web-owner")


class FileWorkerTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        if os.geteuid() == 0:
            entry = pwd.getpwnam("nobody")
            self.groups = tuple(os.getgrouplist(entry.pw_name, entry.pw_gid))
            self.base.chmod(0o755)
        else:
            entry = pwd.getpwuid(os.geteuid())
            self.groups = tuple(os.getgroups())
        self.home = self.base / "home"
        self.home.mkdir(mode=0o700)
        if os.geteuid() == 0:
            os.chown(self.home, entry.pw_uid, entry.pw_gid)
        self.identity = TerminalFileIdentity(
            LocalUser(entry.pw_name, entry.pw_uid, entry.pw_gid, str(self.home), "/bin/sh"), self.groups,
        )

    async def operation(self, op, path, root="", **fields):
        with patch.object(router.settings, "BROWSE_ROOT", root):
            return await run_file_operation(self.identity, op, str(path), **fields)

    async def denied(self, status, op, path, **fields):
        with self.assertRaises(HTTPException) as raised:
            await self.operation(op, path, **fields)
        self.assertEqual(raised.exception.status_code, status)

    async def test_home_then_real_filesystem_root_without_configuring_root(self):
        home = await self.operation("browse", "")
        self.assertEqual(home["path"], str(self.home))
        self.assertEqual(home["root"], "/")
        root = await self.operation("browse", "/")
        self.assertEqual(root["path"], "/")
        self.assertIsNone(root["parent"])

    async def test_browse_tilde_uses_terminal_home_within_the_configured_root(self):
        hidden = self.home / ".hidden"
        hidden.mkdir(mode=0o755)
        root = str(self.base)
        for path, expected in (("~", self.home), ("~/", self.home), ("~//.hidden/", hidden)):
            with self.subTest(path=path):
                result = await self.operation("browse", path, root=root)
                self.assertEqual(result["path"], str(expected))
        await self.denied(403, "browse", "~/..", root=str(self.home))
        await self.denied(403, "browse", "~", root=str(hidden))

    async def test_file_navigation_lists_parent_and_selects_only_readable_files(self):
        folder = self.home / "project"
        folder.mkdir(mode=0o755)
        target = folder / ".notes"
        target.write_text("notes", encoding="utf-8")
        target.chmod(0o644)
        root = str(self.home)
        await self.denied(400, "browse", target, root=root)
        listing = await self.operation("browse", "~/project/.notes", root=root, select_file=True)
        self.assertEqual(listing["path"], str(folder))
        self.assertEqual(listing["selected_path"], str(target))
        self.assertEqual([entry["path"] for entry in listing["items"]], [str(target)])
        directory = await self.operation("browse", folder, root=root, select_file=True)
        self.assertNotIn("selected_path", directory)
        self.assertEqual(directory["items"], [])
        await self.denied(404, "browse", folder / "missing", root=root, select_file=True)
        await self.denied(400, "browse", target / "child", root=root, select_file=True)
        target.chmod(0)
        await self.denied(403, "browse", target, root=root, select_file=True)

    async def test_explicit_boundary_still_applies_to_every_operation(self):
        outside = self.base / "outside.txt"
        outside.write_text("outside", encoding="utf-8")
        alias = self.home / "outside.txt"
        alias.symlink_to(outside)
        root = str(self.home)
        self.assertEqual((await self.operation("browse", "", root=root))["root"], root)
        await self.denied(403, "browse", "/", root=root)
        await self.denied(403, "browse", alias, root=root, select_file=True)
        await self.denied(403, "read", outside, root=root)
        await self.denied(403, "read", alias, root=root)
        await self.denied(403, "delete", self.home, root=root)

    async def test_kernel_checks_access_for_browse_read_and_write(self):
        restricted = self.home / "restricted"
        restricted.mkdir(mode=0)
        self.addCleanup(restricted.chmod, 0o700)
        hidden = self.home / "private.txt"
        hidden.write_text("private", encoding="utf-8")
        hidden.chmod(0)
        self.addCleanup(hidden.chmod, 0o600)
        readonly = self.home / "readonly.txt"
        readonly.write_text("unchanged", encoding="utf-8")
        if os.geteuid() == 0:
            os.chown(readonly, self.identity.user.uid, self.identity.user.gid)
        readonly.chmod(0o400)
        items = {item["name"]: item for item in (await self.operation("browse", self.home))["items"]}
        self.assertFalse(items["restricted"]["accessible"])
        await self.denied(403, "browse", restricted)
        restricted.chmod(0o444)
        await self.denied(403, "browse", restricted)
        await self.denied(403, "read", hidden)
        self.assertEqual((await self.operation("read", readonly))["content"], "unchanged")
        await self.denied(403, "write", readonly, content="new", mtime=None)
        self.assertEqual(readonly.read_text(encoding="utf-8"), "unchanged")

    async def test_creates_and_transfers_files_using_the_terminal_identity(self):
        from io import BytesIO
        from starlette.datastructures import UploadFile

        folder = self.home / "workspace"
        await self.operation("mkdir", self.home, name=folder.name)
        original = folder / "hello.txt"
        data = b"hello world\n"
        upload = UploadFile(BytesIO(data), filename=original.name, size=len(data))
        await self.operation("upload", folder, name=original.name, size=len(data), max_upload_size=1024, upload=upload)
        self.assertEqual(original.stat().st_uid, self.identity.user.uid)
        self.assertEqual(original.stat().st_gid, self.identity.user.gid)
        await self.operation("write", original, content="updated", mtime=None)
        renamed = original.with_name("renamed.txt")
        await self.operation("rename", original, new_name=renamed.name)
        with patch.object(router.settings, "BROWSE_ROOT", ""):
            async with file_worker(self.identity, "download", str(renamed), range="bytes=1-3") as (result, pipe):
                self.assertEqual(result["length"], 3)
                self.assertEqual(await pipe.readexactly(3), b"pda")
        await self.operation("delete", folder)
        self.assertFalse(folder.exists())

    async def test_does_not_attempt_io_for_a_privileged_identity(self):
        identity = TerminalFileIdentity(LocalUser("root", 0, 0, "/root", "/bin/sh"), (0,))
        with self.assertRaises(HTTPException) as raised:
            await run_file_operation(identity, "browse", "/")
        self.assertEqual(raised.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
