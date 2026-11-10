"""Checks for directional bus rides and bounded walking transfers."""
import json
import unittest
from unittest.mock import patch

import networkx as nx

from journey_transit import (
    BoardWait, BusOperations, Run, Snap, Stop, TransitNetwork, _best_finish, _choose_path,
    _match_network, _prepare_runs, _ride_options, _snapshot, _transfer_options,
    compare_transit,
)


class JourneyTransitTests(unittest.TestCase):
    def test_ordered_ride_never_uses_a_stop_backwards(self):
        run = Run("line", "간선", ("first", "middle", "last"), (0, 3, 4))
        arrivals = _ride_options((run,), {"middle": 7}, {"first", "middle", "last"})
        self.assertNotIn("first", arrivals)
        self.assertNotIn("middle", arrivals)
        self.assertEqual(arrivals["last"].minutes, 11)
        self.assertEqual(arrivals["last"].ride.stops, ("middle", "last"))

    def test_directional_boarding_roles_preserve_through_ride(self):
        run = Run("r", "노선", ("a", "b", "c", "d"), (0, 2, 3, 4),
                  stop_roles=(None, "exit_only", "entry_only", None))
        arrivals = _ride_options((run,), {"a": 7, "b": 1}, set(run.stop_ids))
        self.assertEqual(arrivals["b"].minutes, 9)
        self.assertNotIn("c", arrivals)
        self.assertEqual(arrivals["d"].minutes, 16)
        self.assertEqual(arrivals["d"].ride.stops, ("a", "b", "c", "d"))

    def test_remaining_on_bus_does_not_pay_another_wait(self):
        run = Run("line", "간선", ("a", "b", "c"), (0, 3, 4))
        arrivals = _ride_options((run,), {"a": 7, "b": 13}, {"b", "c"})
        self.assertEqual(arrivals["c"].minutes, 14)
        self.assertEqual(arrivals["c"].ride.minutes, 7)
        self.assertEqual(arrivals["c"].ride.stops, ("a", "b", "c"))

    def test_transfer_respects_walk_direction_and_five_minute_limit(self):
        first = Run("line1", "마을1", ("a", "b"), (0, 3))
        second = Run("line2", "마을2", ("c", "d"), (0, 4))
        matched = {key: Snap(i, 0) for i, key in enumerate("abcd")}
        walk = nx.DiGraph()
        walk.add_nodes_from(range(4))
        walk.add_edge(1, 2, time_min=5.01)
        walk.add_edge(2, 1, time_min=2)
        arrivals = {stop: (arrival,) for stop, arrival in _ride_options((first, second), {"a": 7}, matched).items()}
        options = _transfer_options(arrivals, walk, matched, 7, float("inf"), {"c"}, None)
        self.assertNotIn("c", options)
        walk[1][2]["time_min"] = 4
        options = _transfer_options(arrivals, walk, matched, 7, float("inf"), {"c"}, None)
        previous = options["c"][0]
        self.assertEqual(previous.stop, "b")
        self.assertEqual(previous.arrival.minutes + previous.minutes + 7, 21)
        result, _, arrival = _best_finish(_ride_options((second,), {"c": 21}, {"d"}), {"d": 2})
        self.assertEqual(result, 27)
        self.assertEqual(arrival.ride.stops, ("c", "d"))


    @staticmethod
    def _mixed_fixture():
        walk = nx.DiGraph()
        for node in range(6):
            walk.add_node(node, lon=127.0 + node / 1000, lat=37.0)
        for start, end, minutes in ((0, 1, 2), (2, 3, 1), (4, 5, 1)):
            walk.add_edge(start, end, time_min=minutes, length_m=60)
        buses = (
            Run("bus_1", "마을1", ("bus:a", "bus:b"), (0, 2)),
            Run("bus_2", "간선2", ("bus:a", "bus:d"), (0, 4)),
        )
        rails = (Run("rail_1", "1호선", ("rail:c", "rail:d"), (0, 3), "rail", "seoul_rail"),)
        matched = {stop: Snap(node, 0) for stop, node in
                   zip(("bus:a", "bus:b", "bus:d", "rail:c", "rail:d"), (1, 2, 4, 3, 4))}
        return walk, buses, rails, matched

    def test_mixed_requires_both_modes_even_when_bus_direct_is_faster(self):
        walk, buses, rails, matched = self._mixed_fixture()
        args = (walk, matched, buses + rails, {1: 2}, {4: 1}, {"bus": 7, "rail": 5})
        self.assertEqual([ride.run.route_id for ride in _choose_path(*args, "combined").rides], ["bus_2"])
        self.assertEqual([ride.run.route_id for ride in _choose_path(*args, "mixed").rides], ["bus_1", "rail_1"])

    def test_rail_transfer_uses_forward_walk_and_two_boardings(self):
        walk, _, rails, matched = self._mixed_fixture()
        first = Run("rail_2", "2호선", ("rail:a", "rail:b"), (0, 3), "rail", "seoul_rail")
        matched.update({"rail:a": Snap(1, 0), "rail:b": Snap(2, 0)})
        args = (walk, matched, (first,) + rails, {1: 2}, {4: 1}, {"bus": 7, "rail": 5}, "rail")
        self.assertEqual([ride.run.route_id for ride in _choose_path(*args).rides], ["rail_2", "rail_1"])
        self.assertEqual(_choose_path(walk.reverse(copy=False), *args[1:]).rides, ())

    def test_cannot_reverse_on_same_route_and_keeps_other_transfer_service(self):
        walk, _, _, _ = self._mixed_fixture()
        forward = Run("line", "1호선", ("a", "b"), (0, 1), "rail", "seoul_rail")
        returning = Run("line", "1호선", ("b", "c"), (0, 2), "rail", "seoul_rail")
        other = Run("other", "2호선", ("a", "b"), (0, 3), "rail", "seoul_rail")
        matched = {"a": Snap(1, 0), "b": Snap(3, 0), "c": Snap(4, 0)}
        settings = (walk, matched, (forward, returning), {1: 2}, {4: 1}, {"rail": 5}, "rail")
        self.assertEqual(_choose_path(*settings).rides, ())
        result = _choose_path(*settings[:2], (forward, returning, other), *settings[3:])
        self.assertEqual([ride.run.route_id for ride in result.rides], ["other", "line"])

    def test_official_station_walk_replaces_snapped_shortcut(self):
        walk, _, rails, matched = self._mixed_fixture()
        first = Run("rail_2", "2호선", ("rail:a", "rail:b"), (0, 3), "rail", "seoul_rail")
        matched.update({"rail:a": Snap(1, 0), "rail:b": Snap(3, 0)})
        path = _choose_path(walk, matched, (first,) + rails, {1: 2}, {4: 1},
                            {"rail": 5}, "rail", {"rail:b": {"rail:c": 6}})
        self.assertEqual([ride.run.route_id for ride in path.rides], ["rail_2", "rail_1"])
        self.assertEqual(path.transfer.minutes, 6)
        self.assertTrue(path.transfer.station_reference)

    def test_official_station_transfer_counts_as_indoor_walk(self):
        walk, _, rails, matched = self._mixed_fixture()
        first = Run("rail_2", "2호선", ("rail:a", "rail:b"), (0, 3), "rail", "seoul_rail")
        matched.update({"rail:a": Snap(1, 0), "rail:b": Snap(3, 0)})
        stops = {stop: Stop(walk.nodes[snap.node]["lon"], 37, stop, stop)
                 for stop, snap in matched.items() if stop.startswith("rail:")}
        rail = TransitNetwork("seoul_rail", "seoul", "rail", stops, (first,) + rails, ({"id": "rail"},),
                              (), "min", "시간표", (), (("rail:b", "rail:c", 6),))
        with patch("journey_transit._local_networks", return_value=((rail,), matched)):
            result = compare_transit(None, {"node_id": 0}, {"node_id": 5}, walk,
                                     {"journey_transit_mode": "rail"})
        self.assertEqual(result["metrics"]["total_min"], 25)
        self.assertEqual(result["metrics"]["walk_min"], 9)
        self.assertEqual(result["metrics"]["outdoor_min"], 3)
        self.assertEqual(result["metrics"]["indoor_wait_min"], 10)
        self.assertTrue(any(feature["properties"].get("geometry_basis") == "station_transfer_reference"
                            for feature in result["segments"]["features"]))

    def test_route_specific_wait_changes_transfer_choice(self):
        walk = nx.DiGraph()
        walk.add_nodes_from(range(3))
        matched = {"rail:a": Snap(0, 0), "rail:b": Snap(1, 0), "bus:a": Snap(1, 0), "bus:b": Snap(2, 0)}
        first = Run("rail", "1호선", ("rail:a", "rail:b"), (0, 2), "rail", "busan_rail")
        fast = Run("fast", "급행", ("bus:a", "bus:b"), (0, 1), "bus", "busan_bus",
                   board_wait=BoardWait(8, "published_headway_half", "공개 배차"))
        frequent = Run("frequent", "일반", ("bus:a", "bus:b"), (0, 5), "bus", "busan_bus",
                       board_wait=BoardWait(1, "published_headway_half", "공개 배차"))
        args = (walk, matched, (first, fast, frequent), {0: 0}, {2: 0}, {"bus": 7, "rail": 5}, "mixed")
        self.assertEqual([ride.run.route_id for ride in _choose_path(*args).rides], ["rail", "frequent"])
        fixed = (first, fast._replace(board_wait=None), frequent._replace(board_wait=None))
        self.assertEqual([ride.run.route_id for ride in _choose_path(*args[:2], fixed, *args[3:]).rides], ["rail", "fast"])

    def test_busan_legacy_straight_distance_snapshot_is_unavailable(self):
        legacy = {"schema_version": 1, "segment_unit": "m", "stops": {}, "runs": [], "sources": []}
        with patch("journey_transit.Path.is_file", return_value=True), patch(
            "journey_transit.Path.read_text", return_value=json.dumps(legacy)
        ):
            self.assertIsNone(_snapshot.__wrapped__("busan", "bus"))

    def test_regional_distance_and_observed_time_and_headway_are_distinct(self):
        walk = nx.DiGraph()
        walk.add_nodes_from(range(3))
        matched = {f"busan_bus:{i}": Snap(i, 0) for i in range(3)}
        stops = {key: Stop(129.03 + i / 1000, 35.1, f"stop {i}", str(i))
                 for i, key in enumerate(matched)}
        run = Run("busan:87", "87", tuple(stops), (0, 900, 600), "bus", "busan_bus")
        shapes = {"busan:87|0|1": [[129.03, 35.1], [129.03, 35.101], [129.031, 35.1]],
                  "busan:87|1|2": [[129.031, 35.1], [129.032, 35.1]]}
        bus = TransitNetwork("busan_bus", "busan", "bus", stops, (run,), ({"id": "geometry"},),
                             (), "m", "실제 운행 경로 거리·속도", (), timing_method="segment_distance_model",
                             distance_basis="bims_route_shape", section_shapes=shapes)
        operations = BusOperations(
            {"busan:87": {"headway_min": [8, 12], "headway_source_id": "headway"}},
            {"busan:87|0|1": {"minutes": 2, "source_id": "timing"}},
            ({"id": "headway"}, {"id": "timing"}),
        )
        with patch("journey_transit._local_networks", return_value=((bus,), matched)), patch(
            "journey_transit._bus_operations", return_value=operations
        ):
            origin, destination = {"node_id": 0}, {"node_id": 2}
            result = compare_transit(None, origin, destination, walk, {"journey_transit_mode": "bus"})
            fixed = compare_transit(None, origin, destination, walk, {
                "journey_transit_mode": "bus", "bus_wait_policy": "fixed",
            })
        self.assertEqual(result["metrics"]["total_min"], 9)
        self.assertEqual(result["metrics"]["outdoor_wait_min"], 5)
        self.assertEqual(result["metrics"]["in_vehicle_min"], 4)
        self.assertEqual(fixed["metrics"]["total_min"], 11)
        self.assertEqual(fixed["transit_legs"][0]["wait_basis"], "fixed_wait")
        leg, = result["transit_legs"]
        self.assertEqual(leg["distance_m"], 1500)
        self.assertEqual(leg["headway_range_min"], (8, 12))
        self.assertEqual(leg["timing_methods"], ["observed_section_time", "segment_distance_model"])
        self.assertEqual(leg["geometry_basis"], "official_route_shape")
        self.assertEqual({source["id"] for source in result["sources"]}, {"geometry", "timing", "headway"})
        self.assertEqual({source["id"] for source in fixed["sources"]}, {"geometry", "timing"})
        self.assertIn([129.03, 35.101], result["segments"]["features"][0]["geometry"]["coordinates"])

    def test_published_period_wait_and_timing_precedence(self):
        run = Run("87", "87", ("busan_bus:a", "busan_bus:b", "busan_bus:c"), (0, 900, 600), "bus", "busan_bus")
        network = TransitNetwork("busan_bus", "busan", "bus", {}, (run,), (), (), "m", "거리",
                                 (), timing_method="segment_distance_model")
        entry = {
            "headway_min": 8, "headways": {"weekday_peak": 5, "weekday_offpeak": 8, "holiday": 10},
            "headway_source_id": "interval", "published_route_runtime_min": 90,
            "published_route_distance_m": 30_000, "published_runtime_source_id": "route-duration",
        }
        section = {"minutes": 2, "timing_basis": "published_first_last_time_difference",
                   "timing_label": "첫·막차", "source_id": "timetable"}
        operations = BusOperations({"87": entry}, {"87|a|b": section}, ())
        peak, = _prepare_runs(network, operations, {"bus": 7}, "published_headway", 1 / 300, "weekday_peak")
        self.assertEqual(peak.board_wait.minutes, 2.5)
        self.assertEqual(peak.board_wait.headway_period, "weekday_peak")
        self.assertEqual(peak.minutes, (0, 2, 1.8))
        self.assertEqual([timing.basis for timing in peak.section_timings[1:]],
                         ["published_first_last_time_difference", "published_route_time_allocation"])
        self.assertEqual([timing.source_id for timing in peak.section_timings[1:]], ["timetable", "route-duration"])
        holiday, = _prepare_runs(network, operations, {"bus": 7}, "published_headway", 1 / 300, "holiday")
        self.assertEqual(holiday.board_wait.minutes, 5)
        fixed, = _prepare_runs(network, operations, {"bus": 7}, "fixed", 1 / 300, "weekday_peak")
        self.assertEqual(fixed.board_wait.minutes, 7)
        self.assertIsNone(fixed.board_wait.headway_period)

    def test_local_shape_cache_excludes_unused_outer_sections(self):
        stop_ids = tuple(f"busan_bus:{i}" for i in range(5))
        run = Run("line", "노선", stop_ids, (0, 200, 300, 400, 500), "bus", "busan_bus")
        stops = {key: Stop(lon, 35.1, key, key) for key, lon in zip(stop_ids, (1, 2, 8, 3, 10))}
        shapes = {f"line|{i}|{i+1}": [[stops[stop_ids[i]].lon, 35.1], [stops[stop_ids[i+1]].lon, 35.1]]
                  for i in range(4)}
        bus = TransitNetwork("busan_bus", "busan", "bus", stops, (run,), (), (), "m", "거리", (),
                             distance_basis="bims_route_shape", section_shapes=shapes)

        class Gis:
            def _snap(self, lon, lat):
                return int(lon), 0

        local, matches = _match_network(Gis(), bus, (2, 35, 3, 36))
        self.assertEqual(local.runs[0].stop_ids, stop_ids[1:4])
        self.assertEqual(local.runs[0].minutes, (0, 300, 400))
        self.assertEqual(set(local.section_shapes), {"line|1|2", "line|2|3"})
        self.assertEqual(set(matches), {stop_ids[1], stop_ids[3]})

    def test_mixed_reports_bus_outdoor_wait_rail_indoor_wait_and_used_sources(self):
        walk, buses, rails, matched = self._mixed_fixture()
        networks = []
        for mode, runs in (("bus", buses), ("rail", rails)):
            stops = {stop: Stop(walk.nodes[snap.node]["lon"], 37, stop, stop)
                     for stop, snap in matched.items() if stop.startswith(mode + ":")}
            networks.append(TransitNetwork(f"seoul_{mode}", "seoul", mode, stops, runs, ({"id": mode},),
                                           (), "min", "운행시간 자료", ()))

        class SchematicGis:
            def _snap(self, lon, lat, drive=False):
                raise ValueError("local road alignment unavailable")

        with patch("journey_transit._local_networks", return_value=(tuple(networks), matched)):
            result = compare_transit(SchematicGis(), {"node_id": 0}, {"node_id": 5}, walk,
                                     {"journey_transit_mode": "mixed"})
        self.assertEqual(result["transit_modes"], ["bus", "rail"])
        self.assertEqual([source["id"] for source in result["sources"]], ["bus", "rail"])
        self.assertEqual(result["metrics"]["total_min"], 21)
        self.assertEqual(result["metrics"]["outdoor_wait_min"], 7)
        self.assertEqual(result["metrics"]["indoor_wait_min"], 5)
        self.assertEqual([leg["time_min"] for leg in result["transit_legs"]], [2, 3])
        self.assertEqual([leg["geometry_basis"] for leg in result["transit_legs"]], ["stop_sequence", "station_sequence"])


if __name__ == "__main__":
    unittest.main()