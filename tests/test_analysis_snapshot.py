from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from analysis_snapshot import analysis_snapshot


class _Engine:
    def __init__(self, data_dir, price=100, bootstrap=None):
        self.data_dir = data_dir
        self._bootstrap = bootstrap or {"layers": {}, "sources": [{"name": "GIS 자료"}]}
        self._context = {
            "candidates": [{"id": "hub_01", "metrics": {"price_per_m2_manwon": price}}],
            "demand_points": [{"id": "demand_01"}],
            "distance_matrix_m": [[110]],
        }

    def bootstrap(self):
        return self._bootstrap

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

    @staticmethod
    def _polygon(x, **properties):
        return {"type": "FeatureCollection", "features": [{
            "type": "Feature", "properties": properties,
            "geometry": {"type": "Polygon", "coordinates": [[[x, 37], [127, 37], [127, 38], [x, 37]]]},
        }]}

    def test_dongjak_hash_uses_source_district_and_not_runtime_buffer_vertices(self):
        def snapshot(source_x, buffer_x, coverage_pct):
            bootstrap = {
                "layers": {"district": self._polygon(source_x), "station_buffer_coverage": self._polygon(buffer_x)},
                "station_buffer_reference": {"radius_m": 500, "distance_crs": "EPSG:5186",
                    "catalog_source": {"name": "수도권 역사마스터"}},
                "terrain_coverage": {"coverage_pct": coverage_pct},
            }
            return analysis_snapshot(_Engine(self.data_dir, bootstrap=bootstrap), self.request, self.result, "4.0.0")

        first = snapshot(126.5, 126.4, 99.999999999)
        same_inputs = snapshot(126.5, 126.40000000000002, 100)
        different_district = snapshot(126.51, 126.4, 100)
        self.assertEqual(first["schema_version"], 2)
        self.assertEqual(first["dataset_id"], same_inputs["dataset_id"])
        self.assertNotEqual(first["terrain_coverage"], same_inputs["terrain_coverage"])
        self.assertNotEqual(first["dataset_id"], different_district["dataset_id"])

    def test_projected_national_extents_hash_exact_center_and_radius(self):
        def snapshot(rendered_x, radius):
            bootstrap = {
                "area_id": "area_sample", "center": [37.5, 126.5], "radius_m": radius,
                "layers": {
                    "analysis_boundary": self._polygon(rendered_x, kind="analysis_radius_not_administrative_boundary",
                                                       distance_crs="EPSG:5179", radius_m=radius),
                    "collection_extent": self._polygon(rendered_x, kind="collection_extent_not_administrative_boundary",
                                                       distance_crs="EPSG:5179", radius_m=radius),
                    "station_buffer_coverage": self._polygon(rendered_x),
                },
                "station_buffer_reference": {"radius_m": 500, "distance_crs": "EPSG:5179"},
            }
            request = {**self.request, "area_id": "area_sample"}
            return analysis_snapshot(_Engine(self.data_dir, bootstrap=bootstrap), request, self.result, "4.0.0")

        first = snapshot(126.4, 1200)
        same_inputs = snapshot(126.40000000000002, 1200)
        wider_sample = snapshot(126.4, 1500)
        self.assertEqual(first["dataset_id"], same_inputs["dataset_id"])
        self.assertEqual(first["fingerprint_geometry_schemes"]["collection_extent"], "epsg5179_square_v1")
        self.assertNotEqual(first["dataset_id"], wider_sample["dataset_id"])

    def test_support_points_are_inputs_and_runtime_diagnostics_are_not(self):
        def snapshot(x, diagnostic_path):
            self.support.return_value = {
                "layers": {"bus_stops": {"type": "FeatureCollection", "features": [{
                    "type": "Feature", "geometry": {"type": "Point", "coordinates": [x, 37.5]},
                }]}},
                "availability": {"bus_stops": {"available": True, "count": 1}},
                "metadata": {"diagnostic_path": diagnostic_path},
            }
            return analysis_snapshot(_Engine(self.data_dir), self.request, self.result, "4.0.0")

        first = snapshot(126.5, "C:/local/support")
        equivalent = snapshot(126.5, "/app/support")
        moved_stop = snapshot(126.51, "/app/support")
        self.assertEqual(first["dataset_id"], equivalent["dataset_id"])
        self.assertNotEqual(first["fingerprint_components"]["support"],
                            moved_stop["fingerprint_components"]["support"])


if __name__ == "__main__":
    unittest.main()
