"""PLN-001, PLN-002 and PLN-004: offline cross-capability and demo checks."""
import csv
import io
import json
import math
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.request import urlopen

import numpy as np
from threadpoolctl import threadpool_limits

from scripts.ignition_demo import server
from scripts.ignition_demo.common import FEATURE_NAMES, OUTPUT, read_json, write_json
from scripts.ignition_modeling.run import predict_bundle
from scripts.ignition_modeling.weather import sha256

if __package__:
    from . import test_ignition_demo as demo_tests
else:
    import test_ignition_demo as demo_tests

SPREAD_ROOT = Path(__file__).resolve().parents[1] / "capability_2_fire_spread"
DAYS = ("2019-05-01", "2019-07-01", "2019-10-31")
FIXTURE_ENTRY = "import sys; sys.path.insert(0, 'tests'); from planned_fixture import main; main()"


def build_sample(root):
    """Extend the existing 300-cell synthetic export to three days."""
    output, cache, grid, X, y, bundle = demo_tests.export_fixture(root)
    X = X.copy()
    X[0, FEATURE_NAMES.index("cwfis_missing")] = 1
    samples = {day: (np.roll(X, i, axis=0), np.roll(y, i)) for i, day in enumerate(DAYS)}
    np.concatenate([a[::-1] for a, _ in samples.values()]).tofile(cache / "X.f64")
    np.concatenate([b[::-1] for _, b in samples.values()]).tofile(cache / "y.u8")
    np.tile(np.arange(len(y), dtype="uint16")[::-1], len(DAYS)).tofile(cache / "grid.u16")
    manifest = read_json(cache / "manifest.json")
    manifest.update(rows=len(y) * len(DAYS),
                    date_slices={day: [i * len(y), (i + 1) * len(y)] for i, day in enumerate(DAYS)})
    write_json(cache / "manifest.json", manifest)
    metadata = read_json(output / "model_metadata.json")
    metadata["cache_sha256"] = {name: sha256(cache / name) for name in metadata["cache_sha256"]}
    metadata["cache_manifest_sha256"] = metadata["cache_sha256"]["manifest.json"]
    write_json(output / "model_metadata.json", metadata)
    verification = read_json(output / "verification.json")
    verification.update(metadata_sha256=sha256(output / "model_metadata.json"),
                        cache_manifest_sha256=metadata["cache_manifest_sha256"])
    write_json(output / "verification.json", verification)
    return output, cache, grid, samples, bundle


class PlannedDemoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(temporary.cleanup)
        cls.fixture_root = Path(temporary.name)
        output, cache, grid, cls.samples, cls.bundle = build_sample(cls.fixture_root)
        limits = threadpool_limits(limits=2)
        cls.addClassCleanup(limits.restore_original_limits)
        cls.store = server.DemoStore(output, cache, grid)
        cls.addClassCleanup(cls.store._day.cache_clear)
        cls.addClassCleanup(cls.store.map_grid.cache_clear)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(cls.store))
        cls.addClassCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join, 10)
        cls.addClassCleanup(httpd.shutdown)
        cls.url = f"http://127.0.0.1:{httpd.server_port}"

    def get(self, path):
        with urlopen(self.url + path, timeout=620) as response:
            self.assertEqual(response.status, 200)
            return response.headers.get_content_type(), response.read()

    def get_json(self, path):
        kind, body = self.get(path)
        self.assertEqual(kind, "application/json")
        return json.loads(body)

    def test_pln001_ignition_to_fbp_375m_burn_map(self):
        day, cell, hours = DAYS[1], "cell", 6
        risk = self.get_json(f"/api/cell?date={day}&grid_id={cell}")
        self.assertEqual((risk["date"], risk["grid_id"]), (day, cell))
        self.assertTrue(math.isfinite(risk["score"]))
        self.assertGreaterEqual(risk["score"], 0)
        self.assertLessEqual(risk["score"], 1)
        row = self.store.grid.iloc[self.store.lookup[cell]]
        calls = []

        def launch_fixture(command, **kwargs):
            # Keep the production subprocess/JSON boundary, inject only offline inputs.
            self.assertEqual(command[:3], [sys.executable, "-m", "scripts.spread_modeling.ignition_bridge"])
            self.assertEqual(Path(kwargs["cwd"]).resolve(), SPREAD_ROOT)
            calls.append(command[3:])
            return subprocess.run([command[0], "-c", FIXTURE_ENTRY, *command[3:]], **kwargs)

        with mock.patch.object(server, "subprocess", SimpleNamespace(
                run=launch_fixture, TimeoutExpired=subprocess.TimeoutExpired)):
            result = self.get_json(f"/api/spread?date={day}&grid_id={cell}&start_hour=14&hours={hours}")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["ignition"], {"grid_id": cell, "date": day, "score": risk["score"], "seed": "10 km cell centre"})
        start = result["start"]
        self.assertEqual(start["local_date"], day)
        self.assertEqual(start["hours"], hours)
        self.assertAlmostEqual(start["longitude"], row.centroid_longitude)
        self.assertAlmostEqual(start["latitude"], row.centroid_latitude)
        self.assertEqual(start["seed_shift_m"], 0)
        self.assertTrue(result["spread"])
        cells = result["reached_cells"]
        self.assertGreater(len(cells), 1)
        self.assertEqual(result["summary"]["cells_reached"], len(cells))
        self.assertGreater(result["summary"]["area_ha"], 0)
        self.assertEqual(len({(c["x"], c["y"]) for c in cells}), len(cells))
        self.assertTrue(all(c["x"] % 375 == 0 and c["y"] % 375 == 0 and
                            math.isfinite(c["minutes"]) and 0 <= c["minutes"] <= hours * 60 for c in cells))
        self.assertTrue(any(c["minutes"] == 0 and c["x"] - 90 <= start["x_3978"] <= c["x"] + 465 and
                            c["y"] - 90 <= start["y_3978"] <= c["y"] + 465 for c in cells))
        areas = result["area_by_hour_ha"]
        self.assertEqual(len(areas), hours)
        self.assertEqual(areas, sorted(areas))
        self.assertAlmostEqual(areas[-1], result["summary"]["area_ha"], places=1)

    def test_pln002_small_artifacts_and_explicit_real_artifact_skips(self):
        self.assertLess(sum(p.stat().st_size for p in self.fixture_root.rglob("*") if p.is_file()), 2 * 1024**2)
        for day, (X, y) in self.samples.items():
            with self.subTest(day=day):
                result = self.store.predictions(day)
                np.testing.assert_array_equal(result["scores"], predict_bundle(self.bundle, X))
                np.testing.assert_array_equal(result["observed"], y)
                rows = list(csv.DictReader(io.StringIO(self.store.download(day).decode())))
                self.assertEqual([r["grid_id"] for r in rows], self.store.grid.grid_id.tolist())
                np.testing.assert_array_equal([float(r["score"]) for r in rows], result["scores"])
        cell = self.store.cell(DAYS[0], "cell")
        self.assertEqual(tuple(cell["features"]), FEATURE_NAMES)
        self.assertEqual(cell["features"]["cwfis_missing"], 1)
        self.assertIsNone(cell["features"]["cwfis_fwi"])
        self.assertEqual(self.store.verification["status"], "PASS")
        self.assertEqual(self.store.model_metadata["params"]["max_iter"], 80)
        self.assertEqual(self.store.model_metadata["features"], list(FEATURE_NAMES))
        cls = demo_tests.RealArtifactTests
        ignition = {"name": cls.__name__,
                    "count": len(unittest.defaultTestLoader.getTestCaseNames(cls)),
                    "expected_skip": not (OUTPUT / "verification.json").exists(),
                    "skipped": bool(getattr(cls, "__unittest_skip__", False)),
                    "reason": getattr(cls, "__unittest_skip_why__", "")}
        child = subprocess.run([sys.executable, "-c", FIXTURE_ENTRY, "--audit-artifacts"],
                               cwd=SPREAD_ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stderr)
        spread = json.loads(child.stdout)
        self.assertEqual(ignition["count"], 4)
        self.assertEqual(sum(r["count"] for r in spread if r["name"] == "RealFireTest"), 3)
        self.assertEqual(sum(r["count"] for r in spread if r["name"] != "RealFireTest"), 10)
        for record in [ignition, *spread]:
            with self.subTest(artifact_test=record["name"]):
                self.assertEqual(record["skipped"], record["expected_skip"])
                if record["skipped"]:
                    self.assertRegex(record["reason"], r"(?i)needs|reconstruct")
                    self.assertGreater(len(record["reason"].strip()), 15)

    def test_pln004_frontend_http_smoke(self):
        kind, page = self.get("/")
        self.assertEqual(kind, "text/html")
        self.assertIn(b"Ontario Ignition Atlas", page)
        self.assertIn(b'<canvas id="map"', page)
        self.assertIn(b'src="/app.js"', page)
        kind, js = self.get("/app.js")
        self.assertEqual(kind, "text/javascript")
        self.assertIn(b"canvas.getContext('2d')", js)
        for endpoint in (b"/api/grid", b"/api/predictions", b"/api/spread"):
            self.assertIn(endpoint, js)
        kind, css = self.get("/style.css")
        self.assertEqual(kind, "text/css")
        self.assertTrue(css.strip())


if __name__ == "__main__":
    unittest.main()
