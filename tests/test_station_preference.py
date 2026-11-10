import unittest
from unittest.mock import patch

import numpy as np

from ai_engine import AIEngine
from planning_service import PlanningService


class StationPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.context = {
            "area_id": "area_fixture",
            "candidates": [{"id": key, "name": key} for key in "abcd"],
            "demand_points": [{"id": str(i), "lon": 127, "lat": 37} for i in range(3)],
            "distance_matrix_m": [[100, 100, None, 100], [100, None, None, 100], [100, None, None, 100]],
        }
        self.weights = dict(demand=1, access_gap=0, slope=0, price=0, vehicle=0)
        self.observations = [
            {"station_buffer_status": status, "station_buffer_distance_m": distance,
             "station_buffer_nearest_name": None}
            for status, distance in [("inside", 300), ("outside", 800), ("outside", 900), ("unknown", 700)]
        ]
        context = self.context

        class GIS:
            def get_candidate_context(self, payload):
                return context

            def bootstrap(self):
                return {}

        self.ai = AIEngine(GIS())
        self.enterContext(patch("ai_engine.candidate_station_buffer", return_value=self.observations))

    def test_distance_exact_and_genetic_prefer_reachable_outside_without_inflating_score(self):
        options = dict(hub_count=1, radius_m=500, weights=self.weights, population=4)
        ordinary = self.ai.optimize({**options, "algorithm": "exact"})
        self.assertEqual(ordinary["selected_ids"], ["a"])
        self.assertNotIn("station_buffer_preference", ordinary)
        for algo in ("exact", "genetic"):
            with self.subTest(algorithm=algo):
                preferred = self.ai.optimize({**options, "algorithm": algo, "prefer_outside_station_500m": True})
                self.assertEqual(preferred["selected_ids"], ["b"])
                self.assertAlmostEqual(preferred["objective_score"], 100 / 3, places=5)
                self.assertAlmostEqual(preferred["history"][0]["best"], 100 / 3)
                self.assertEqual(preferred["station_buffer_preference"]["candidate_counts"],
                                 {"inside": 1, "outside": 2, "unknown": 1})
                self.assertEqual(preferred["station_buffer_preference"]["eligible_candidate_count"], 1)
                self.assertEqual(preferred["selected"][0]["station_buffer_500m"]["status"], "outside")
                by_id = {c["id"]: c for c in preferred["candidates"]}
                self.assertFalse(by_id["c"]["station_buffer_preference_eligible"])
                self.assertFalse(by_id["d"]["station_buffer_preference_eligible"])
        with patch("ai_engine.EXACT_COMBINATION_LIMIT", 1):
            greedy = self.ai.optimize({**options, "prefer_outside_station_500m": True})
            self.assertEqual(greedy["selected_ids"], ["b"])
            self.assertAlmostEqual(greedy["history"][0]["best"], 100 / 3)
            self.assertFalse(greedy["validation"]["verified"])

    def test_time_preference_uses_current_reach_and_robust_uses_all_three(self):
        prepared = self.ai._prepare_context({"weights": self.weights, "prefer_outside_station_500m": True})
        normal = np.array([[4, 4, 4, 4], [4, np.inf, 4, 4], [4, np.inf, np.inf, 4]])
        ice = normal.copy()
        ice[:, 2] = np.inf
        planner = PlanningService()
        columns, _, mean = planner._scenario_selection(prepared, normal, 10, 1)
        self.assertEqual(columns, (2,))
        self.assertAlmostEqual(mean, .75)
        result, _, _ = planner._fixed_site_comparison(prepared, {"normal": normal, "heat": normal, "ice": ice},
                                                     10, 1, [("normal_fixed", "비교", ["a"])])
        chosen = result["rows"][-1]
        self.assertEqual(chosen["selected_ids"], ["b"])
        self.assertAlmostEqual(chosen["worst_weighted_coverage_pct"], 100 / 3)
        self.assertEqual(chosen["station_buffer_preference"]["reach_scope"], "all_scenarios")
        self.assertEqual(chosen["station_buffer_preference"]["eligible_candidate_count"], 1)
        self.assertFalse(prepared["candidates"][2]["station_buffer_preference_eligible"])
        self.assertLess(result["gain_vs_normal_pp"], 0)
        evidence = result["selection_evidence"]
        self.assertEqual(evidence["decision"], "eligible_outside_count")
        self.assertEqual(evidence["rival"]["selected_ids"], ["a"])
        self.assertEqual(evidence["delta"]["eligible_outside_count"], 1)
        self.assertLess(evidence["delta"]["worst_weighted_coverage_pct"], 0)
        self.assertTrue(evidence["selected_preferred"])

    def test_swap_evidence_does_not_claim_heuristic_selection_beats_a_better_rival(self):
        def score_batch(batch):
            return ((float(columns[0]),) for columns in batch)

        def describe(columns):
            return {"selected_ids": [str(columns[0])], "objective_score": float(columns[0])}

        evidence = PlanningService._site_swap_evidence(
            (0,), (0, 1, 2), score_batch, 1, ("objective_score", "candidate_order_tie_break"), describe, False)
        self.assertEqual(evidence["swaps_checked"], 2)
        self.assertEqual(evidence["rival"]["selected_ids"], ["2"])
        self.assertEqual(evidence["delta"]["objective_score"], -2)
        self.assertFalse(evidence["selection_verified"])
        self.assertFalse(evidence["selected_preferred"])
