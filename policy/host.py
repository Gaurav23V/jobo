"""What differs between the two machines jobo runs on: Linux and macOS.

The one browser lookup lives here (the apply browser, enrich, `jobo doctor`,
`./setup.sh` and the browser tests all use it), so they cannot disagree about
which browser jobo would start.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Callable

# Brave is never picked: it is the user's everyday browser, not jobo's.
PATH_CANDIDATES = ("chromium", "chromium-browser", "google-chrome-stable", "google-chrome")
# Binaries inside the macOS app bundles, in order of preference.
MAC_APP_BINARIES = (
    "Google Chrome.app/Contents/MacOS/Google Chrome",
    "Chromium.app/Contents/MacOS/Chromium",
)


def is_macos(platform: str | None = None) -> bool:
    return (platform or sys.platform) == "darwin"


def mac_app_dirs(home: Path | None = None) -> list[Path]:
    return [Path("/Applications"), (home or Path.home()) / "Applications"]


def _is_brave(path: str) -> bool:
    return "brave" in os.path.realpath(path).lower()


def find_chrome(
    override: str = "",
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    app_dirs: list[Path] | None = None,
) -> str | None:
    """The Chrome/Chromium binary jobo should start, None when there is none.

    `override` (JOBO_CHROME_BIN) wins when it is a file; a macOS `.app` stands
    for the binary inside it. macOS keeps browsers in app bundles that are not
    on PATH, so those are looked at before PATH.
    """
    override = (override or "").strip()
    if override:
        path = Path(override)
        if path.suffix == ".app":
            path = path / "Contents" / "MacOS" / path.stem
        if path.is_file():
            return str(path)
    if is_macos(platform):
        for binary in MAC_APP_BINARIES:
            for folder in mac_app_dirs() if app_dirs is None else app_dirs:
                candidate = folder / binary
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    return str(candidate)
    for name in PATH_CANDIDATES:
        path = which(name)
        if path and not _is_brave(path):
            return path
    return None


def chrome_install_hint(platform: str | None = None) -> str:
    if is_macos(platform):
        return "brew install --cask google-chrome"
    return "sudo apt install chromium"


def manual_run_note(root: Path) -> str:
    """macOS has no schedule yet (no cron, no launchd): say how a run is started."""
    return f"runs are manual for now: bash {root / 'scripts' / 'daily_pipeline.sh'}"
