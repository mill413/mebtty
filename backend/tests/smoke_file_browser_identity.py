"""Opt-in browser smoke test for the built-in file provider (Linux, non-root).

From the checkout, using an existing Python 3.12+ venv containing the backend
requirements and Playwright:

    /path/to/venv/bin/python -B backend/tests/smoke_file_browser_identity.py

Add --bounded for an explicit browse-root boundary or --binary PATH for a
PyInstaller onefile build. Source mode requires installed frontend/node_modules.
Both modes require unprivileged Bubblewrap namespaces and the host's
Node/OpenSSL/PAM and a standard Chrome Stable installation in /opt/google/chrome.
It installs nothing, and builds the SPA inside the sandbox. The only OS account
is a synthetic passwd entry for the caller's UID/GID. Real pam_unix uses its
throwaway hash; the host's accounts, PAM policy and profiles are never mounted.
This does not test privileged UID switching or cross-UID filesystem isolation.
"""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen


SCRIPT = Path(__file__).resolve()
PRIVATE_SCRIPT = Path("/smoke_file_browser_identity.py")
SCRATCH = Path("/tmp/mebtty-smoke")
HOME = SCRATCH / "terminal-home"
WORKSPACE = HOME / "workspace"
ACCOUNT = "mebtty-smoke"
LOGIN_SHELL = "/bin/zsh" if Path("/bin/zsh").is_file() else "/bin/sh"
NAMESPACES = ("user", "mnt", "net", "pid")


def namespace_ids():
    return ",".join(str(os.stat(f"/proc/self/ns/{name}").st_ino) for name in NAMESPACES)


def prepare_auth_files(directory):
    password = secrets.token_urlsafe(24)
    password_hash = subprocess.check_output(
        ["/usr/bin/openssl", "passwd", "-6", "-stdin"], input=password + "\n", text=True
    ).strip()
    (directory / "password").write_text(password, encoding="utf-8")
    (directory / "passwd").write_text(
        f"{ACCOUNT}:{password_hash}:{os.getuid()}:{os.getgid()}::{HOME}:{LOGIN_SHELL}\n",
        encoding="utf-8",
    )
    (directory / "group").write_text(f"{ACCOUNT}:x:{os.getgid()}:\n", encoding="utf-8")
    (directory / "nsswitch.conf").write_text(
        "passwd: files\ngroup: files\nshadow: files\nhosts: files\n", encoding="utf-8"
    )
    (directory / "machine-id").write_text(secrets.token_hex(16) + "\n", encoding="utf-8")
    (directory / "pam.d").mkdir()
    (directory / "pam.d" / ACCOUNT).write_text(
        "auth required pam_unix.so nodelay\naccount required pam_unix.so\n",
        encoding="utf-8",
    )


