"""Fast unit tests for hardware profile validation, binary seal, and humanized planners."""
from __future__ import annotations

import pytest

from invisible_chromium.binary import load_seal
from invisible_chromium.humanize import KEY_TABLE, HumanController
from invisible_chromium.profile import (
    LINUX_INTEL_MESA_RENDERERS,
    DesktopHardwareProfile,
)


def test_default_hardware_profile_json() -> None:
    p = DesktopHardwareProfile()
    d = p.to_dict()
    assert d == {
        "hardwareConcurrency": 8,
        "deviceMemory": 8,
        "cpuPerformance": 3,
        "normalizeWebgl": True,
        "webglVendor": "Google Inc. (Intel)",
        "webglRenderer": "ANGLE (Intel, Mesa Intel(R) UHD Graphics 630 (CFL GT2), OpenGL 4.6)",
    }


def test_hardware_profile_validation() -> None:
    with pytest.raises(ValueError, match="device_memory_gb"):
        DesktopHardwareProfile(device_memory_gb=6)
    with pytest.raises(ValueError, match="hardware_concurrency"):
        DesktopHardwareProfile(hardware_concurrency=0)
    with pytest.raises(ValueError, match="cpu_performance"):
        DesktopHardwareProfile(cpu_performance=5)


def test_hardware_profile_seed_determinism_and_diversity() -> None:
    a1 = DesktopHardwareProfile.from_seed(101)
    a2 = DesktopHardwareProfile.from_seed(101)
    assert a1 == a2

    renderers = {DesktopHardwareProfile.from_seed(s).webgl_renderer for s in range(1, 60)}
    assert len(renderers) >= 3
    valid_renderers = {r for _, r in LINUX_INTEL_MESA_RENDERERS}
    assert renderers.issubset(valid_renderers)


def test_invisible_chromium_defaults_to_seed_derived_profile() -> None:
    from invisible_chromium import InvisibleChromium

    b1 = InvisibleChromium(seed=101)
    b2 = InvisibleChromium(seed=101)
    assert b1.hardware_profile == b2.hardware_profile == DesktopHardwareProfile.from_seed(101)

    profiles = {
        (
            InvisibleChromium(seed=s).hardware_profile.hardware_concurrency,
            InvisibleChromium(seed=s).hardware_profile.device_memory_gb,
            InvisibleChromium(seed=s).hardware_profile.webgl_renderer,
        )
        for s in range(1, 60)
    }
    assert len(profiles) >= 5

    explicit = DesktopHardwareProfile(hardware_concurrency=4, device_memory_gb=4)
    assert InvisibleChromium(seed=101, profile=explicit).hardware_profile == explicit


def test_seal_metadata_is_valid() -> None:
    from invisible_chromium.binary import DEFAULT_SEAL_PATH

    seal = load_seal(DEFAULT_SEAL_PATH)
    assert seal["version"] == "159.0.8154.112"
    asset = seal["assets"]["linux-x86_64"]
    assert len(asset["sha256"]) == 64
    assert asset["size_bytes"] > 100_000_000
    assert asset["entry_rel"] == "chrome"
    assert asset["url"].startswith(
        "https://github.com/idawnlight/chromium_antidetect_patch/releases/download/"
    )


def test_binary_downloader_uses_direct_public_release_only() -> None:
    import inspect
    from invisible_chromium import binary

    src = inspect.getsource(binary)
    assert "api.github.com" not in src
    assert "gh auth" not in src
    assert "GITHUB_TOKEN" not in src
    assert "GH_TOKEN" not in src


def test_key_table_mappings() -> None:
    assert KEY_TABLE["a"]["code"] == "KeyA"
    assert KEY_TABLE["a"]["requires_shift"] is False
    assert KEY_TABLE["a"]["windowsVirtualKeyCode"] == 65

    assert KEY_TABLE["A"]["code"] == "KeyA"
    assert KEY_TABLE["A"]["requires_shift"] is True
    assert KEY_TABLE["A"]["windowsVirtualKeyCode"] == 65

    assert KEY_TABLE["!"]["code"] == "Digit1"
    assert KEY_TABLE["!"]["requires_shift"] is True
    assert KEY_TABLE["!"]["windowsVirtualKeyCode"] == 49

    assert KEY_TABLE["Enter"]["windowsVirtualKeyCode"] == 13
    assert KEY_TABLE["Enter"]["text"] == "\r"
    assert KEY_TABLE["Shift"]["code"] == "ShiftLeft"


