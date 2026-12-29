"""Unit tests for InvisibleChromium native proxy auth environment plumbing."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest import mock

from invisible_chromium.browser import InvisibleChromium


def test_invisible_chromium_sets_native_proxy_auth_env_on_start(tmp_path: Path):
    captured_env: dict[str, str] = {}

    class _FakePipe:
        def __init__(self, *, read_fd, write_fd):
            os.close(read_fd)
            os.close(write_fd)

        def subscribe(self, cb):
            pass

        def send(self, method, params=None, *, session_id=None, timeout=None):
            if method == "Browser.getVersion":
                return {"product": "Chrome/159.0"}
            return {}

        def close(self):
            pass

    class _FakeProc:
        pid = 424242
        stderr = None

        def poll(self):
            return 0

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    def fake_popen(args, env=None, **kwargs):
        captured_env.update(env or {})
        return _FakeProc()

    browser = InvisibleChromium(
        binary_path=tmp_path / "chrome",
        headless=False,
        proxy="http://user1:pass1@127.0.0.1:1081",
        user_data_dir=tmp_path / "prof",
    )
    with (
        mock.patch("invisible_chromium.browser.ensure_chromium_binary", return_value=tmp_path / "chrome"),
        mock.patch.dict("os.environ", {"DISPLAY": ":99"}, clear=False),
        mock.patch("invisible_chromium.browser.subprocess.Popen", side_effect=fake_popen),
        mock.patch("invisible_chromium.browser.PipeCDPConnection", side_effect=_FakePipe),
    ):
        browser.start()
        try:
            assert "INVISIBLE_CHROMIUM_PROXY_AUTH" in captured_env
            payload = json.loads(captured_env["INVISIBLE_CHROMIUM_PROXY_AUTH"])
            assert payload == {
                "server": "http://127.0.0.1:1081",
                "username": "user1",
                "password": "pass1",
            }
        finally:
            browser.close()


def test_invisible_chromium_scrubs_ambient_proxy_auth_env_when_unauthenticated(tmp_path: Path):
    captured_env: dict[str, str] = {}

    class _FakePipe:
        def __init__(self, *, read_fd, write_fd):
            os.close(read_fd)
            os.close(write_fd)

        def subscribe(self, cb):
            pass

        def send(self, method, params=None, *, session_id=None, timeout=None):
            if method == "Browser.getVersion":
                return {"product": "Chrome/159.0"}
            return {}

        def close(self):
            pass

    class _FakeProc:
        pid = 424243
        stderr = None

        def poll(self):
            return 0

        def terminate(self):
            pass

        def wait(self, timeout=None):
            return 0

    def fake_popen(args, env=None, **kwargs):
        captured_env.update(env or {})
        return _FakeProc()

    browser = InvisibleChromium(
        binary_path=tmp_path / "chrome",
        headless=False,
        proxy="http://127.0.0.1:1082",
        user_data_dir=tmp_path / "prof2",
    )
    with (
        mock.patch("invisible_chromium.browser.ensure_chromium_binary", return_value=tmp_path / "chrome"),
        mock.patch.dict(
            "os.environ",
            {
                "DISPLAY": ":99",
                "INVISIBLE_CHROMIUM_PROXY_AUTH": '{"username":"stale","password":"leak"}',
            },
            clear=False,
        ),
        mock.patch("invisible_chromium.browser.subprocess.Popen", side_effect=fake_popen),
        mock.patch("invisible_chromium.browser.PipeCDPConnection", side_effect=_FakePipe),
    ):
        browser.start()
        try:
            assert "INVISIBLE_CHROMIUM_PROXY_AUTH" not in captured_env
        finally:
            browser.close()
