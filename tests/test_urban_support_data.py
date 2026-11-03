"""Regression checks for sourced support observations, scope and missingness."""
from collections import Counter
import json
import math
from pathlib import Path
import re
import sys
import tempfile
import unittest

from pyproj import Transformer
from shapely.geometry import Point, shape
from shapely.ops import transform, unary_union

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from urban_support_data import get_support_layers, LAYER_FILES


class UrbanSupportDataTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(ROOT / "data/bootstrap.json", encoding="utf-8") as stream:
            bootstrap = json.load(stream)
        cls.district = unary_union([
            shape(feature["geometry"])
            for feature in bootstrap["layers"]["district"]["features"]
        ])
        cls.toxy = Transformer.from_crs(4326, 5186, always_xy=True)
        cls.nearby = transform(cls.toxy.transform, cls.district).buffer(500)
        cls.bundle = get_support_layers(area_id="dongjak", bootstrap={"area_id": "dongjak"})

    def test_packaged_official_snapshot_counts_do_not_claim_field_completeness(self):
        expected = {"bus_stops": 749, "heat_shelters": 177,
                    "cold_shelters": 32, "terrain_aspect": 8929}
        self.assertTrue(self.bundle["metadata"]["source_snapshot_complete"])
        for key, count in expected.items():
            with self.subTest(layer=key):
                self.assertEqual(len(self.bundle["layers"][key]["features"]), count)
                self.assertEqual(self.bundle["availability"][key]["count"], count)
                self.assertTrue(self.bundle["availability"][key]["available"])
                self.assertFalse(self.bundle["availability"][key]["complete"])

    def test_official_ground_bus_stops_keep_coordinates_and_valid_spatial_scope(self):
        bus = self.bundle["layers"]["bus_stops"]["features"]
        self.assertEqual(len({f["properties"]["node_id_official"] for f in bus}), len(bus))
        inside = 0
        for feature in bus:
            props = feature["properties"]
            point = shape(feature["geometry"])
            self.assertTrue(self.nearby.buffer(.001).covers(transform(self.toxy.transform, point)))
            self.assertEqual(list(point.coords[0]), [props["lon"], props["lat"]])
            self.assertEqual(props["source_reference_date"], "2026-09-02")
            self.assertEqual(props["source_id"], "OA-15067")
            self.assertNotEqual(props["stop_type"], "한강선착장")
            self.assertFalse(props["service_operation_verified"])
            self.assertEqual(props["inside_dongjak"], self.district.covers(point))
            inside += props["inside_dongjak"]
        self.assertEqual(inside, 452)
        self.assertEqual(self.bundle["metadata"]["bus_stops"]["river_ferry_rows_excluded"], 8)

    def test_shelters_match_both_the_dongjak_address_and_polygon(self):
        for key, source_id, season in [
            ("heat_shelters", "OA-21065", "summer_heat"),
            ("cold_shelters", "OA-21066", "winter_cold"),
        ]:
            features = self.bundle["layers"][key]["features"]
            self.assertEqual(len({f["properties"]["id"] for f in features}), len(features))
            for feature in features:
                props = feature["properties"]
                self.assertIn("동작구", props["address"])
                self.assertTrue(self.district.covers(shape(feature["geometry"])))
                self.assertTrue(props["inside_dongjak"])
                self.assertEqual(props["source_id"], source_id)
                self.assertEqual(props["season_type"], season)
                self.assertIsNone(props["operating_now"])
                self.assertFalse(props["current_vacancy_verified"])
                self.assertFalse(props["hub_use_right_verified"])

    def test_member_or_specific_user_shelters_are_not_universal_public_access(self):
        heat = [f["properties"] for f in self.bundle["layers"]["heat_shelters"]["features"]]
        cold = [f["properties"] for f in self.bundle["layers"]["cold_shelters"]["features"]]
        self.assertEqual(Counter(p["access_scope"] for p in heat),
                         {"restricted": 140, "not_specified": 37})
        self.assertEqual(Counter(p["access_scope"] for p in cold),
                         {"general_public": 16, "restricted": 16})
        for props in heat + cold:
            if props["access_scope"] == "general_public":
                self.assertEqual(props["access_scope_raw"], "누구나")
                self.assertTrue(props["public_access_confirmed"])
            elif props["access_scope"] == "restricted":
                self.assertFalse(props["public_access_confirmed"])
            else:
                self.assertIsNone(props["public_access_confirmed"])

    def test_unknown_calendar_dates_and_cold_reference_year_remain_missing(self):
        heat = [f["properties"] for f in self.bundle["layers"]["heat_shelters"]["features"]]
        cold = [f["properties"] for f in self.bundle["layers"]["cold_shelters"]["features"]]
        self.assertEqual({p["reference_year"] for p in heat}, {2026})
        self.assertEqual({p["reference_year"] for p in cold}, {None})
        self.assertTrue(any(p["hours"] and p["operation"]["basic"]["days"] for p in heat))
        for props in heat + cold:
            self.assertIsNone(props["operation_start_date"])
            self.assertIsNone(props["operation_end_date"])
            self.assertIsNone(props["capacity"])
        for props in cold:
            self.assertEqual(props["source_use_status"], "Y")
            self.assertIsNone(props["open_time"])
            self.assertIsNone(props["close_time"])

    def test_original_dem_aspect_convention_and_missingness_are_preserved(self):
        meta = self.bundle["metadata"]["terrain_aspect"]
        self.assertEqual(meta["source_crs"], "EPSG:5186")
        self.assertEqual(meta["source_resolution_m"], [30.0, 30.0])
        self.assertEqual(meta["aspect_convention"],
                         {"north": 0, "east": 90, "south": 180, "west": 270})
        nodes = self.bundle["layers"]["terrain_aspect"]["features"]
        self.assertEqual(len({f["properties"]["node_id"] for f in nodes}), len(nodes))
        valid = 0
        for feature in nodes:
            props = feature["properties"]
            slope, aspect = props["slope_deg"], props["aspect_deg"]
            self.assertEqual(aspect, props["terrain_aspect_deg"])
            if slope is not None:
                self.assertTrue(math.isfinite(slope) and 0 <= slope <= 90)
            if aspect is not None:
                self.assertTrue(math.isfinite(aspect) and 0 <= aspect < 360)
                self.assertIsNotNone(slope)
                self.assertGreaterEqual(slope, meta["flat_slope_threshold_deg"])
                valid += 1
            elif slope is not None and slope < meta["flat_slope_threshold_deg"]:
                self.assertEqual(props["aspect_status"], "masked_or_flat_or_outside_DEM")
        self.assertEqual(valid, 7289)
        self.assertEqual(len(nodes) - valid, 1640)
        self.assertEqual(valid, meta["valid_aspect_nodes"])
        self.assertIn("actual icing", meta["not_measured"])

    def test_candidate_and_departure_samples_use_the_exact_same_osm_nodes(self):
        aspects = {f["properties"]["node_id"]: f
                   for f in self.bundle["layers"]["terrain_aspect"]["features"]}
        with open(ROOT / "data/candidate_context.json", encoding="utf-8") as stream:
            context = json.load(stream)
        self.assertEqual(len(context["candidates"]), 28)
        self.assertEqual(len(context["demand_points"]), 24)
        for record in context["candidates"] + context["demand_points"]:
            feature = aspects[record["node_id"]]
            self.assertEqual(feature["geometry"]["coordinates"], [record["lon"], record["lat"]])
        self.assertTrue(all(p.get("population") is None for p in context["demand_points"]))

    def test_other_regions_and_mismatched_bootstrap_cannot_receive_dongjak_observations(self):
        for area_id, bootstrap in [
            ("busan", {}), ("area_4c43b50925db", {}),
            ("dongjak", {"area_id": "area_4c43b50925db"}),
        ]:
            with self.subTest(area_id=area_id, bootstrap=bootstrap):
                result = get_support_layers(area_id=area_id, bootstrap=bootstrap)
                self.assertEqual(set(result["layers"]), set(LAYER_FILES))
                self.assertTrue(result["metadata"]["missing_is_not_zero"])
                self.assertEqual(result["sources"], [])
                for key in LAYER_FILES:
                    self.assertEqual(result["layers"][key]["features"], [])
                    self.assertFalse(result["availability"][key]["available"])
                    self.assertFalse(result["availability"][key]["complete"])

    def test_absent_cache_is_unavailable_without_default_data_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            result = get_support_layers(data_dir=folder)
            self.assertEqual(result["sources"], [])
            for key in LAYER_FILES:
                self.assertEqual(result["layers"][key]["features"], [])
                self.assertFalse(result["availability"][key]["available"])
                self.assertEqual(result["availability"][key]["count"], 0)

    def test_partial_cache_does_not_fill_other_layers_from_the_default_area(self):
        feature = self.bundle["layers"]["bus_stops"]["features"][0]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / LAYER_FILES["bus_stops"]
            path.write_text(json.dumps({"type": "FeatureCollection", "features": [feature]}), encoding="utf-8")
            result = get_support_layers(data_dir=folder)
            self.assertEqual(result["availability"]["bus_stops"]["count"], 1)
            for key in ["heat_shelters", "cold_shelters", "terrain_aspect"]:
                self.assertFalse(result["availability"][key]["available"])
                self.assertEqual(result["layers"][key]["features"], [])

    def test_caller_mutation_cannot_change_the_shared_source_cache(self):
        original = self.bundle["layers"]["bus_stops"]["features"][0]["properties"]["name"]
        returned = get_support_layers()
        returned["layers"]["bus_stops"]["features"][0]["properties"]["name"] = "changed only by test caller"
        returned["sources"].clear()
        fresh = get_support_layers()
        self.assertEqual(fresh["layers"]["bus_stops"]["features"][0]["properties"]["name"], original)
        self.assertGreaterEqual(len(fresh["sources"]), 4)

    def test_official_source_identity_and_download_hashes_are_available(self):
        metadata = self.bundle["metadata"]
        self.assertEqual({s["id"] for s in self.bundle["sources"]},
                         {"OA-15067", "OA-21065", "OA-21066", "terrain_tiles"})
        for source in self.bundle["sources"]:
            self.assertTrue(source["name"] and source["publisher"] and source["url"])
        for name in ["bus.xlsx", "heat.csv", "cold.csv"]:
            source_file = metadata["raw_source_sha256"][name]
            self.assertGreater(source_file["bytes"], 0)
            self.assertRegex(source_file["sha256"], r"^[0-9a-f]{64}$")
        json.dumps(self.bundle, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
