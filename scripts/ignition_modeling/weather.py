"""Compatibility entry point for preprocessing.ignition.weather."""

import sys

from preprocessing.ignition import weather as implementation


sys.modules[__name__] = implementation
