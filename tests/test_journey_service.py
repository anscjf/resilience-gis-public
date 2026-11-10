from types import SimpleNamespace
import unittest

import networkx as nx

from journey_service import _drt_routes, _road_times


class JourneyServiceTest(unittest.TestCase):
    def test_road_labels_require_different_alighting_curb_and_respect_direction(self):
        drive = nx.DiGraph()
        drive.add_edge("a", "b", length_m=300)
        drive.add_edge("a", "c", length_m=30, access="private")
        drive.add_edge("b", "d", length_m=150, motor_vehicle="no")
        drive.add_node("e")
        exits = {node: ([node], 0, 0) for node in ("a", "b", "c", "d", "e")}
        boarding, labels = _road_times(drive, exits, {"a", "b", "e"}, 300)
        self.assertEqual(boarding, {"a": (1, "b")})
        self.assertEqual(labels["a"]["b"], (1, "b"))

    def test_hub_wait_changes_exposure_with_same_travel_and_total(self):
        walk, drive = nx.DiGraph(), nx.DiGraph()
        for index, node in enumerate(("home", "hub", "curb", "exit", "facility")):
            walk.add_node(node, lon=127 + index * .001, lat=37.0)
        for node in ("home", "curb", "exit"):
            drive.add_node(node, **walk.nodes[node])
        for start, end, length in (("home", "hub", 100), ("hub", "curb", 80), ("exit", "facility", 70)):
            walk.add_edge(start, end, length_m=length, time_min=length / 60)
        for start, end, length in (("home", "exit", 900), ("curb", "exit", 600)):
            drive.add_edge(start, end, length_m=length, highway="residential")
        gis = SimpleNamespace(drive=drive)
        origin, destination, hub = {"node_id": "home"}, {"node_id": "facility"}, {
            "id": "hub_01", "node_id": "hub", "name": "거점 01"}
        settings = {"drt_speed_kmh": 18, "drt_wait_min": 7, "hub_drt_wait_min": 9, "hub_open": True}
        direct, opened = _drt_routes(gis, origin, destination, [hub], walk, settings)
        _, closed = _drt_routes(gis, origin, destination, [hub], walk, {**settings, "hub_open": False})
        self.assertEqual(direct["metrics"]["outdoor_wait_min"], 7)
        self.assertEqual(opened["metrics"]["outdoor_wait_min"], 0)
        self.assertEqual(opened["metrics"]["indoor_wait_min"], 9)
        self.assertEqual(closed["metrics"]["outdoor_wait_min"], 9)
        self.assertEqual(closed["metrics"]["total_min"], opened["metrics"]["total_min"])
        self.assertEqual(opened["hub_id"], "hub_01")
        self.assertEqual([step["mode"] for step in opened["steps"]],
                         ["walk", "indoor_wait", "walk", "drt", "walk"])
        self.assertEqual(opened["segments"]["features"][-1]["geometry"]["coordinates"][-1], [127.004, 37.0])
        _, unavailable = _drt_routes(gis, origin, destination, [], walk, settings)
        self.assertEqual(unavailable["status"], "unavailable")
        self.assertIsNone(unavailable["metrics"]["total_min"])


if __name__ == "__main__":
    unittest.main()
