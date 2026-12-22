"""Which Chromium the browser test suites launch.

Order: $JOBO_TEST_CHROMIUM, /usr/bin/chromium if it exists, `chromium` /
`chromium-browser` on PATH; on macOS then the Chrome/Chromium app (the shared
lookup, policy/host.py). Falls back to /usr/bin/chromium so a missing browser
fails the same way it always did.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from policy import host  # noqa: E402


def chromium_bin() -> str:
    env = os.environ.get("JOBO_TEST_CHROMIUM", "").strip()
    if env and os.path.exists(env):
        return env
    if os.path.exists("/usr/bin/chromium"):
        return "/usr/bin/chromium"
    found = shutil.which("chromium") or shutil.which("chromium-browser")
    if not found and host.is_macos():
        found = host.find_chrome()
    return found or "/usr/bin/chromium"


def playwright_executable() -> str | None:
    """For suites that launch through Playwright: None = Playwright's own browser
    (Linux, unchanged). macOS uses the installed one, not a Playwright download."""
    return chromium_bin() if host.is_macos() else None
