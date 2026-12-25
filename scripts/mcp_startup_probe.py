#!/usr/bin/env python3
"""A fresh interpreter for the tool server's startup tests (test_opencode_tool_server.py).

  serve SECONDS [ignored args]  run module4/tool_server.py as opencode does, but make the
                                first heavy import sleep SECONDS (a cold, loaded machine)
  imports                       print (JSON) which heavy modules `import module4.tool_server`
                                loaded, and whether module4 still exports the runner
"""

from __future__ import annotations

import json
import runpy
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

# Third-party packages and jobo modules the MCP handshake must not wait for.
HEAVY = ("sqlalchemy", "pydantic", "websocket", "policy.personal", "module3.llm") + tuple(
    f"module4.{name}" for name in (
        "runner", "agent_driver", "bitwarden", "cdp_browser", "clicker", "form_filler", "guards",
        "password_reset", "submission_audit", "uploader"))


class SlowFirstHeavyImport:
    def __init__(self, seconds: float):
        self.seconds, self.slept = seconds, False

    def find_spec(self, name, path=None, target=None):
        if name in HEAVY and not self.slept:
            self.slept = True
            time.sleep(self.seconds)
        return None


def main() -> int:
    if sys.argv[1] == "serve":
        sys.meta_path.insert(0, SlowFirstHeavyImport(float(sys.argv[2])))
        runpy.run_path(str(REPO / "module4" / "tool_server.py"), run_name="__main__")
        return 0
    import module4.tool_server  # noqa: F401

    loaded = [name for name in HEAVY if name in sys.modules]
    import module4
    from module4 import Module4Result, run_module4

    import module4.runner

    exports = run_module4 is module4.runner.run_module4 and Module4Result is module4.runner.Module4Result
    print(json.dumps({"loaded": loaded, "exports": exports and module4.run_module4 is run_module4}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
