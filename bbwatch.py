#!/usr/bin/env python3
"""Backwards-compatible entry point delegating to the bbwatch package."""

import sys

from bbwatch.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
