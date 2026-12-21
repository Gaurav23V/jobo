"""Which Chromium the browser test suites launch.

Order: $JOBO_TEST_CHROMIUM, /usr/bin/chromium if it exists, `chromium` /
`chromium-browser` on PATH. Falls back to /usr/bin/chromium so a missing
browser fails the same way it always did.
"""
from __future__ import annotations

import os
import shutil


def chromium_bin() -> str:
    env = os.environ.get("JOBO_TEST_CHROMIUM", "").strip()
    if env and os.path.exists(env):
        return env
    if os.path.exists("/usr/bin/chromium"):
        return "/usr/bin/chromium"
    return shutil.which("chromium") or shutil.which("chromium-browser") or "/usr/bin/chromium"
