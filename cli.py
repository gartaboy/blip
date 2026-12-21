#!/usr/bin/env python3
"""Convenience entry point: ``python cli.py [args]``."""

from blip_cli import configure_stdio
from blip_cli.cli import main

if __name__ == "__main__":
    configure_stdio()
    raise SystemExit(main())