def test_human_controller_seed_reproducibility() -> None:
    viewport = (1280.0, 720.0)
    box = (400.0, 300.0, 140.0, 44.0)

    moves_1: list[tuple[float, float]] = []
    hc1 = HumanController(seed=777, max_motion_seconds=0.05)
    land1 = hc1.approach_box(box, viewport, lambda x, y: moves_1.append((x, y)))

    moves_2: list[tuple[float, float]] = []
    hc2 = HumanController(seed=777, max_motion_seconds=0.05)
    land2 = hc2.approach_box(box, viewport, lambda x, y: moves_2.append((x, y)))

    hc3 = HumanController(seed=888, max_motion_seconds=0.05)
    land3 = hc3.approach_box(box, viewport, lambda x, y: None)

    assert land1 == land2
    assert land1 != land3
    # Landing is inside box and not on exact center (470.0, 322.0)
    assert 400.0 < land1[0] < 540.0
    assert 300.0 < land1[1] < 344.0
    assert (round(land1[0], 3), round(land1[1], 3)) != (470.0, 322.0)


def test_pipe_cdp_post_and_auth_callback_do_not_deadlock_reader() -> None:
    import json
    import os
    import threading
    from invisible_chromium.browser import InvisibleChromium
    from invisible_chromium.cdp import PipeCDPConnection

    c_r, s_w = os.pipe()
    s_r, c_w = os.pipe()
    conn = PipeCDPConnection(c_r, c_w)
    received: list[dict] = []
    got_two = threading.Event()

    def peer_reader() -> None:
        buf = bytearray()
        while not got_two.is_set():
            chunk = os.read(s_r, 4096)
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                idx = buf.find(0)
                if idx < 0:
                    break
                msg = json.loads(bytes(buf[:idx]).decode("utf-8"))
                del buf[: idx + 1]
                received.append(msg)
                if len(received) >= 2:
                    got_two.set()

    t = threading.Thread(target=peer_reader, daemon=True)
    t.start()
    try:
        br = InvisibleChromium.__new__(InvisibleChromium)
        br._cdp = conn
        br._proxy_user = "alice"
        br._proxy_pass = "secret"
        conn.subscribe(br._on_browser_event)

        for ev in (
            {
                "sessionId": "s1",
                "method": "Fetch.requestPaused",
                "params": {"requestId": "r1"},
            },
            {
                "sessionId": "s1",
                "method": "Fetch.authRequired",
                "params": {"requestId": "r2"},
            },
        ):
            os.write(s_w, json.dumps(ev).encode("utf-8") + b"\x00")

        assert got_two.wait(timeout=2.0), f"expected 2 non-blocking Fetch replies, got {received}"
        assert [m["method"] for m in received] == [
            "Fetch.continueRequest",
            "Fetch.continueWithAuth",
        ]
    finally:
        conn.close()
        for fd in (s_w, s_r):
            try:
                os.close(fd)
            except OSError:
                pass


def test_browser_cookies_url_filter_and_page_goto_commit_and_timeout() -> None:
    import pytest
    from invisible_chromium.browser import InvisibleChromium
    from invisible_chromium.page import ChromiumPage

    class FakeCDP:
        def __init__(self, never_load: bool = False) -> None:
            self.never_load = never_load
            self.subs = []

        def subscribe(self, cb):
            self.subs.append(cb)
            return lambda: None

        def send(self, method: str, params=None, *, session_id=None, timeout=30.0):
            if method == "Storage.getCookies":
                return {
                    "cookies": [
                        {"name": "a", "domain": ".alpha.test", "path": "/", "secure": False},
                        {"name": "b", "domain": "beta.test", "path": "/app", "secure": True},
                    ]
                }
            if method in ("Page.enable", "Runtime.enable"):
                return {}
            if method == "Page.setLifecycleEventsEnabled":
                return {}
            if method == "Page.getFrameTree":
                return {"frameTree": {"frame": {"id": "F1"}}}
            if method == "Page.createIsolatedWorld":
                return {"executionContextId": 7}
            if method == "Page.navigate":
                for cb in list(self.subs):
                    cb(session_id, "Page.frameNavigated", {"frame": {"id": "F1"}})
                return {"frameId": "F1"}
            if method == "Runtime.evaluate":
                return {"result": {"value": "loading" if self.never_load else "complete"}}
            return {}

    br = InvisibleChromium.__new__(InvisibleChromium)
    br._cdp = FakeCDP()
    assert [c["name"] for c in br.cookies(["http://sub.alpha.test/home"])] == ["a"]
    assert [c["name"] for c in br.cookies(["http://beta.test/app/x"])] == []
    assert [c["name"] for c in br.cookies(["https://beta.test/app/x"])] == ["b"]

    fast_cdp = FakeCDP(never_load=True)
    page = ChromiumPage(fast_cdp, target_id="T1", session_id="S1", seed=1, page_number=1, humanize=False, max_motion_seconds=0.1)
    # commit succeeds immediately via frameNavigated even while readyState is still "loading"
    assert page.goto("https://alpha.test/", wait_until="commit", timeout=0.4) == {"frameId": "F1"}
    # load raises TimeoutError when neither load event nor readyState=='complete' arrives
    with pytest.raises(TimeoutError):
        page.goto("https://alpha.test/", wait_until="load", timeout=0.25)


