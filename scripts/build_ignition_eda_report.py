"""Compatibility entry point for eda.ignition.build_ignition_eda_report."""

import runpy
import sys
from pathlib import Path


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    runpy.run_module("eda.ignition.build_ignition_eda_report", run_name="__main__")
