"""Checks for directional bus rides and bounded walking transfers."""
import unittest

import networkx as nx

from journey_transit import Run, Snap, _best_finish, _ride_options, _transfer_boards


class JourneyTransitTests(unittest.TestCase):
    def test_ordered_ride_never_uses_a_stop_backwards(self):
        run = Run("line", "간선", ("first", "middle", "last"), (0, 3, 4))
        arrivals = _ride_options((run,), {"middle": 7}, {"first", "middle", "last"})
        self.assertNotIn("first", arrivals)
        self.assertNotIn("middle", arrivals)
        self.assertEqual(arrivals["last"].minutes, 11)
        self.assertEqual(arrivals["last"].ride.stops, ("middle", "last"))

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
        arrivals = _ride_options((first, second), {"a": 7}, matched)
        boards, _ = _transfer_boards(arrivals, walk, matched, 7, float("inf"))
        self.assertNotIn("c", boards)
        walk[1][2]["time_min"] = 4
        boards, previous = _transfer_boards(arrivals, walk, matched, 7, float("inf"))
        self.assertEqual(previous["c"][0], "b")
        self.assertEqual(boards["c"], 21)
        result, _, arrival = _best_finish(_ride_options((second,), boards, {"d"}), {"d": 2})
        self.assertEqual(result, 27)
        self.assertEqual(arrival.ride.stops, ("c", "d"))


if __name__ == "__main__":
    unittest.main()