def launch_isolated(bounded, loop, binary):
    if sys.platform != "linux" or os.getuid() == 0 or os.geteuid() != os.getuid():
        raise SystemExit("Run as an ordinary Linux user; privilege is not required or accepted.")
    repo = SCRIPT.parents[2]
    venv = Path(sys.prefix).resolve()
    if binary is not None:
        binary = binary.resolve(strict=True)
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise SystemExit("The bundled binary must be executable.")
    elif not (repo / "frontend/node_modules/.bin/vite").exists():
        raise SystemExit("Install frontend dependencies before the source smoke test.")
    for required in (
        venv / "pyvenv.cfg", venv / "bin/python",
        Path("/usr/bin/google-chrome-stable"), Path("/opt/google/chrome/chrome"),
        Path("/usr/bin/bwrap"), Path("/usr/bin/setpriv"),
    ):
        if not required.exists():
            raise SystemExit(f"Missing prerequisite: {required}")
    if not (venv / "bin/python").resolve().is_relative_to("/usr"):
        raise SystemExit("Use a venv based on the distribution Python in /usr.")

    with tempfile.TemporaryDirectory(prefix="mebtty-smoke-auth-", dir="/tmp") as temp:
        auth = Path(temp)
        prepare_auth_files(auth)
        args = [
            "/usr/bin/bwrap", "--unshare-user", "--unshare-net", "--unshare-pid",
            "--unshare-ipc", "--unshare-uts", "--die-with-parent", "--cap-drop", "ALL",
            "--clearenv", "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", str(HOME),
            "--setenv", "SMOKE_PARENT_NAMESPACES", namespace_ids(),
            "--setenv", "SMOKE_EXPECTED_UID", str(os.getuid()),
            "--ro-bind", "/usr", "/usr", "--tmpfs", "/usr/local",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/sbin", "/sbin",
            "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--ro-bind", "/opt/google/chrome", "/opt/google/chrome",
            "--proc", "/proc", "--dev", "/dev", "--perms", "01777", "--tmpfs", "/dev/shm",
            "--perms", "01777", "--tmpfs", "/tmp", "--perms", "01777", "--tmpfs", "/frontend",
            "--ro-bind", str(venv), "/venv",
            "--ro-bind", str(repo / "backend/app"), "/backend/app",
            "--ro-bind", str(SCRIPT), str(PRIVATE_SCRIPT),
            "--dir", "/etc",
        ]
        if Path("/etc/fonts").is_dir():
            args += ["--ro-bind", "/etc/fonts", "/etc/fonts"]
        for name in ("passwd", "group", "nsswitch.conf", "machine-id", "pam.d"):
            args += ["--ro-bind", str(auth / name), f"/etc/{name}"]
        args += ["--ro-bind", str(auth / "password"), "/fixture-password"]
        if binary is not None:
            args += ["--ro-bind", str(binary), "/app/mebtty"]
        else:
            for name in ("package.json", "index.html", "vite.config.js", "src", "public", "node_modules"):
                args += ["--ro-bind", str(repo / "frontend" / name), f"/frontend/{name}"]
        args += [
            "--chdir", "/", "--", "/usr/bin/setpriv", "--no-new-privs", "/venv/bin/python",
            "-I", "-B", "-u", str(PRIVATE_SCRIPT), "--inside",
        ]
        if bounded:
            args.append("--bounded")
        if binary is not None:
            args += ["--binary", "/app/mebtty"]
        args += ["--loop", loop]
        return subprocess.run(args, check=False, timeout=150).returncode


def verify_isolation():
    parent_ids = os.environ.get("SMOKE_PARENT_NAMESPACES", "").split(",")
    local_ids = namespace_ids().split(",")
    expected_uid = os.environ.get("SMOKE_EXPECTED_UID")
    if (
        SCRIPT != PRIVATE_SCRIPT
        or len(parent_ids) != len(NAMESPACES)
        or any(parent == local for parent, local in zip(parent_ids, local_ids))
        or os.geteuid() == 0
        or str(os.geteuid()) != expected_uid
        or not Path("/fixture-password").is_file()
        or not Path(f"/etc/pam.d/{ACCOUNT}").is_file()
        or Path("/run").exists()
        or Path("/home").exists()
    ):
        raise RuntimeError("Refusing to start without the disposable sandbox layout")
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    if int(status["CapEff"], 16) != 0 or status["NoNewPrivs"].strip() != "1":
        raise RuntimeError("Refusing to run with effective capabilities or privilege escalation")


