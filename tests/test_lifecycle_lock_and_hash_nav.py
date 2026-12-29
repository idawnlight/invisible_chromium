"""Regression tests for startup rollback, context re-entry, concurrent install locking, and hash navigation."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import tarfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from invisible_chromium import binary as binary_mod
from invisible_chromium import browser as browser_mod
from invisible_chromium.browser import InvisibleChromium
from invisible_chromium.page import ChromiumPage


def _open_fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def test_start_failure_releases_fds_desktop_and_temp_profile(tmp_path: Path, monkeypatch) -> None:
    bad_bin = tmp_path / "not-executable-chrome"
    bad_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    bad_bin.chmod(0o644)  # triggers PermissionError in subprocess.Popen

    desktop_closed = {"count": 0}

    class FakeDesktop:
        def start(self) -> str:
            return ":99"

        def close(self) -> None:
            desktop_closed["count"] += 1

    monkeypatch.setattr(browser_mod, "ManagedDesktop", FakeDesktop)
    monkeypatch.setattr(browser_mod, "ensure_chromium_binary", lambda _b: bad_bin)
    created_profiles: list[Path] = []
    real_mkdtemp = browser_mod.tempfile.mkdtemp

    def track_mkdtemp(*a, **kw):
        p = real_mkdtemp(*a, **kw)
        created_profiles.append(Path(p))
        return p

    monkeypatch.setattr(browser_mod.tempfile, "mkdtemp", track_mkdtemp)

    fds_before = _open_fd_count()
    br = InvisibleChromium(binary_path=bad_bin, headless=True, timezone_id=None)
    with pytest.raises(PermissionError):
        br.start()
    fds_after = _open_fd_count()

    assert fds_after == fds_before, f"leaked {fds_after - fds_before} file descriptor(s)"
    assert desktop_closed["count"] == 1, "virtual desktop was not closed on Popen failure"
    assert created_profiles and not created_profiles[0].exists(), "temp profile dir leaked"


@pytest.mark.browser
def test_reentering_context_manager_twice_terminates_second_browser_process() -> None:
    br = InvisibleChromium(seed=7, headless=True, timezone_id="UTC")
    with br:
        proc1 = br._proc
        assert proc1 is not None and proc1.poll() is None
    assert proc1.poll() is not None

    with br:
        proc2 = br._proc
        tmp_dir2 = br._temp_profile_dir
        assert proc2 is not None and proc2.poll() is None
        p = br.new_page()
        assert p.evaluate_isolated("1 + 1") == 2
    assert proc2.poll() is not None, "second browser process stayed alive after context exit"
    assert tmp_dir2 is None or not tmp_dir2.exists()


def _build_chromium_tar_gz(tmp_path: Path) -> tuple[bytes, str, str, int]:
    staging = tmp_path / "pkg"
    staging.mkdir()
    exe = staging / "chrome"
    body = b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\nexit 0\n"
    exe.write_bytes(body)
    exe.chmod(0o755)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        tf.add(exe, arcname="chrome")
    data = buf.getvalue()
    return data, hashlib.sha256(data).hexdigest(), hashlib.sha256(body).hexdigest(), len(body)


def test_concurrent_chromium_install_never_deletes_completed_dir_and_restores_on_replace_error(
    tmp_path: Path, monkeypatch
) -> None:
    import platform

    archive_bytes, expected_sha, binary_sha, binary_size = _build_chromium_tar_gz(tmp_path)
    cache_dir = tmp_path / "cache"
    monkeypatch.setenv("INVISIBLE_CHROMIUM_CACHE_DIR", str(cache_dir))
    monkeypatch.delenv("INVISIBLE_CHROMIUM_BINARY", raising=False)

    sys_key = f"{platform.system().lower()}-{platform.machine().lower()}"
    if sys_key == "linux-amd64":
        sys_key = "linux-x86_64"

    seal_file = tmp_path / "seal.json"
    seal_file.write_text(
        json.dumps(
            {
                "schema": 2,
                "tag": "chromium-test-r1",
                "version": "159.0.8154.58",
                "assets": {
                    sys_key: {
                        "url": "https://example.invalid/chrome.tar.gz",
                        "sha256": expected_sha,
                        "size_bytes": len(archive_bytes),
                        "binary_sha256": binary_sha,
                        "binary_size": binary_size,
                        "entry_rel": "chrome",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    download_calls = {"n": 0}

    def fake_download(_url: str, dest: Path) -> None:
        download_calls["n"] += 1
        dest.write_bytes(archive_bytes)

    monkeypatch.setattr(binary_mod, "_download_public_release_archive", fake_download)

    # 1. Multi-thread race downloads once and leaves directory intact.
    barrier = threading.Barrier(2)
    out: list[Path] = []
    errs: list[BaseException] = []

    def worker():
        try:
            barrier.wait(timeout=5.0)
            out.append(binary_mod.ensure_chromium_binary(seal_path=seal_file))
        except BaseException as exc:
            errs.append(exc)

    ts = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=15.0)
    assert not errs and len(out) == 2 and out[0] == out[1] and out[0].is_file()
    assert download_calls["n"] == 1

    # 2. If another installer finishes during extraction, loser preserves winner's directory.
    dest_dir = cache_dir / "chromium-test-r1"
    sentinel = dest_dir / ".winner"
    sentinel.write_text("keep", encoding="utf-8")
    tmp_arc = tmp_path / "a.tar.gz"
    tmp_arc.write_bytes(archive_bytes)
    binary_mod._extract_verified_archive(
        tmp_arc,
        expected_sha256=expected_sha,
        expected_size=len(archive_bytes),
        dest_dir=dest_dir,
    )
    assert sentinel.exists() and sentinel.read_text(encoding="utf-8") == "keep"

    # 3. Failed os.replace over a broken existing dest restores prior directory.
    broken = tmp_path / "broken_dest"
    broken.mkdir()
    prior = broken / "prior.txt"
    prior.write_text("alive", encoding="utf-8")
    real_replace = os.replace

    def fail_on_swap(src, dst, *a, **kw):
        if Path(src).name.startswith(".broken_dest-extract-") and Path(dst) == broken:
            raise OSError(13, "Simulated swap error")
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(binary_mod.os, "replace", fail_on_swap)
    with pytest.raises(OSError):
        binary_mod._extract_verified_archive(
            tmp_arc,
            expected_sha256=expected_sha,
            expected_size=len(archive_bytes),
            dest_dir=broken,
        )
    assert prior.exists() and prior.read_text(encoding="utf-8") == "alive"


def test_goto_shares_single_deadline_and_completes_on_same_document_event() -> None:
    class FakeCDP:
        def __init__(self, *, mode: str) -> None:
            self.mode = mode
            self.subs = []
            self.nav_timeouts: list[float] = []

        def subscribe(self, cb):
            self.subs.append(cb)
            return lambda: None

        def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
            if method in ("Page.enable", "Page.setLifecycleEventsEnabled"):
                return {}
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "F1"}}}
            if method == "Page.createIsolatedWorld":
                return {"executionContextId": 9}
            if method == "Page.navigate":
                self.nav_timeouts.append(timeout)
                if self.mode == "slow_hang":
                    time.sleep(0.18)
                    return {"frameId": "F1", "loaderId": "L1"}
                if self.mode == "same_doc":
                    for cb in list(self.subs):
                        cb(session_id, "Page.navigatedWithinDocument", {"frameId": "F1", "url": params["url"]})
                    return {"frameId": "F1"}
                return {"frameId": "F1", "loaderId": "L2"}
            if method == "Runtime.evaluate":
                return {"result": {"value": "loading"}}
            return {}

    # Same-document hash jump returns immediately without timing out.
    p_hash = ChromiumPage(FakeCDP(mode="same_doc"), target_id="T", session_id="S", seed=1, page_number=1, humanize=False)
    t0 = time.monotonic()
    p_hash.goto("http://127.0.0.1/page#here", wait_until="load", timeout=0.6)
    assert time.monotonic() - t0 < 0.25

    # Hanging navigation respects a single shared deadline across send + wait.
    p_hang = ChromiumPage(FakeCDP(mode="slow_hang"), target_id="T", session_id="S", seed=1, page_number=1, humanize=False)
    t1 = time.monotonic()
    with pytest.raises(TimeoutError):
        p_hang.goto("http://127.0.0.1/slow", wait_until="load", timeout=0.35)
    elapsed = time.monotonic() - t1
    assert elapsed < 0.55, f"goto exceeded single deadline budget: {elapsed:.3f}s"


@pytest.mark.browser
def test_real_browser_same_document_hash_navigation_does_not_timeout() -> None:
    html = b"<!doctype html><html><body><div id='here'>Here</div><div id='there'>There</div></body></html>"

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}/doc"
        with InvisibleChromium(seed=11, headless=True, timezone_id="UTC") as br:
            page = br.new_page()
            page.goto(base, wait_until="load", timeout=15.0)
            page.goto(base + "#here", wait_until="load", timeout=0.6)
            assert page.url.endswith("#here")
            page.goto(base + "#there", wait_until="load", timeout=0.6)
            assert page.url.endswith("#there")
    finally:
        srv.shutdown()
        srv.server_close()
