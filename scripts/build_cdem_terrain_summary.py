#!/usr/bin/env python3
"""Compatibility entry point for preprocessing.ignition.build_cdem_terrain_summary."""

import sys
from pathlib import Path


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from preprocessing.ignition import build_cdem_terrain_summary as implementation


if __name__ == "__main__":
    implementation.main()
else:
    sys.modules[__name__] = implementation
