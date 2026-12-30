"""Pre-launch Chromium seal enforcement tests for invisible_chromium."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from invisible_chromium import EngineMismatch, ensure_chromium_binary


def _write_exe(path: Path, body: bytes) -> tuple[Path, str, int]:
    path.write_bytes(body)
    path.chmod(0o755)
    return path, hashlib.sha256(body).hexdigest(), len(body)


def test_explicit_binary_path_enforces_seal_and_provenance(tmp_path: Path, monkeypatch) -> None:
    good, sha, size = _write_exe(
        tmp_path / "chrome",
        b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\nexit 0\n",
    )
    stock, stock_sha, stock_size = _write_exe(
        tmp_path / "stock-chrome",
        b"#!/bin/sh\necho stock\n",
    )
    tampered, _, _ = _write_exe(
        tmp_path / "tampered-chrome",
        b"#!/bin/sh\n# INVISIBLE_CHROMIUM_PROFILE\n# extra\nexit 0\n",
    )

    seal_file = tmp_path / "seal.json"
    seal_file.write_text(
        json.dumps(
            {
                "schema": 2,
                "engine": "chromium",
                "tag": "chromium-local-r2",
                "version": "159.0.8154.112",
                "binary_sha256": sha,
                "binary_size": size,
                "assets": {},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("INVISIBLE_CHROMIUM_SEAL_FILE", str(seal_file))

    assert ensure_chromium_binary(good) == good.resolve()

    with pytest.raises(EngineMismatch, match="binary sha256 mismatch"):
        ensure_chromium_binary(tampered)

    stock_seal = tmp_path / "stock-seal.json"
    stock_seal.write_text(
        json.dumps(
            {
                "schema": 2,
                "engine": "chromium",
                "tag": "chromium-stock-r1",
                "version": "159.0.8154.112",
                "binary_sha256": stock_sha,
                "binary_size": stock_size,
                "assets": {},
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(EngineMismatch, match="provenance"):
        ensure_chromium_binary(stock, seal_path=stock_seal)


def test_default_launch_args_disable_component_updater_and_ai_models(
    tmp_path: Path, monkeypatch
) -> None:
    from invisible_chromium import browser as browser_mod
    from invisible_chromium.browser import InvisibleChromium

    fake_bin = tmp_path / "chrome"
    fake_bin.write_bytes(b"#!/bin/sh\n")
    fake_bin.chmod(0o755)

    captured: list[list[str]] = []

    class FakeDesktop:
        def start(self) -> str:
            return ":99"

        def close(self) -> None:
            pass

    def _fake_popen(argv, **_kw):
        captured.append(list(argv))
        raise RuntimeError("stop-after-capture")

    monkeypatch.setattr(browser_mod, "ManagedDesktop", FakeDesktop)
    monkeypatch.setattr(browser_mod, "ensure_chromium_binary", lambda _b: fake_bin)
    monkeypatch.setattr(browser_mod.subprocess, "Popen", _fake_popen)

    br = InvisibleChromium(
        binary_path=fake_bin,
        headless=True,
        timezone_id=None,
        extra_args=["--disable-features=CustomFeature"],
    )
    with pytest.raises(RuntimeError, match="stop-after-capture"):
        br.start()

    assert len(captured) == 1
    argv = captured[0]
    assert "--disable-component-update" in argv
    assert "--disable-background-networking" in argv
    df = [a for a in argv if a.startswith("--disable-features=")]
    assert len(df) == 1
    feats = set(df[0].split("=", 1)[1].split(","))
    assert {
        "CustomFeature",
        "OptimizationHints",
        "OptimizationTargetPrediction",
        "OptimizationGuideModelExecution",
    }.issubset(feats)
