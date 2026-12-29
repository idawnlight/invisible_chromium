"""Stealth Linux Desktop Chromium controller powered by native C++ patches and invisible_core."""
from ._version import __version__
from .binary import (
    ChromiumSeal,
    EngineMismatch,
    active_seal,
    ensure_chromium_binary,
    load_seal,
    verify_chromium_engine,
)
from .browser import InvisibleChromium
from .cdp import CDPError, PipeCDPConnection
from .page import ChromiumPage, ElementTimeoutError, Locator, PageEvaluationError
from .profile import DesktopHardwareProfile

__all__ = [
    "__version__",
    "CDPError",
    "ChromiumPage",
    "ChromiumSeal",
    "DesktopHardwareProfile",
    "ElementTimeoutError",
    "EngineMismatch",
    "InvisibleChromium",
    "Locator",
    "PageEvaluationError",
    "PipeCDPConnection",
    "active_seal",
    "ensure_chromium_binary",
    "load_seal",
    "verify_chromium_engine",
]