@contextmanager
def serve_app(bounded, loop, binary):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    env = dict(
        os.environ,
        MEBTTY_DATABASE_URL=f"sqlite+aiosqlite:///{SCRATCH / 'smoke.sqlite3'}",
        MEBTTY_SECRET_KEY=secrets.token_urlsafe(48),
        MEBTTY_UPLOAD_DIR=str(SCRATCH / "uploads"),
        MEBTTY_PLUGIN_DIR=str(SCRATCH / "plugins"),
        MEBTTY_STATIC_DIR=str(SCRATCH / "dist"),
        MEBTTY_REGISTRATION_ENABLED="true",
        MEBTTY_PLUGIN_INSTALL_ENABLED="false",
        MEBTTY_PLUGIN_BACKEND_CODE_ENABLED="false",
        MEBTTY_ALLOW_ROOT_LOCAL_USER="false",
        MEBTTY_PAM_SERVICE=ACCOUNT,
    )
    if bounded:
        env["MEBTTY_BROWSE_ROOT"] = str(HOME)
    else:
        env.pop("MEBTTY_BROWSE_ROOT", None)
    if binary is not None:
        env.pop("MEBTTY_STATIC_DIR")
        env.update(MEBTTY_HOST="127.0.0.1", MEBTTY_PORT=str(port))
        command = [str(binary)]
    else:
        command = [sys.executable, "-I", "-B", "-m", "uvicorn", "app.main:app", "--app-dir", "/backend",
                   "--host", "127.0.0.1", "--port", str(port), "--loop", loop, "--no-access-log"]
    proc = subprocess.Popen(command, cwd=SCRATCH, env=env)
    try:
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                with urlopen(f"{base}/api/health", timeout=0.5) as response:
                    if response.status == 200:
                        break
            except (URLError, TimeoutError):
                pass
            time.sleep(0.05)
        else:
            raise RuntimeError(f"Disposable server failed readiness (exit={proc.poll()})")
        yield base
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def make_files():
    nested = WORKSPACE / "nested"
    nested.mkdir(parents=True)
    # Skip the optional zsh-newuser-install prompt in this disposable home.
    if LOGIN_SHELL.endswith("/zsh"):
        (HOME / ".zshrc").touch()
    (nested / "nested-marker.txt").write_text("nested\n", encoding="utf-8")
    (nested / ".hidden note").touch()
    many = nested / "many"
    many.mkdir()
    for index in range(60):
        (many / f"note-{index:02}.txt").touch()
    locked = WORKSPACE / "locked"
    locked.mkdir(mode=0o700)
    (locked / "locked-marker.txt").write_text("hidden\n", encoding="utf-8")
    locked.chmod(0)
    unreadable = WORKSPACE / "unreadable.txt"
    unreadable.write_text("unreadable\n", encoding="utf-8")
    unreadable.chmod(0)
    protected = WORKSPACE / "protected"
    protected.mkdir()
    readonly = protected / "readonly.txt"
    readonly.write_text("read only\n", encoding="utf-8")
    readonly.chmod(0o400)
    protected.chmod(0o555)
    editable = WORKSPACE / "editable.txt"
    editable.write_text("before\n", encoding="utf-8")
    editable.chmod(0o640)
    return nested, locked, unreadable, readonly, editable


def response_is(response, route, method="GET", **query):
    url = urlsplit(response.url)
    observed = parse_qs(url.query, keep_blank_values=True)
    return response.request.method == method and url.path == route and all(
        observed.get(key) == [str(value)] for key, value in query.items()
    )


def check_status(response, expected):
    if response.status != expected:
        try:
            detail = response.json().get("detail")
        except (TypeError, ValueError, AttributeError):
            detail = None
        if isinstance(detail, list):
            # Validation errors can include the submitted fixture password.
            detail = [(error.get("loc"), error.get("type")) for error in detail]
        raise AssertionError(
            f"{urlsplit(response.url).path} returned {response.status}, expected {expected}: {detail!r}"
        )
    return response


