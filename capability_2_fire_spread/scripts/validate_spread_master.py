#!/usr/bin/env python3
"""Compatibility entry point for preprocessing.spread.validate_spread_master."""

import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from preprocessing.spread import validate_spread_master as implementation


if __name__ == "__main__":
    implementation.main()
else:
    sys.modules[__name__] = implementation
