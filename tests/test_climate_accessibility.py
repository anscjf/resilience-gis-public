"""Analytical checks and a comparison on the packaged 24×28 observed network."""

import json
import math
from pathlib import Path
import pickle
import sys
import unittest

import networkx as nx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from climate_accessibility import build_time_graph, compare_scenarios, compute_time_matrix, tobler_speed_kmh


def two_nodes(dz=5.0, length=100.0, directed=False, **edge):
    graph = nx.DiGraph() if directed else nx.Graph()
    graph.add_node(1, elevation_m=0.0, lon=126.94, lat=37.50)
    graph.add_node(2, elevation_m=dz, lon=126.94, lat=37.501)
    graph.add_edge(1, 2, length_m=length, stairs=False, **edge)
    return graph


class ScenarioModelTests(unittest.TestCase):
    def test_tobler_grade_is_dimensionless_and_maximum_is_five_percent_downhill(self):
        self.assertAlmostEqual(tobler_speed_kmh(-0.05), 6.0)
        self.assertAlmostEqual(tobler_speed_kmh(0.0), 5.036742124615244)
        self.assertLess(tobler_speed_kmh(0.05), tobler_speed_kmh(-0.05))
        with self.assertRaises(ValueError):
            tobler_speed_kmh(float("nan"))

    def test_uphill_downhill_are_distinct_and_absolute_slope_field_is_not_used(self):
        source = two_nodes(slope_deg=80.0)
        graph, _ = build_time_graph(source)
        self.assertAlmostEqual(graph[1][2]["grade"], 0.05)
        self.assertAlmostEqual(graph[2][1]["grade"], -0.05)
        self.assertGreater(graph[1][2]["time_min"], graph[2][1]["time_min"])
        self.assertAlmostEqual(graph[2][1]["time_min"], 1.0)
        self.assertNotIn("time_min", source[1][2])

    def test_original_one_way_direction_is_preserved(self):
        graph, _ = build_time_graph(two_nodes(directed=True))
        self.assertTrue(graph.has_edge(1, 2))
        self.assertFalse(graph.has_edge(2, 1))

    def test_time_optimal_path_can_be_longer_than_distance_optimal_path(self):
        graph = two_nodes(dz=100.0, length=100.0)
        graph.add_node(3, elevation_m=50.0)
        graph.add_edge(1, 3, length_m=200.0)
        graph.add_edge(3, 2, length_m=200.0)
        result = compute_time_matrix(graph, [1], [2], include_routes=True, threshold_min=20)
        self.assertEqual(nx.shortest_path_length(graph, 1, 2, weight="length_m"), 100)
        self.assertEqual(result["distance_matrix_m"][0][0], 400)
        self.assertEqual(result["routes"]["candidate_01"]["demand_01"]["node_ids"], [1, 3, 2])

    def test_missing_elevation_excludes_edges_and_never_imputes_flat_slope(self):
        graph = two_nodes()
        graph.nodes[2]["elevation_m"] = None
        graph.nodes[2]["z"] = 100.0  # A missing canonical field must not change datum through fallback.
        result = compute_time_matrix(graph, [1], [2, 99])
        self.assertEqual(result["time_matrix_min"], [[None, None]])
        self.assertEqual(result["data_quality"]["excluded_arcs_by_reason"]["missing_elevation"], 2)
        self.assertEqual(result["data_quality"]["missing_candidate_node_ids"], [99])
        self.assertEqual(result["coverage"]["unreachable_sample_count"], 1)
        json.dumps(result, allow_nan=False)

    def test_zero_elevation_is_valid_but_invalid_edge_length_is_not(self):
        graph, _ = build_time_graph(two_nodes(dz=0.0))
        self.assertAlmostEqual(graph[1][2]["grade"], 0.0)
        broken, metadata = build_time_graph(two_nodes(length=0))
        self.assertEqual(broken.number_of_edges(), 0)
        self.assertEqual(metadata["data_quality"]["excluded_arcs_by_reason"]["invalid_length"], 2)

    def test_heat_is_the_explicit_speed_factor_and_ice_default_has_no_invented_restriction(self):
        graph = two_nodes()
        normal, _ = build_time_graph(graph)
        heat, metadata = build_time_graph(graph, condition="heat", settings={"heat_speed_factor": 0.8})
        ice, _ = build_time_graph(graph, condition="ice")
        self.assertAlmostEqual(heat[1][2]["time_min"], normal[1][2]["time_min"] / 0.8)
        self.assertAlmostEqual(ice[1][2]["time_min"], normal[1][2]["time_min"])
        self.assertEqual(metadata["settings"]["heat_speed_factor"], 0.8)

    def test_wheelchair_uses_separate_speed_scenario_and_no_universal_ramp_cutoff(self):
        source = two_nodes(dz=10.0, length=100.0)
        graph, metadata = build_time_graph(source, mobility="wheelchair")
        self.assertEqual(graph.number_of_edges(), 2)  # Grade 10% exceeds 1:12; no legal-road claim is made.
        self.assertAlmostEqual(graph[1][2]["time_min"], 100 / 0.85 / 60)
        self.assertAlmostEqual(graph[1][2]["time_min"], graph[2][1]["time_min"])
        restricted, _ = build_time_graph(source, mobility="wheelchair", settings={"wheelchair_max_slope_deg": 4.76})
        self.assertEqual(restricted.number_of_edges(), 0)
        self.assertIn("walking only", metadata["method"]["applies_to"])
        source[1][2]["stairs"] = True
        stairs, _ = build_time_graph(source, mobility="wheelchair")
        self.assertEqual(stairs.number_of_edges(), 0)

    def test_slow_walking_multiplier_is_an_explicit_scenario(self):
        source = two_nodes()
        standard, _ = build_time_graph(source)
        slow, metadata = build_time_graph(source, mobility="slow", settings={"slow_speed_factor": 0.6})
        self.assertAlmostEqual(slow[1][2]["time_min"], standard[1][2]["time_min"] / 0.6)
        self.assertEqual(metadata["settings"]["slow_speed_factor"], 0.6)

    def test_north_proxy_uses_supplied_terrain_aspect_not_north_south_road_bearing(self):
        source = two_nodes(dz=20.0)
        settings = {"ice_restriction": "north_facing_steep", "ice_slope_threshold_deg": 10.0}
        missing, metadata = build_time_graph(source, condition="ice", settings=settings)
        self.assertEqual(missing.number_of_edges(), 2)
        self.assertEqual(metadata["data_quality"]["ice_steep_arcs_missing_aspect"], 2)
        excluded, _ = build_time_graph(source, condition="ice", settings={**settings, "ice_missing_aspect_policy": "exclude"})
        self.assertEqual(excluded.number_of_edges(), 0)
        source[1][2]["terrain_aspect_deg"] = 0.0
        north, _ = build_time_graph(source, condition="ice", settings=settings)
        self.assertEqual(north.number_of_edges(), 0)
        source[1][2]["terrain_aspect_deg"] = 180.0
        south, _ = build_time_graph(source, condition="ice", settings=settings)
        self.assertEqual(south.number_of_edges(), 2)

    def test_node_terrain_aspect_wraps_at_north_and_not_around_south(self):
        source = two_nodes(dz=20.0)
        source.nodes[1]["terrain_aspect_deg"] = 350.0
        source.nodes[2]["terrain_aspect_deg"] = 10.0
        graph, _ = build_time_graph(source, condition="ice", settings={"ice_restriction": "north_facing_steep"})
        self.assertEqual(graph.number_of_edges(), 0)

    def test_parallel_edges_keep_distance_of_fastest_eligible_edge(self):
        source = nx.MultiGraph(two_nodes(dz=100.0))
        source.add_edge(1, 2, length_m=400.0, stairs=False)
        result = compute_time_matrix(source, [1], [2])
        self.assertEqual(result["distance_matrix_m"], [[400.0]])

    def test_inputs_are_validated_and_empty_coverage_is_not_fabricated(self):
        with self.assertRaises(ValueError):
            build_time_graph(two_nodes(), settings={"heat_speed_factor": 0})
        with self.assertRaises(ValueError):
            build_time_graph(two_nodes(), settings={"typo_factor": 0.5})
        with self.assertRaises(ValueError):
            compute_time_matrix(two_nodes(), [{"id": "x", "node_id": 1}, {"id": "x", "node_id": 2}], [2])
        result = compute_time_matrix(two_nodes(), [], [2])
        self.assertIsNone(result["coverage"]["covered_sample_pct"])


class PackagedObservedNetworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        graph_path = ROOT / "data" / "graphs.pkl"
        context_path = ROOT / "data" / "candidate_context.json"
        if not graph_path.exists() or not context_path.exists():
            raise unittest.SkipTest("Packaged observed network is unavailable.")
        cls.graph = pickle.loads(graph_path.read_bytes())["walk"]
        cls.context = json.loads(context_path.read_text(encoding="utf-8"))
        cls.demands, cls.candidates = cls.context["demand_points"], cls.context["candidates"]
        cls.result = compare_scenarios(cls.graph, cls.demands, cls.candidates,
                        settings={"ice_restriction": "steep", "ice_slope_threshold_deg": 10})

    def test_actual_24_by_28_nodes_exist_and_baseline_matches_saved_distance_matrix(self):
        self.assertEqual((len(self.demands), len(self.candidates)), (24, 28))
        result = self.result["scenarios"]["normal"]
        self.assertEqual(result["data_quality"]["missing_demand_node_ids"], [])
        self.assertEqual(result["data_quality"]["missing_candidate_node_ids"], [])
        for actual_row, saved_row in zip(self.result["distance_benchmark"]["distance_matrix_m"], self.context["distance_matrix_m"]):
            for actual, saved in zip(actual_row, saved_row):
                if saved is None:
                    self.assertIsNone(actual)
                else:
                    # The packaged context records metres rounded to 0.1 m.
                    self.assertAlmostEqual(actual, saved, delta=0.051)

    def test_distance_and_time_rules_select_different_pairs_and_heat_never_speeds_up_a_pair(self):
        comparison = {row["condition"]: row for row in self.result["comparison"]}
        self.assertGreater(comparison["normal"]["distance_only_pair_count"], 0)
        self.assertGreater(comparison["normal"]["time_only_pair_count"], 0)
        self.assertLess(comparison["heat"]["covered_sample_count"], comparison["normal"]["covered_sample_count"])
        self.assertLessEqual(comparison["ice"]["covered_pair_count"], comparison["normal"]["covered_pair_count"])
        for normal_row, heat_row in zip(self.result["scenarios"]["normal"]["time_matrix_min"], self.result["scenarios"]["heat"]["time_matrix_min"]):
            for normal, heat in zip(normal_row, heat_row):
                if normal is None:
                    self.assertIsNone(heat)
                else:
                    self.assertAlmostEqual(heat, normal / 0.8, places=7)
        json.dumps(self.result, allow_nan=False)

    def test_returned_route_geometry_follows_real_graph_nodes_and_preserves_distance_units(self):
        result = compute_time_matrix(self.graph, self.demands[:2], self.candidates[:2], include_routes=True)
        seen = 0
        for origin_routes in result["routes"].values():
            for route in origin_routes.values():
                seen += 1
                path = route["node_ids"]
                expected_length = sum(self.graph[u][v]["length_m"] for u, v in zip(path, path[1:]))
                self.assertAlmostEqual(route["distance_m"], expected_length)
                geometry = route["geometry"]["geometry"]
                first_coordinate = geometry["coordinates"] if geometry["type"] == "Point" else geometry["coordinates"][0]
                self.assertEqual(first_coordinate, [self.graph.nodes[path[0]]["lon"], self.graph.nodes[path[0]]["lat"]])
        self.assertGreater(seen, 0)
        json.dumps(result, allow_nan=False)

    def test_actual_wheelchair_matrix_uses_access_filtered_graph_and_reports_its_scope(self):
        result = compute_time_matrix(self.graph, self.demands, self.candidates, mobility="wheelchair")
        self.assertEqual(len(result["time_matrix_min"]), 24)
        self.assertTrue(all(len(row) == 28 for row in result["time_matrix_min"]))
        self.assertGreater(result["data_quality"]["excluded_arcs_by_reason"].get("wheelchair_stairs", 0), 0)
        for time_row, distance_row in zip(result["time_matrix_min"], result["distance_matrix_m"]):
            for minutes, metres in zip(time_row, distance_row):
                if minutes is not None:
                    self.assertAlmostEqual(minutes, metres / 0.85 / 60, places=7)
        self.assertIn("wheelchair uses independent", result["method"]["applies_to"])
        json.dumps(result, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