def run_browser(base, bounded, files):
    from playwright.sync_api import expect, sync_playwright

    nested, locked, unreadable, readonly, editable = files
    local_password = Path("/fixture-password").read_text(encoding="utf-8")
    browse_api, read_api, write_api = (f"/api/files/{operation}" for operation in ("browse", "read", "write"))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path="/usr/bin/google-chrome-stable", headless=True,
            chromium_sandbox=True, timeout=12000,
        )
        api_log = []
        try:
            owner = browser.new_context(base_url=base, locale="en-US", viewport={"width": 1400, "height": 900})
            owner.set_default_timeout(10000)
            page = owner.new_page()
            page.goto("chrome://sandbox")
            expect(page.get_by_text("You are adequately sandboxed.", exact=True)).to_be_visible()
            page.on("response", lambda response: api_log.append((
                response.request.method, urlsplit(response.url).path, response.status,
            )) if urlsplit(response.url).path.startswith("/api/") else None)
            # Configure manual save before the browser's first settings fetch.
            web_password = secrets.token_urlsafe(24)
            owner_token = check_status(owner.request.post("/api/auth/register", data={
                "username": "smoke-owner", "password": web_password,
            }), 201).json()["access_token"]
            owner_headers = {"Authorization": f"Bearer {owner_token}"}
            check_status(owner.request.put(
                "/api/settings", headers=owner_headers, data={"file_auto_save": False}
            ), 200)
            page.goto("/login")
            page.locator("#username").fill("smoke-owner")
            page.locator("#password").fill(web_password)
            with page.expect_response(lambda r: response_is(r, "/api/auth/login", "POST")) as event:
                page.locator(".login-form button[type=submit]").click()
            check_status(event.value, 200)
            page.wait_for_url("**/terminal")

            page.locator(".btn-new-terminal").click()
            dialog = page.locator(".dialog-card")
            first_shell = dialog.locator(".shell-option").first
            login_label = "Zsh" if LOGIN_SHELL.endswith("/zsh") else "SH"
            dialog.locator('input[autocomplete="username"]').fill(ACCOUNT)
            expect(first_shell).to_have_text(login_label)
            expect(first_shell).to_have_attribute("title", LOGIN_SHELL)
            expect(first_shell).to_have_attribute("aria-pressed", "true")
            expect(dialog.get_by_role("button", name=login_label, exact=True)).to_have_count(1)
            expect(dialog.get_by_role("button", name="Default", exact=True)).to_have_count(0)
            dialog.get_by_role("button", name="Bash", exact=True).click()
            expect(first_shell).to_have_attribute("aria-pressed", "false")
            dialog.get_by_role("button", name="Cancel").click()
            page.locator(".btn-new-terminal").click()
            expect(first_shell).to_have_text(login_label)
            expect(first_shell).to_have_attribute("aria-pressed", "true")
            check_status(owner.request.post("/api/sessions", headers=owner_headers, data={
                "title": "Rejected fixture login", "local_user": ACCOUNT,
                "local_password": local_password + "-incorrect", "shell": "/bin/bash",
            }), 401)
            dialog.locator('input[autocomplete="username"]').fill(ACCOUNT)
            dialog.locator('input[autocomplete="current-password"]').fill(local_password)
            with page.expect_response(lambda r: response_is(r, "/api/sessions", "POST")) as event:
                dialog.locator("button.btn-primary").click()
            session = check_status(event.value, 201).json()
            session_id = session["id"]
            assert session["status"] == "running", session["status"]
            assert session["shell"] == LOGIN_SHELL
            assert session["title"] == f"{Path(LOGIN_SHELL).name} session"
            print(f"PASS: first option selected the local login shell {LOGIN_SHELL}")
            print("PASS: real pam_unix rejected the wrong password and opened a PTY")

            # The shell runs a harmless command through the actual terminal WebSocket.
            expect(page.locator(".status-dot.connected")).to_be_visible()
            page.locator(".tab-new").click()
            password = dialog.locator('input[autocomplete="current-password"]')
            password.focus()
            page.locator(".xterm-helper-textarea").evaluate("el => el.focus()")
            expect(password).to_be_focused()
            dialog.get_by_role("button", name="Cancel").click()
            page.locator(".xterm-helper-textarea").focus()
            uid_marker = HOME / "shell-uid.txt"
            deadline = time.monotonic() + 8
            page.keyboard.type('echo "$SHELL" > "$HOME/login-shell.txt" && id -u > "$HOME/shell-uid.txt"')
            page.keyboard.press("Enter")
            while time.monotonic() < deadline:
                if uid_marker.is_file() and uid_marker.read_text(encoding="utf-8").endswith("\n"):
                    break
                time.sleep(0.05)
            else:
                raise AssertionError("Terminal did not write the UID fixture")
            assert uid_marker.read_text(encoding="utf-8") == f"{os.getuid()}\n"
            assert uid_marker.stat().st_uid == os.getuid()
            assert (HOME / "login-shell.txt").read_text().strip() == LOGIN_SHELL
            print(f"PASS: interactive PTY effective UID is {os.getuid()} (non-root)")

            # A split has its own shell and file scope. Closing it must leave
            # the authenticated parent and its original xterm instance intact.
            original = page.locator(".xterm-helper-textarea").element_handle()
            with page.expect_response(
                lambda r: response_is(r, f"/api/sessions/{session_id}/split", "POST")
            ) as event:
                page.get_by_role("button", name="Split right").click()
            child = check_status(event.value, 201).json()["id"]
            assert child != session_id
            page.wait_for_url(f"**/terminal/{child}")
            expect(page.locator(".pane-slot")).to_have_count(2)
            expect(page.locator(".status-dot.connected")).to_be_visible()
            expect(page.locator(".current .xterm-helper-textarea")).to_be_focused()
            with page.expect_response(
                lambda r: response_is(r, browse_api, session_id=child)
            ) as event:
                page.locator('button[title="File Browser"]').click()
            check_status(event.value, 200)
            page.locator('button[title="File Browser"]').click()
            page.locator(".current .xterm-helper-textarea").focus()
            page.keyboard.type("exit")
            page.keyboard.press("Enter")
            page.wait_for_url(f"**/terminal/{session_id}")
            expect(page.locator(".pane-slot")).to_have_count(1)
            assert original.evaluate("el => el.isConnected && el === document.activeElement")
            check_status(owner.request.get(f"/api/sessions/{child}", headers=owner_headers), 404)
            print("PASS: split, independent file identity, shell exit and parent focus")

            scoped = {"session_id": session_id}
            with page.expect_response(lambda r: response_is(r, browse_api, **scoped)) as event:
                page.locator('button[title="File Browser"]').click()
            assert check_status(event.value, 200).json()["path"] == str(HOME)
            sidebar = page.locator(".file-browser")

            def row(name):
                return sidebar.locator(".fb-tree-item").filter(has=page.get_by_text(name, exact=True))

            def enter_dir(path, child_marker):
                with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path=path)) as opened:
                    row(path.name).dblclick()
                assert check_status(opened.value, 200).json()["path"] == str(path)
                expect(sidebar.locator('[aria-current="location"]')).to_have_text(path.name)
                expect(row(child_marker)).to_be_visible()

            enter_dir(WORKSPACE, editable.name)
            edit_button = sidebar.get_by_role("button", name="Edit directory path")
            path_input = sidebar.get_by_role("textbox", name="Edit directory path")
            edit_button.click()
            expect(path_input).to_be_focused()
            assert path_input.evaluate("e => e.value.slice(e.selectionStart, e.selectionEnd)") == str(WORKSPACE)
            path_input.fill("/cancelled")
            path_input.press("Escape")
            expect(edit_button).to_be_visible()
            expect(row(editable.name)).to_be_visible()
            edit_button.click()
            path_input.fill("/unsubmitted")
            sidebar.locator(".fb-title").click()
            expect(edit_button).to_be_visible()
            expect(row(editable.name)).to_be_visible()
            edit_button.click()
            path_input.fill("nested")
            with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path=nested)) as event:
                path_input.press("Enter")
            check_status(event.value, 200)
            expect(row("nested-marker.txt")).to_be_visible()

            for path, target, marker in (("~", HOME, WORKSPACE.name),
                                         ("~/workspace/nested/", nested, "nested-marker.txt")):
                edit_button.click()
                path_input.fill(path)
                with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path=path)) as event:
                    path_input.press("Enter")
                assert check_status(event.value, 200).json()["path"] == str(target)
                expect(row(marker)).to_be_visible()
            print("PASS: ~ and ~/ paths resolve from the terminal user's home")

            def submit_file(path, expected, status=200):
                edit_button.click()
                path_input.fill(str(path))
                with page.expect_response(lambda r: response_is(
                    r, browse_api, **scoped, path=expected, select_file="true"
                )) as event:
                    path_input.press("Enter")
                return check_status(event.value, status)

            selected = sidebar.locator(".is-selected")
            before = len(api_log)
            last = nested / "many" / "note-59.txt"
            submit_file("many/note-59.txt", last)
            expect(selected).to_have_text(last.name)
            expect(selected).to_be_in_viewport()
            expect(sidebar.locator('[aria-current="location"]')).to_have_text("many")
            for target, status in ((WORKSPACE / "missing", 404), (unreadable, 403)):
                submit_file(target, target, status)
                expect(sidebar.get_by_role("alert")).to_contain_text(str(target))
                expect(selected).to_have_text(last.name)
                expect(sidebar.locator('[aria-current="location"]')).to_have_text("many")
            hidden = "~/workspace/nested/.hidden note"
            submit_file(hidden, hidden)
            expect(selected).to_have_text(".hidden note")
            expect(sidebar.get_by_role("alert")).to_have_count(0)
            expect(sidebar.get_by_title("Show hidden files")).to_have_class(re.compile(r"\bactive\b"))
            refresh_marker = nested / ".refresh-marker"
            refresh_marker.touch()
            expect(row(refresh_marker.name)).to_be_visible(timeout=10000)
            expect(selected).to_have_text(".hidden note")
            marker = nested / "nested-marker.txt"
            submit_file(marker, marker)
            expect(selected).to_have_text(marker.name)
            assert not any(route == read_api for _, route, _ in api_log[before:])
            row(marker.name).click()
            expect(selected).to_have_count(0)
            print("PASS: file paths reveal and select without opening, failed paths preserve selection")

            # Access denial must preserve the directory and selected file.
            row("nested-marker.txt").click()
            if bounded:
                with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path="/")) as event:
                    sidebar.locator(".fb-bc-home").click()
                check_status(event.value, 403)
                expect(sidebar.get_by_role("alert")).to_have_count(0)
                expect(sidebar.locator(".is-selected")).to_have_text("nested-marker.txt")
            edit_button.click()
            path_input.fill(str(locked))
            with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path=locked)) as event:
                path_input.press("Enter")
            check_status(event.value, 403)
            expect(sidebar.locator(".is-selected")).to_have_text("nested-marker.txt")
            edit_button.click()
            path_input.fill(str(WORKSPACE))
            with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path=WORKSPACE)) as event:
                path_input.press("Enter")
            assert check_status(event.value, 200).json()["path"] == str(WORKSPACE)
            expect(row(editable.name)).to_be_visible()
            print("PASS: absolute and relative paths, Escape, blur and denied navigation")
            expected_root = str(HOME) if bounded else "/"
            root_button = (sidebar.get_by_role("button", name=str(HOME), exact=True) if bounded
                           else sidebar.locator("button.fb-bc-home"))
            with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path=expected_root)) as event:
                root_button.click()
            root = check_status(event.value, 200).json()
            assert (root["path"], root["absolute_path"], root["parent"]) == (expected_root, expected_root, None), root
            expect(root_button).to_have_attribute("aria-current", "location")
            expect(row("workspace" if bounded else "tmp")).to_be_visible()
            expect(row("nested-marker.txt")).to_have_count(0)
            print(f"PASS: nested sidebar navigation and root breadcrumb returned {expected_root!r}")
            if not bounded:
                enter_dir(Path("/tmp"), SCRATCH.name)
                enter_dir(SCRATCH, HOME.name)
                enter_dir(HOME, WORKSPACE.name)
            enter_dir(WORKSPACE, editable.name)

            owner_browse = check_status(owner.request.get(
                browse_api, params={**scoped, "path": str(WORKSPACE)}, headers=owner_headers
            ), 200).json()
            locked_meta = next(item for item in owner_browse["items"] if item["name"] == locked.name)
            assert not locked_meta["accessible"] and locked_meta["permissions"] == "000", locked_meta
            expect(row(locked.name).locator(".fb-lock-icon")).to_be_visible()
            row(locked.name).dblclick()
            expect(row("locked-marker.txt")).to_have_count(0)
            for route, path in ((browse_api, locked), (read_api, unreadable)):
                check_status(owner.request.get(
                    route, params={**scoped, "path": str(path)}, headers=owner_headers
                ), 403)

            textarea = page.locator(".fe-textarea")
            editor_status = page.locator(".fe-status")
            with page.expect_response(lambda r: response_is(r, read_api, **scoped, path=editable)) as event:
                row(editable.name).dblclick()
            assert check_status(event.value, 200).json()["content"] == "before\n"
            expect(textarea).to_have_value("before\n")
            textarea.fill("after\n")
            with page.expect_response(lambda r: response_is(r, write_api, "PUT")) as event:
                page.get_by_role("button", name="Save", exact=True).click()
            body = event.value.request.post_data_json
            assert (body["session_id"], body["path"]) == (session_id, str(editable)), body
            check_status(event.value, 200)
            expect(editor_status).to_contain_text("Saved")
            saved = editable.stat()
            assert editable.read_bytes() == b"after\n"
            assert (saved.st_uid, saved.st_gid, stat.S_IMODE(saved.st_mode)) == (os.getuid(), os.getgid(), 0o640)

            # Expand in place so the permissions check does not depend on the
            # timing of a second navigation while the editor is open.
            row(readonly.parent.name).click()
            expect(row(readonly.name)).to_be_visible()
            with page.expect_response(lambda r: response_is(r, read_api, **scoped, path=readonly)) as event:
                row(readonly.name).dblclick()
            assert check_status(event.value, 200).json()["content"] == "read only\n"
            expect(textarea).to_have_value("read only\n")
            textarea.fill("must not persist\n")
            with page.expect_response(lambda r: response_is(r, write_api, "PUT")) as event:
                page.get_by_role("button", name="Save", exact=True).click()
            check_status(event.value, 403)
            expect(editor_status).to_have_class(re.compile(r"\berror\b"))
            expect(editor_status).to_contain_text(re.compile("permission denied", re.IGNORECASE))
            assert readonly.read_bytes() == b"read only\n"
            print("PASS: locked directory, denied read/write, and successful on-disk save/ownership")

            ticket_api = "/api/files/download-browse-ticket"
            ticket = check_status(owner.request.post(ticket_api, headers=owner_headers, data={
                **scoped, "path": str(editable),
            }), 200).json()["url"]
            assert check_status(owner.request.get(ticket), 200).body() == b"after\n"
            partial = check_status(owner.request.get(ticket, headers={"Range": "bytes=1-3"}), 206)
            assert partial.body() == b"fte" and partial.headers["content-range"] == "bytes 1-3/6"
            check_status(owner.request.post(ticket_api, headers=owner_headers, data={
                **scoped, "path": str(unreadable),
            }), 403)
            print("PASS: scoped download and byte range use file permissions")

            with page.expect_response(lambda r: response_is(r, browse_api, **scoped, path=expected_root)) as event:
                root_button.click()
            assert check_status(event.value, 200).json()["path"] == expected_root
            expect(root_button).to_have_attribute("aria-current", "location")
            print("PASS: root navigation still works while the editor is open")

            other = browser.new_context(base_url=base)
            other_token = check_status(other.request.post("/api/auth/register", data={
                "username": "smoke-other", "password": secrets.token_urlsafe(24),
            }), 201).json()["access_token"]
            other_headers = {"Authorization": f"Bearer {other_token}"}
            assert check_status(other.request.get("/api/sessions", headers=other_headers), 200).json() == []
            check_status(other.request.get(f"/api/sessions/{session_id}", headers=other_headers), 403)
            for route, path in ((browse_api, WORKSPACE), (read_api, editable)):
                params = {**scoped, "path": str(path)}
                check_status(other.request.get(route, params=params), 401)
                check_status(other.request.get(route, params=params, headers=other_headers), 404)
            check_status(other.request.put(write_api, headers=other_headers, data={
                **scoped, "path": str(editable), "content": "must not persist\n",
            }), 404)
            assert editable.read_bytes() == b"after\n"
            print("PASS: logged-out and foreign app account could not access the owner's files")
        except Exception:
            print(f"Observed API responses (last 16): {api_log[-16:]}", file=sys.stderr)
            raise
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bounded", action="store_true", help="set an explicit fixture browse root")
    parser.add_argument("--binary", type=Path, help="test the standalone build instead of source")
    parser.add_argument("--loop", choices=("auto", "asyncio"), default="auto", help="source-mode Uvicorn loop")
    parser.add_argument("--inside", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if not __debug__:
        parser.error("do not run this smoke test with Python optimizations enabled")
    if not args.inside:
        return launch_isolated(args.bounded, args.loop, args.binary)

    verify_isolation()
    os.umask(0o077)
    files = make_files()
    if args.binary is None:
        subprocess.run(
            ["/usr/bin/node", "/frontend/node_modules/vite/bin/vite.js", "build", "--outDir", str(SCRATCH / "dist")],
            cwd="/frontend", check=True, timeout=60,
        )
    with serve_app(args.bounded, args.loop, args.binary) as origin:
        run_browser(origin, args.bounded, files)
    return 0


if __name__ == "__main__":
    sys.exit(main())
