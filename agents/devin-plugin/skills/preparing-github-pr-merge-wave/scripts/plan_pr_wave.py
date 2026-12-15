#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Analyze a merge wave and verify PR dependency claims."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "_shared"))

from pr_planner import main

if __name__ == "__main__":
    raise SystemExit(main(description=__doc__))
