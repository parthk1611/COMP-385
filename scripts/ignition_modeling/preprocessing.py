"""Compatibility entry point for preprocessing.ignition.preprocessing."""

import sys

from preprocessing.ignition import preprocessing as implementation


sys.modules[__name__] = implementation
