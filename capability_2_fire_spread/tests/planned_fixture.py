"""Offline spread fixture and audit of the original artifact-dependent tests."""
import json
import sys
import unittest
from contextlib import ExitStack
from unittest import mock

import numpy as np


def run_fixture():
    from test_ignition_bridge import BRIDGE, C2, Settings, synthetic_weather

    def fuel(window):
        return np.full((window["rows"], window["columns"]), C2, dtype=np.int32)

    def terrain(window):
        return np.zeros((window["rows"], window["columns"]), dtype=np.float32)

    settings = Settings(ros_scale=0.8, flank_scale=0.25, repair_burn_scar=False)
    with ExitStack() as stack:
        for name, replacement in [
            ("fetch_fuel", fuel), ("fetch_terrain", terrain),
            ("fetch_weather", synthetic_weather),
            ("later_perimeters", lambda day, window: ([], None)),
            ("tuned_settings", lambda: (settings, {"note": "synthetic test settings"})),
        ]:
            stack.enter_context(mock.patch.object(BRIDGE, name, replacement))
        BRIDGE.main()


def audit_artifacts():
    import test_spread_models as models
    import test_spread_end_to_end as e2e

    groups = [
        (models.RealFireTest, models.HAS_REAL_FIRE),
        (e2e.SplitIntegrityTest, e2e.HAS_TABLE),
        (e2e.FeatureRebuildTest, e2e.HAS_TABLE and e2e.HAS_WINDOWS),
        (e2e.SavedModelReproductionTest, e2e.HAS_MODELS),
        (e2e.ResultConsistencyTest, e2e.HAS_SCORES),
        (e2e.ViewerConsistencyTest, e2e.HAS_SCORES and e2e.VIEWER_DATA.exists()),
    ]
    print(json.dumps([
        {"name": cls.__name__, "count": len(unittest.defaultTestLoader.getTestCaseNames(cls)),
         "expected_skip": not available, "skipped": bool(getattr(cls, "__unittest_skip__", False)),
         "reason": getattr(cls, "__unittest_skip_why__", "")}
        for cls, available in groups
    ]))


def main():
    if sys.argv[1:] == ["--audit-artifacts"]:
        audit_artifacts()
    else:
        run_fixture()


if __name__ == "__main__":
    main()
