"""Compatibility entry point for preprocessing.ignition.data."""

import sys

from preprocessing.ignition import data as implementation


if __name__ == "__main__":
    implementation.main()
else:
    sys.modules[__name__] = implementation
