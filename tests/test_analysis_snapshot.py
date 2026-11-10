from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from analysis_snapshot import analysis_snapshot


class _Engine:
    def __init__(self, data_dir, price=100):
        self.data_dir = data_dir
        self._context = {
            "candidates": [{"id": "hub_01", "metrics": {"price_per_m2_manwon": price}}],
            "demand_points": [{"id": "demand_01"}],
            "distance_matrix_m": [[110]],
        }

    def bootstrap(self):
        return {"layers": {}, "sources": [{"name": "GIS 자료"}]}

    def get_candidate_context(self):
        return self._context


class AnalysisSnapshotTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data_dir = Path(directory.name)
        self.graph = self.data_dir / "graphs.pkl"
        self.graph.write_bytes(b"graph-data")
        support = patch("analysis_snapshot.get_support_layers", return_value={})
        self.support = support.start()
        self.addCleanup(support.stop)
        self.result = {"effective_weights": {"demand": 0.6, "access_gap": 0.4}}
        self.request = {"area_id": "dongjak", "radius_m": 500, "weights": {"demand": 1}}

    def test_canonical_effective_settings_and_cached_data(self):
        engine = _Engine(self.data_dir)
        first = analysis_snapshot(engine, self.request, self.result, "3.10.0")
        equivalent = analysis_snapshot(engine, {
            "weights": {"access_gap": 0.4, "demand": 0.6}, "radius_m": 500.0, "area_id": "dongjak",
        }, self.result, "3.10.0")
        changed = analysis_snapshot(engine, {**self.request, "radius_m": 600}, self.result, "3.10.0")
        self.assertEqual(first["run_id"], equivalent["run_id"])
        self.assertNotEqual(first["run_id"], changed["run_id"])
        self.assertEqual(first["dataset_id"], changed["dataset_id"])
        self.assertEqual(self.support.call_count, 1)
        self.assertEqual((first["candidate_count"], first["sample_count"]), (1, 1))

    def test_loaded_observations_and_network_change_dataset_identity(self):
        first = analysis_snapshot(_Engine(self.data_dir), self.request, self.result, "3.10.0")
        changed_price = analysis_snapshot(_Engine(self.data_dir, price=150), self.request, self.result, "3.10.0")
        self.graph.write_bytes(b"new-graph-data")
        changed_network = analysis_snapshot(_Engine(self.data_dir), self.request, self.result, "3.10.0")
        self.assertEqual(first["network_sha256"], changed_price["network_sha256"])
        self.assertNotEqual(first["dataset_id"], changed_price["dataset_id"])
        self.assertNotEqual(first["network_sha256"], changed_network["network_sha256"])
        self.assertNotEqual(first["dataset_id"], changed_network["dataset_id"])


if __name__ == "__main__":
    unittest.main()
