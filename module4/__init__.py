"""Module 4 - autonomous application submission via an OpenCode-driven browser.

The runner is imported lazily: importing the package (as the tool server and the
guards do) must stay fast so OpenCode's MCP handshake finishes before the first
model request.
"""

from __future__ import annotations

__all__ = ["Module4Result", "run_module4"]


def __getattr__(name: str):
    if name in __all__:
        from module4 import runner

        return getattr(runner, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
