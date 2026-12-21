"""BLIP LAN CLI core package."""

import sys

__version__ = "1.0.1"


def configure_stdio() -> None:
    """Use UTF-8 for console/redirected output so Russian text never crashes."""

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
