"""Important checks against packaged observed statistics and the real road graph."""
from pathlib import Path
import json
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ai_engine import AIEngine, FEATURE_KEYS
from gis_engine import GISEngine


class ActualAIDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gis = GISEngine(ROOT / "data")
        cls.ai = AIEngine(cls.gis)

    def test_clusters_are_reproducible_and_use_all_15_real_boundaries(self):
        first = self.ai.clusters()
        second = AIEngine(self.gis).clusters()
        self.assertEqual(first["features"], second["features"])
        self.assertEqual(first["model"]["seed"], 42)
        self.assertEqual(first["model"]["n_init"], 10)
        self.assertEqual(first["model"]["samples"], 15)
        features = first["features"]["features"]
        self.assertEqual(len(features), 15)
        self.assertEqual(len({x["properties"]["adm_cd"] for x in features}), 15)
        self.assertEqual(sum(len(x["member_names"]) for x in first["clusters"]), 15)
        self.assertTrue(all(x["geometry"]["type"] in {"Polygon", "MultiPolygon"} for x in features))
        self.assertTrue(all(-180 <= x["geometry"]["coordinates"][0][0][0] <= 180
                            if x["geometry"]["type"] == "Polygon" else True for x in features))
        json.dumps(first, allow_nan=False)

    def test_missing_values_and_duplicate_spatial_keys_are_rejected(self):
        observed = self.ai._load_regions()
        with self.assertRaisesRegex(ValueError, "필드 누락"):
            self.ai._validated_frame(observed.drop(columns=[FEATURE_KEYS[0]]))
        bad = observed.copy()
        bad.loc[0, FEATURE_KEYS[0]] = np.nan
        with self.assertRaisesRegex(ValueError, "누락 또는 범위"):
            self.ai._validated_frame(bad)
        bad = observed.copy()
        bad.loc[0, "adm_cd"] = bad.loc[1, "adm_cd"]
        with self.assertRaisesRegex(ValueError, "중복"):
            self.ai._validated_frame(bad)

    def test_ga_is_deterministic_and_audited_against_exact_search(self):
        payload = {"hub_count": 3, "radius_m": 800, "population": 24,
                   "generations": 15, "seed": 42}
        first = self.ai.optimize(payload)
        repeated = self.ai.optimize(payload)
        exact = self.ai.optimize({**payload, "algorithm": "exact"})
        self.assertEqual(first["selected_ids"], repeated["selected_ids"])
        self.assertEqual(first["history"], repeated["history"])
        self.assertEqual(first["selected_ids"], exact["selected_ids"])
        self.assertEqual(len(first["selected_ids"]), 3)
        self.assertEqual(len(set(first["selected_ids"])), 3)
        self.assertTrue(first["validation"]["verified"])
        best_history = [x["best"] for x in first["history"]]
        self.assertTrue(all(a <= b + 1e-10 for a, b in zip(best_history, best_history[1:])))
        json.dumps(first, allow_nan=False)

    def test_coverage_counts_each_real_sample_at_most_once(self):
        payload = {"hub_count": 3, "radius_m": 800, "algorithm": "exact"}
        result = self.ai.optimize(payload)
        context = self.gis.get_candidate_context(payload)
        selected = [i for i, c in enumerate(context["candidates"])
                    if c["id"] in result["selected_ids"]]
        matrix = np.array([[np.inf if v is None else v for v in row]
                           for row in context["distance_matrix_m"]])
        union = (matrix[:, selected].min(axis=1) <= 800)
        self.assertEqual(result["coverage_metrics"]["covered_sample_points"], int(union.sum()))
        self.assertEqual(len(result["coverage"]["features"]), len(context["demand_points"]))
        covered_ids = [f["properties"]["id"] for f in result["coverage"]["features"]
                       if f["properties"]["covered"]]
        self.assertEqual(len(covered_ids), len(set(covered_ids)))
        self.assertLessEqual(len(covered_ids), len(context["demand_points"]))

    def test_ice_wheelchair_uses_the_active_restricted_distance_matrix(self):
        payload = {"hub_count": 2, "radius_m": 800, "algorithm": "exact",
                   "mobility": "wheelchair", "condition": "ice", "settings": {"ice_slope_deg": 8}}
        result = self.ai.optimize(payload)
        context = self.gis.get_candidate_context(payload)
        matrix = np.array([[np.inf if v is None else v for v in row]
                           for row in context["distance_matrix_m"]])
        indexes = [i for i, c in enumerate(context["candidates"])
                   if c["id"] in result["selected_ids"]]
        self.assertEqual(result["coverage_metrics"]["covered_sample_points"],
                         int((matrix[:, indexes].min(axis=1) <= 800).sum()))
        json.dumps(result, allow_nan=False)

    def test_invalid_weights_are_not_silently_replaced(self):
        with self.assertRaisesRegex(ValueError, "가중치"):
            self.ai.optimize({"weights": {"demand": -1}})
        with self.assertRaisesRegex(ValueError, "가중치"):
            self.ai.optimize({"weights": {k: 0 for k in
                             ["demand", "access_gap", "slope", "price", "vehicle"]}})

    def test_price_reliability_guard_uses_actual_candidate_sample_sizes(self):
        prepared = self.ai._prepare_context({})
        unreliable = ~prepared["price_reliable"]
        self.assertTrue(np.all(prepared["price_quality"][unreliable] == 0.5))
        self.assertTrue(np.all(prepared["price_n"][prepared["price_reliable"]] >= 30))

    def test_rank_evidence_and_weighted_contributions_match_actual_distances(self):
        payload = {"hub_count": 2, "radius_m": 800, "algorithm": "exact"}
        result = self.ai.optimize(payload)
        context = self.gis.get_candidate_context(payload)
        index = {x["id"]: i for i, x in enumerate(context["candidates"])}
        self.assertEqual([x["rank"] for x in result["candidates"]], list(range(1, len(index) + 1)))
        for row in result["candidates"]:
            column = np.array([np.inf if r[index[row["id"]]] is None else r[index[row["id"]]]
                               for r in context["distance_matrix_m"]], dtype=float)
            covered = int((column <= 800).sum())
            self.assertEqual(row["covered_sample_count"], covered)
            self.assertAlmostEqual(row["coverage_pct"], 100 * covered / len(column))
            self.assertAlmostEqual(row["mean_network_distance_m"], float(column[np.isfinite(column)].mean()))
            self.assertAlmostEqual(row["score"], row["single_score"])
            self.assertAlmostEqual(sum(row["weighted_contributions"].values()), row["single_score"])
            self.assertEqual(len(row["tradeoffs"]), 3)
            self.assertIn("registered_korean_population", row["metrics"])
            self.assertTrue(row["pass_conditions"]["vehicle_access"]["passed"])
            self.assertFalse(row["pass_conditions"]["vehicle_access"]["discriminative"])
            self.assertEqual(row["weighted_contributions"]["vehicle"], 0)
        self.assertIn("vehicle", result["method"]["non_discriminating_criteria"])
        self.assertAlmostEqual(sum(result["weighted_contributions"].values()), result["objective_score"], places=5)

    def test_counterfactual_deltas_balance_and_keep_site_count_fixed(self):
        result = self.ai.optimize({"hub_count": 2, "radius_m": 800, "algorithm": "exact"})
        comparisons = [result["top_single_comparison"], result["combination_comparison"]]
        comparisons += [x["replacement_comparison"] for x in result["selected"]]
        comparisons += [x["inclusion_comparison"] for x in result["candidates"] if not x["selected"]]
        for comparison in comparisons:
            self.assertEqual(len(comparison["current_ids"]), len(comparison["alternative_ids"]))
            self.assertAlmostEqual(sum(x["delta_points"] for x in comparison["criterion_deltas"]),
                                   comparison["objective_delta"])
            self.assertAlmostEqual(comparison["current_objective_score"] - comparison["alternative_objective_score"],
                                   comparison["objective_delta"])
            self.assertEqual(comparison["criterion_contribution_deltas"]["vehicle"], 0)
            self.assertGreaterEqual(comparison["objective_delta"], -1e-8)
        chosen = set(result["selected_ids"])
        for candidate in result["candidates"]:
            if not candidate["selected"]:
                self.assertIn(candidate["id"], candidate["inclusion_comparison"]["alternative_ids"])
            else:
                self.assertIn(candidate["id"], chosen)

    def test_zero_weight_covered_observations_do_not_create_invalid_average(self):
        # Only weights are changed to exercise an accepted zero-weight exclusion.
        # Geometry, observations and distances remain the actual packaged data.
        c = self.ai._prepare_context({"radius_m": 800})
        for j in range(len(c["candidates"])):
            covered = c["distances"][:, j] <= 800
            if covered.any() and (~covered).any():
                c["demand_weights"] = np.where(covered, 0.0, 1.0)
                result = self.ai._evaluate((j,), c)
                self.assertEqual(result["components"]["demand"], 0)
                self.assertTrue(np.isinf(result["mean_distance_m"]))
                break
        else:
            self.fail("실제 데이터에서 부분 도달 후보를 찾지 못했습니다.")


if __name__ == "__main__":
    unittest.main()