def test_press_combo_modifiers_omit_native_vk_and_map_numpad_keypad() -> None:
    hc = HumanController(seed=123, enabled=False)
    emitted: list[dict] = []
    hc.press_combo("Control+KeyA", lambda **kw: emitted.append(kw))
    hc.press_combo("Control+V", lambda **kw: emitted.append(kw))
    hc.press_combo("NumpadEnter", lambda **kw: emitted.append(kw))

    for ev in emitted:
        assert "nativeVirtualKeyCode" not in ev

    ctrl_d, a_d, a_u, ctrl_u = emitted[:4]
    assert ctrl_d["modifiers"] == 2 and ctrl_d["type"] == "rawKeyDown"
    assert a_d["modifiers"] == 2 and a_d["type"] == "rawKeyDown" and a_d["key"] == "a"
    assert a_d["text"] is None and a_d["unmodifiedText"] == "a"
    assert a_u["modifiers"] == 2 and ctrl_u["modifiers"] == 0

    _, v_d, _, _ = emitted[4:8]
    assert v_d["modifiers"] == 2 and v_d["key"] == "v" and v_d["code"] == "KeyV"
    assert v_d["windowsVirtualKeyCode"] == 86 and v_d["text"] is None

    numpad_d, numpad_u = emitted[8:10]
    assert numpad_d["isKeypad"] is True and numpad_d["location"] == 0
    assert numpad_u["isKeypad"] is True and numpad_u["location"] == 0


def test_pipe_cdp_connection_target_crashed_aborts_inflight_and_clears_on_navigate() -> None:
    import os
    import threading
    from invisible_chromium.cdp import CDPError, PipeCDPConnection

    c_read, p_write = os.pipe()
    p_read, c_write = os.pipe()
    conn = PipeCDPConnection(p_read, p_write)
    try:
        box: list[Exception] = []

        def _inflight() -> None:
            try:
                conn.send("Runtime.evaluate", {"expression": "1"}, session_id="S-DEAD", timeout=5.0)
            except Exception as exc:
                box.append(exc)

        t = threading.Thread(target=_inflight)
        t.start()
        while not conn._pending:
            pass

        os.write(c_write, b'{"method":"Inspector.targetCrashed","sessionId":"S-DEAD","params":{}}\x00')
        t.join(timeout=1.0)
        assert not t.is_alive()
        assert len(box) == 1 and isinstance(box[0], CDPError)
        assert "Target crashed" in str(box[0])

        with pytest.raises(CDPError, match="Target crashed"):
            conn.send("Page.captureScreenshot", {}, session_id="S-DEAD", timeout=1.0)

        # Navigating clears crashed state so Sad Tab recovery succeeds.
        nav_out: list[dict] = []

        def _nav() -> None:
            nav_out.append(conn.send("Page.navigate", {"url": "about:blank"}, session_id="S-DEAD", timeout=1.0))

        t2 = threading.Thread(target=_nav)
        t2.start()
        while not conn._pending:
            pass
        mid = next(iter(conn._pending))
        os.write(c_write, f'{{"id":{mid},"result":{{"frameId":"F1"}}}}\x00'.encode("utf-8"))
        t2.join(timeout=1.0)
        assert nav_out == [{"frameId": "F1"}]
    finally:
        for fd in (c_read, c_write):
            try:
                os.close(fd)
            except OSError:
                pass
        conn.close()
