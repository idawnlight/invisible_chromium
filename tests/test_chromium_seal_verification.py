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
