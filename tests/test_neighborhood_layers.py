from pathlib import Path
from copy import deepcopy
import unittest
from unittest.mock import patch

import numpy as np
from pandas import DataFrame
from shapely.geometry import box, mapping

from ai_engine import AIEngine
from neighborhood_layers import AGE_FILE, PRICE_FILE, SOCIAL_FILE, enrich_neighborhood_map, link_neighborhood_points
from planning_service import PlanningService


def _feature(geometry, **properties):
    return {"type": "Feature", "geometry": mapping(geometry), "properties": properties}


class NeighborhoodMapTests(unittest.TestCase):
    def setUp(self):
        self.codes = ["1165051000", "1165052000", "1165053000"]
        self.admin = DataFrame({"sgg": ["11650"] * 3, "adm_cd2": self.codes})
        self.layers = {
            "district": {"features": [
                _feature(box(0, 0, 3, 1), county_code="11650", regional_context={
                    "map_social_class": 0, "year": 2025, "metrics": {"registered_disability_rate_pct": 3}
                })
            ]},
            "dongs": {"features": [
                _feature(box(i, 0, i + 1, 1), county_code="11650", adm_cd2=code)
                for i, code in enumerate(self.codes)
            ]},
            "prices": {"features": []},
        }
        self.assets = {}
        self.data = Path("fixture")
        self.enterContext(patch("neighborhood_layers._read", side_effect=lambda path: self.assets.get(path.name, {})))
        self.enterContext(patch("neighborhood_layers._read_prices", side_effect=self.read_prices))

    def read_prices(self, path, county_codes):
        payload = self.assets.get(path.name, {})
        return payload.get("metadata", {}), {
            code: [f for f in payload.get("features", []) if f["properties"]["county_code"] == code]
            for code in county_codes
        }

    def write(self, name, **payload):
        self.assets[name] = {"metadata": {"reference_year": 2025}, **payload}

    def test_bivariate_intersects_different_boundary_units_and_keeps_classes_in_focus(self):
        self.write(SOCIAL_FILE, records=[
            {"adm_code": code, "elderly_pct": 12 + i, "disability_pct": 2 + i}
            for i, code in enumerate(self.codes)
        ])
        self.write(PRICE_FILE, features=[
            _feature(box(start, 0, end, 1), county_code="11650", legal_dong_code=f"1165010{i}00",
                     price_n_transactions=n, price_per_m2_manwon=value)
            for i, (start, end, value, n) in enumerate([
                (0, .5, 2000, 45), (.5, 1.5, 3000, 45), (1.5, 2.5, 4000, 45), (2.5, 3, 300, 12)
            ])
        ])
        full = enrich_neighborhood_map(self.layers, box(0, 0, 3, 1), self.admin, self.data)
        self.assertEqual(full["social_units"], ["administrative_dong"])
        self.assertEqual(full["price_units"], ["legal_dong"])
        self.assertEqual(full["price_scope"], "within_county")
        self.assertEqual(full["legal_dong_count"], 3)
        intersections = [f["properties"] for f in self.layers["map_bivariate"]["features"]]
        self.assertEqual(len(intersections), 6)
        self.assertEqual({p["social_class"] for p in intersections}, {0, 1, 2})
        self.assertEqual({p["price_class"] for p in intersections}, {0, 1, 2, None})
        self.assertEqual(len({p["adm_code"] for p in intersections if p["price_class"] == 1}), 2)
        self.assertEqual(self.layers["prices"]["features"], [])
        points = [{"lon": .25, "lat": .5, "adm_cd2": self.codes[0]},
                  {"lon": 1.5, "lat": .5, "adm_cd2": self.codes[1]},
                  {"lon": .25, "lat": .5, "adm_cd2": self.codes[1]}]
        link_neighborhood_points(self.layers, points)
        self.assertEqual(points[0]["neighborhood_context"]["price"]["price_per_m2_manwon"], 2000)
        self.assertIn("social", points[0]["neighborhood_context"])
        self.assertNotIn("price", points[1]["neighborhood_context"])
        self.assertNotIn("social", points[2]["neighborhood_context"])
        focus = enrich_neighborhood_map(self.layers, box(1, 0, 2, 1), self.admin, self.data)
        self.assertEqual(focus["price_breaks_by_county"], full["price_breaks_by_county"])
        self.assertEqual({f["properties"]["social_class"] for f in self.layers["map_social"]["features"]}, {1})

    def test_age_only_never_presents_county_disability_as_dong_value(self):
        self.write(AGE_FILE, records=[
            {"adm_code": code, "elderly_pct": 12 + i} for i, code in enumerate(self.codes)
        ])
        metadata = enrich_neighborhood_map(self.layers, box(0, 0, 3, 1), self.admin, self.data)
        self.assertEqual(metadata["social_units"], ["administrative_dong_age"])
        self.assertEqual(metadata["price_units"], [])
        for feature in self.layers["map_social"]["features"]:
            self.assertEqual(feature["properties"]["county_disability_pct"], 3)
            self.assertNotIn("disability_pct", feature["properties"])
        self.assertEqual(self.layers["map_bivariate"]["features"], [])


