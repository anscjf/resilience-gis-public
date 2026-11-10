from pathlib import Path
import unittest
from unittest.mock import patch

from pandas import DataFrame
from shapely.geometry import box, mapping

from neighborhood_layers import AGE_FILE, PRICE_FILE, SOCIAL_FILE, enrich_neighborhood_map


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
