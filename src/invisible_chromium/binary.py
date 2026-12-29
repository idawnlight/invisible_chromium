"""Binary discovery, verification, and public GitHub Release installation."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import sys
import tarfile
import tempfile
import threading
import time
from typing import Iterator
import urllib.error
import urllib.request

from invisible_core.chromium_seal import (
    ChromiumSeal,
    chromium_engine_problems,
    host_sys_key,
    load_chromium_seal_obj,
    probe_chromium_binary,
    verify_chromium_engine,
)
from invisible_core.download import file_lock
from invisible_core.seal import EngineMismatch

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_SEAL_PATH = PACKAGE_DIR / "seal.json"

DOWNLOAD_ATTEMPTS = 3
DOWNLOAD_BACKOFF_S = (2.0, 8.0)
TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})


def active_seal(seal_path: str | os.PathLike[str] | None = None) -> ChromiumSeal:
    """Return the active :class:`ChromiumSeal` (honoring ``INVISIBLE_CHROMIUM_SEAL_FILE``)."""
    return load_chromium_seal_obj(seal_path, default_path=DEFAULT_SEAL_PATH)


def load_seal(seal_path: str | os.PathLike[str] | None = None) -> dict:
    return active_seal(seal_path).to_dict()


def cache_root() -> Path:
    override = os.environ.get("INVISIBLE_CHROMIUM_CACHE_DIR")
    if override:
        return Path(override).expanduser().resolve()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return base / "invisible-chromium"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_verified_install(dest_dir: Path, entry_rel: str, expected_sha256: str) -> bool:
    marker = dest_dir / ".verified-seal-sha256"
    entry = dest_dir / entry_rel
    try:
        return (
            entry.is_file()
            and marker.is_file()
            and marker.read_text(encoding="utf-8").strip() == expected_sha256
        )
    except OSError:
        return False


def _extract_verified_archive(
    archive: Path,
    *,
    expected_sha256: str,
    expected_size: int | None,
    dest_dir: Path,
    entry_rel: str = "chrome",
) -> Path:
    actual_size = archive.stat().st_size
    if expected_size is not None and actual_size != expected_size:
        raise RuntimeError(
            f"Chromium archive size mismatch for {archive}: "
            f"expected {expected_size} bytes, got {actual_size} bytes"
        )
    actual_sha = _sha256_file(archive)
    if actual_sha != expected_sha256:
        raise RuntimeError(
            f"Chromium archive SHA256 mismatch for {archive}: "
            f"expected {expected_sha256}, got {actual_sha}"
        )
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(
        tempfile.mkdtemp(prefix=f".{dest_dir.name}-extract-", dir=str(dest_dir.parent))
    )
    os.chmod(tmp_dir, 0o755)
    try:
        with tarfile.open(archive, mode="r:gz") as tf:
            for member in tf.getmembers():
                member_path = (tmp_dir / member.name).resolve()
                if not str(member_path).startswith(str(tmp_dir.resolve())):
                    raise RuntimeError(f"Unsafe tar member path: {member.name}")
            tf.extractall(tmp_dir, filter="fully_trusted")
        marker = tmp_dir / ".verified-seal-sha256"
        marker.write_text(expected_sha256 + "\n", encoding="utf-8")

        # Never delete a verified installation that a concurrent installer just landed.
        if _is_verified_install(dest_dir, entry_rel, expected_sha256):
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return dest_dir

        backup_dir: Path | None = None
        if dest_dir.exists():
            backup_dir = Path(
                tempfile.mkdtemp(prefix=f".{dest_dir.name}-prev-", dir=str(dest_dir.parent))
            )
            shutil.rmtree(backup_dir, ignore_errors=True)
            try:
                os.replace(dest_dir, backup_dir)
            except OSError:
                backup_dir = None
                shutil.rmtree(dest_dir, ignore_errors=True)

        try:
            os.replace(tmp_dir, dest_dir)
        except OSError:
            if _is_verified_install(dest_dir, entry_rel, expected_sha256):
                shutil.rmtree(tmp_dir, ignore_errors=True)
                if backup_dir is not None and backup_dir.exists():
                    shutil.rmtree(backup_dir, ignore_errors=True)
                return dest_dir
            if backup_dir is not None and backup_dir.exists() and not dest_dir.exists():
                try:
                    os.replace(backup_dir, dest_dir)
                except OSError:
                    pass
            raise
        else:
            if backup_dir is not None and backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    return dest_dir


def _is_transient_download_error(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in TRANSIENT_HTTP_CODES
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


def _download_public_release_archive(url: str, dest_file: Path) -> None:
    asset_name = url.rsplit("/", 1)[-1]
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "invisible-chromium"}
            )
            with urllib.request.urlopen(req, timeout=600) as resp, dest_file.open(
                "wb"
            ) as out_f:
                shutil.copyfileobj(resp, out_f, length=1024 * 1024)
            return
        except Exception as exc:
            if attempt == DOWNLOAD_ATTEMPTS or not _is_transient_download_error(exc):
                raise
            wait_s = DOWNLOAD_BACKOFF_S[attempt - 1]
            print(
                f"  {asset_name}: attempt {attempt} of {DOWNLOAD_ATTEMPTS} failed "
                f"({exc}); retrying in {wait_s:.0f}s",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(wait_s)


def ensure_chromium_binary(
    binary_path: str | os.PathLike[str] | None = None,
    *,
    seal_path: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve, verify against the active Chromium seal, or install the sealed Chromium binary.

    Every path — explicit ``binary_path``, ``INVISIBLE_CHROMIUM_BINARY``, cached
    directory, or fresh download — is verified with :func:`verify_chromium_engine`
    before returning, mirroring Firefox's ``verify_engine`` contract.
    """
    seal = active_seal(seal_path)
    sys_key = host_sys_key()

    if binary_path is not None:
        resolved = Path(binary_path).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"Chromium binary not found: {resolved}")
        return verify_chromium_engine(
            resolved, seal, source=f"binary_path={binary_path}", sys_key=sys_key
        )

    env_bin = os.environ.get("INVISIBLE_CHROMIUM_BINARY")
    if env_bin:
        resolved = Path(env_bin).expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(
                f"INVISIBLE_CHROMIUM_BINARY points to missing file: {resolved}"
            )
        return verify_chromium_engine(
            resolved,
            seal,
            source=f"INVISIBLE_CHROMIUM_BINARY={env_bin}",
            sys_key=sys_key,
        )

    asset = seal.asset_for(sys_key)
    if asset is None:
        raise RuntimeError(
            f"No Chromium binary asset recorded in seal for platform {sys_key}"
        )

    tag = seal.tag
    expected_sha = asset.sha256
    expected_size = asset.size_bytes
    entry_rel = asset.entry_rel

    install_dir = cache_root() / tag
    entry = install_dir / entry_rel
    if _is_verified_install(install_dir, entry_rel, expected_sha):
        try:
            if not chromium_engine_problems(probe_chromium_binary(entry), seal, sys_key=sys_key):
                return entry
        except OSError:
            pass

    install_dir.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(install_dir.parent / f".install-{tag}.lock"):
        if _is_verified_install(install_dir, entry_rel, expected_sha):
            try:
                if not chromium_engine_problems(probe_chromium_binary(entry), seal, sys_key=sys_key):
                    return entry
            except OSError:
                pass
        with tempfile.NamedTemporaryFile(
            prefix="chromium-download-",
            suffix=".tar.gz",
            dir=str(install_dir.parent),
            delete=False,
        ) as tmp_f:
            tmp_archive = Path(tmp_f.name)
        try:
            _download_public_release_archive(asset.url, tmp_archive)
            _extract_verified_archive(
                tmp_archive,
                expected_sha256=expected_sha,
                expected_size=expected_size,
                dest_dir=install_dir,
                entry_rel=entry_rel,
            )
        finally:
            tmp_archive.unlink(missing_ok=True)

    return verify_chromium_engine(
        install_dir / entry_rel, seal, source=f"cached:{tag}", sys_key=sys_key
    )