class NeighborhoodScoringTests(unittest.TestCase):
    def test_priority_changes_site_choice_and_retains_maximin(self):
        paired = {"social_unit": "administrative_dong", "social_class": 2,
                  "adm_code": "1165051000", "elderly_pct": 30, "disability_pct": 8,
                  "social_year": 2025, "social_reference_period": "2025-12"}
        age_only = {**paired, "social_unit": "administrative_dong_age"}
        age_only.pop("disability_pct")
        price = {"price_unit": "legal_dong", "price_class": 0, "legal_dong_code": "1165010100",
                 "price_source_id": "fixture", "price_year": 2025,
                 "price_per_m2_manwon": 1000, "price_n_transactions": 30}
        context = {
            "area_id": "area_fixture",
            "candidates": [{"id": "a", "slope_deg": 1}, {"id": "b", "slope_deg": 2}],
            "demand_points": [
                {"id": str(i), "neighborhood_context": {
                    "assignment": "unique_polygon_covers", "social": social, "price": cost}}
                for i, (social, cost) in enumerate([
                    (paired, price), (age_only, price), (paired, {**price, "price_n_transactions": 29}),
                    ({**paired, "social_unit": "county"}, price)
                ])
            ],
            "distance_matrix_m": [[None, 100], [None, 100], [100, None], [100, None]],
        }
        baseline = deepcopy(context)
        for row in baseline["demand_points"]:
            row.pop("neighborhood_context")
        weights = dict(demand=1, access_gap=0, slope=0, price=0, vehicle=0)

        def prepared(raw, active_weights=weights, **options):
            class GIS:
                def get_candidate_context(self, payload):
                    return raw
            return AIEngine(GIS())._prepare_context({"weights": active_weights, **options})

        regular = prepared(context)
        plain = prepared(baseline)
        np.testing.assert_array_equal(regular["demand_weights"], [2, 2, 1, 1])
        np.testing.assert_array_equal(plain["demand_weights"], [1, 1, 1, 1])
        basis = regular["demand_weight_basis"]["priority"]
        self.assertEqual(basis["eligible_origin_count"], 2)
        self.assertEqual(basis["weighted_both_origin_count"], 1)
        self.assertEqual(basis["weighted_age_only_origin_count"], 1)
        no_bonus = prepared(context, priority_demand_multiplier=1)
        np.testing.assert_array_equal(no_bonus["demand_weights"], plain["demand_weights"])
        disabled_bonus = no_bonus["demand_weight_basis"]["priority"]
        self.assertEqual(disabled_bonus["qualifying_origin_count"], 2)
        self.assertEqual(disabled_bonus["weighted_origin_count"], 0)
        self.assertFalse(disabled_bonus["used_in_objective"])
        larger_bonus = prepared(context, priority_demand_multiplier=3.5)
        np.testing.assert_array_equal(larger_bonus["demand_weights"], [3.5, 3.5, 1, 1])
        disabled = prepared(context, {**weights, "demand": 0, "slope": 1})
        self.assertFalse(disabled["demand_weight_basis"]["priority"]["used_in_objective"])
        self.assertGreater(AIEngine._evaluate((1,), regular)["score"], AIEngine._evaluate((0,), regular)["score"])
        self.assertEqual(AIEngine._evaluate((1,), plain)["score"], AIEngine._evaluate((0,), plain)["score"])
        time = np.array([[np.inf, 4], [np.inf, 4], [4, np.inf], [4, np.inf]])
        conditions = {condition: time for condition in ("normal", "heat", "ice")}
        service = PlanningService()
        robust, _, _ = service._fixed_site_comparison(regular, conditions, 10, 1)
        unweighted, _, _ = service._fixed_site_comparison(no_bonus, conditions, 10, 1)
        self.assertEqual(robust["objective"], "maximin_weighted_sample_coverage")
        self.assertEqual(robust["rows"][0]["selected_ids"], ["b"])
        self.assertEqual(unweighted["rows"][0]["selected_ids"], ["a"])
        self.assertEqual(robust["rows"][0]["scenarios"]["ice"]["covered_priority_origin_count"], 2)

    def test_social_mix_renormalizes_comparable_metrics_and_allows_zero(self):
        context = {
            "area_id": "area_fixture",
            "candidates": [{"id": "a", "slope_deg": 1}, {"id": "b", "slope_deg": 2}],
            "demand_points": [
                {"id": str(i), "older_rate_pct": older, "registered_disability_rate_pct": disability}
                for i, (older, disability) in enumerate([(10, 8), (20, 4), (30, 0)])
            ],
            "distance_matrix_m": [[100, None], [None, None], [None, 100]],
        }

        class GIS:
            def get_candidate_context(self, payload):
                return context

        engine = AIEngine(GIS())
        tuned = engine._prepare_context(dict(older_demand_weight=.75, disability_demand_weight=.25))
        np.testing.assert_array_equal(tuned["demand_weights"], [1.25, 1.5, 1.75])
        weights = tuned["demand_weight_basis"]["social_weights"]
        self.assertEqual(weights["requested"], dict(older=.75, disability=.25, welfare=1))
        self.assertEqual(weights["effective"], dict(older=.75, disability=.25, welfare=0))
        self.assertEqual(set(weights["excluded"]), {"welfare"})

        only_older = engine._prepare_context(dict(older_demand_weight=.25, disability_demand_weight=0))
        np.testing.assert_array_equal(only_older["demand_weights"], [1, 1.5, 2])
        weights = only_older["demand_weight_basis"]["social_weights"]
        self.assertEqual(weights["effective"], dict(older=1, disability=0, welfare=0))
        self.assertNotIn("disability", weights["excluded"])
        no_social = engine._prepare_context(dict(older_demand_weight=0, disability_demand_weight=0,
                                                 welfare_demand_weight=0))
        np.testing.assert_array_equal(no_social["demand_weights"], [1, 1, 1])
        self.assertEqual(no_social["demand_weight_basis"]["source_granularity"], "sample")

        for field, value in [("older_demand_weight", 1.01), ("disability_demand_weight", -1),
                             ("welfare_demand_weight", float("nan")), ("priority_demand_multiplier", 5.1)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                engine._prepare_context({field: value})
