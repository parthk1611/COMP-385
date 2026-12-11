#!/usr/bin/env python3
"""Compatibility entry point for eda.spread.eda_fire_spread."""

import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from eda.spread import eda_fire_spread as implementation


if __name__ == "__main__":
    implementation.main()
else:
    sys.modules[__name__] = implementation
