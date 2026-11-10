"""Existing Seoul bus journeys using measured directional stop-pair running times."""
from collections import defaultdict
from functools import lru_cache
import json
import math
from pathlib import Path
from threading import Lock
from typing import NamedTuple
from weakref import WeakKeyDictionary

import networkx as nx


SNAP_MAX_M = 70.0
ACCESS_LIMIT_MIN = 12.0
TRANSFER_LIMIT_MIN = 5.0
_SNAPSHOT = Path(__file__).resolve().parent / "data" / "journey" / "seoul_bus_network.json"
_SNAP_CACHE = WeakKeyDictionary()
_SNAP_LOCK = Lock()


class Stop(NamedTuple):
    lon: float
    lat: float
    name: str
    ars: str


class Snap(NamedTuple):
    node: int
    distance: float


class Run(NamedTuple):
    route_id: str
    route_name: str
    stop_ids: tuple
    minutes: tuple


class Ride(NamedTuple):
    run: Run
    first: int
    last: int
    minutes: float

    @property
    def stops(self):
        return self.run.stop_ids[self.first:self.last + 1]


class Arrival(NamedTuple):
    minutes: float
    ride: Ride


@lru_cache(maxsize=1)
def _snapshot():
    if not _SNAPSHOT.is_file():
        return None
    data = json.loads(_SNAPSHOT.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        return None
    stops = {key: Stop(*values) for key, values in data["stops"].items()}
    runs = [
        Run(route_id, name, tuple(item[0] for item in run), tuple(item[1] for item in run))
        for route_id, name, run in data["runs"]
    ]
    return data["sources"], data["reference_days"], stops, runs


def _local_stops(gis, stops, runs):
    with _SNAP_LOCK:
        cached = _SNAP_CACHE.get(gis)
    if cached is not None:
        return cached

    nodes = list(gis.walk.nodes.values())
    if not nodes:
        return {}, ()
    west, east = min(n["lon"] for n in nodes) - .001, max(n["lon"] for n in nodes) + .001
    south, north = min(n["lat"] for n in nodes) - .001, max(n["lat"] for n in nodes) + .001
    matched = {}
    for key, stop in stops.items():
        if west <= stop.lon <= east and south <= stop.lat <= north:
            node, distance = gis._snap(stop.lon, stop.lat)
            if distance <= SNAP_MAX_M:
                matched[key] = Snap(node, distance)
    local_runs = tuple(run for run in runs if sum(stop in matched for stop in run.stop_ids) >= 2)
    served = {stop for run in local_runs for stop in run.stop_ids}
    result = {stop: snap for stop, snap in matched.items() if stop in served}, local_runs
    with _SNAP_LOCK:
        _SNAP_CACHE[gis] = result
    return result


def _ride_options(runs, board_minutes, exits):
    """Sweep directional runs, carrying the best boarding time along each run."""
    arrivals = {}
    for run in runs:
        best, in_vehicle, board_index = math.inf, 0., 0
        for index, (stop, segment) in enumerate(zip(run.stop_ids, run.minutes)):
            if math.isfinite(best):
                best += segment
                in_vehicle += segment
                if stop in exits and best < (arrivals[stop].minutes if stop in arrivals else math.inf):
                    arrivals[stop] = Arrival(best, Ride(run, board_index, index, in_vehicle))
            boarding = board_minutes.get(stop, math.inf)
            if boarding < best:
                best, in_vehicle, board_index = boarding, 0., index
    return arrivals


def _best_finish(arrivals, finishes):
    return min(
        ((arrival.minutes + finishes[stop], stop, arrival)
         for stop, arrival in arrivals.items() if stop in finishes),
        default=(math.inf, "", None),
    )


def _transfer_boards(first, walk, matched, wait, ceiling):
    by_node = defaultdict(list)
    for stop, snap in matched.items():
        by_node[snap.node].append(stop)
    boards, previous = {}, {}
    for stop, arrival in sorted(first.items(), key=lambda item: (item[1].minutes, item[0])):
        cutoff = min(TRANSFER_LIMIT_MIN, ceiling - arrival.minutes - wait)
        if cutoff < 0:
            break
        links = nx.single_source_dijkstra_path_length(walk, matched[stop].node, cutoff=cutoff, weight="time_min")
        for node, minutes in links.items():
            for board in by_node.get(node, ()):
                total = arrival.minutes + minutes + wait
                if total < boards.get(board, math.inf):
                    boards[board] = total
                    previous[board] = stop, arrival, minutes
    return boards, previous


def _great_circle(lon1, lat1, lon2, lat2):
    # Only used to screen candidate map alignments or label schematic distances.
    radius = 6_371_000.
    dlat, dlon = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    value = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return 2 * radius * math.asin(min(1., math.sqrt(value)))


def _drive_alignment(gis, points):
    """Try a local road-network alignment between each pair of official stops."""
    try:
        nodes = [gis._snap(stop.lon, stop.lat, drive=True) for stop in points]
    except (ValueError, IndexError):
        return None
    if any(distance > SNAP_MAX_M for _, distance in nodes):
        return None

    coordinates, total_distance = [], 0.
    for index, ((start, _), (end, _)) in enumerate(zip(nodes, nodes[1:])):
        first, second = points[index:index + 2]
        direct = _great_circle(first.lon, first.lat, second.lon, second.lat)
        try:
            path = nx.shortest_path(gis.drive, start, end, weight="length_m")
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return None
        distance = sum(float(gis.drive[a][b]["length_m"]) for a, b in zip(path, path[1:]))
        if distance > max(300., 3 * direct) or (distance <= 0 and direct > 30):
            return None
        part = [[gis.drive.nodes[node]["lon"], gis.drive.nodes[node]["lat"]] for node in path]
        coordinates.extend(part[1:] if coordinates else part)
        total_distance += distance
    return (coordinates, total_distance) if len(coordinates) >= 2 else None


def _ride_feature(gis, ride, stops, sequence):
    points = [stops[stop] for stop in ride.stops]
    road = _drive_alignment(gis, points)
    if road:
        coordinates, length = road
        basis = "road_network_alignment"
    else:
        coordinates = [[stop.lon, stop.lat] for stop in points]
        length = sum(_great_circle(a.lon, a.lat, b.lon, b.lat) for a, b in zip(points, points[1:]))
        basis = "stop_sequence"
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coordinates},
        "properties": {"mode": "bus", "stage": "bus_ride", "role": "bus_ride", "sequence": sequence,
                       "time_min": ride.minutes, "length_m": length, "route_id": ride.run.route_id,
                       "route_name": ride.run.route_name, "geometry_basis": basis,
                       "time_basis": "observed_mean", "stop_count": len(points)},
    }


def _render(gis, origin, destination, walk, stops, matched, first, second, wait):
    from journey_service import line_feature, route_result, stop_feature

    segments, markers, rides = [], [], []
    sequence = 0

    def add_walk(start, end, stage):
        nonlocal sequence
        if start == end:
            return
        path = nx.shortest_path(walk, start, end, weight="time_min")
        edges = [walk[a][b] for a, b in zip(path, path[1:])]
        sequence += 1
        segments.append(line_feature(walk, path, "walk", stage, sum(e["time_min"] for e in edges),
                                     sum(e["length_m"] for e in edges), sequence))

    def add_ride(ride, *, after_transfer=False):
        nonlocal sequence
        board_id, exit_id = ride.stops[0], ride.stops[-1]
        board, exit = stops[board_id], stops[exit_id]
        sequence += 1
        marker = stop_feature(board.lon, board.lat, board.name, "outdoor_wait", "wait", wait, sequence)
        marker["properties"].update({
            "route_name": ride.run.route_name, "stop_id": board_id, "ars_id": board.ars,
            "snap_m": round(matched[board_id].distance, 1), "boarding_role": "transfer" if after_transfer else "board",
        })
        markers.append(marker)
        sequence += 1
        feature = _ride_feature(gis, ride, stops, sequence)
        segments.append(feature)
        markers.append(stop_feature(exit.lon, exit.lat, exit.name, "bus", "alight", sequence=sequence))
        rides.append({"route_name": ride.run.route_name, "route_id": ride.run.route_id, "from": board.name,
                      "to": exit.name, "geometry_basis": feature["properties"]["geometry_basis"]})

    add_walk(origin["node_id"], matched[first.stops[0]].node, "walk_to_stop")
    add_ride(first)
    last = first
    if second is not None:
        add_walk(matched[first.stops[-1]].node, matched[second.stops[0]].node, "transfer_walk")
        add_ride(second, after_transfer=True)
        last = second
    add_walk(matched[last.stops[-1]].node, destination["node_id"], "walk_from_stop")
    result = route_result("transit", segments, markers, transfers=int(second is not None))
    result["transit_legs"] = rides
    return result


def compare_transit(gis, origin, destination, walk_graph, settings):
    """Find a single Seoul bus or one transfer on the same climate walk graph."""
    from journey_service import route_result

    snapshot = _snapshot()
    if not snapshot:
        return route_result("transit", status="unavailable", reason="버스 노선·운행시간 자료가 없습니다.")
    sources, days, stops, runs = snapshot
    matched, runs = _local_stops(gis, stops, runs)
    wait = float(settings.get("transit_wait_min", 7.0))
    assumptions = [
        f"서울 버스 정류장 간 차내시간은 {days[0][:4]}년 {int(days[0][4:6])}월 {int(days[0][6:])}~{int(days[-1][6:])}일의 평일 일평균 관측값을 사용합니다.",
        f"버스 승차당 실외 대기 {wait:g}분, 처음과 마지막 보행 각 {ACCESS_LIMIT_MIN:g}분, 환승 최대 1회·환승 보행 {TRANSFER_LIMIT_MIN:g}분을 적용합니다.",
        f"정류장은 {SNAP_MAX_M:g}m 내 보행망 노드에서 연결합니다. 정류장과 보행망 연결점 사이의 세부 동선·신호 대기는 제외합니다.",
        "버스 지도선은 정류장 순서와 도로망을 맞춘 경로입니다. 도로망에서 확인되지 않는 구간은 정류장 연결선으로 표시합니다.",
    ]
    if settings.get("mobility") == "wheelchair":
        assumptions.append("휠체어 여정은 승차 가능한 버스가 배차되는 조건으로 계산합니다.")
    if not runs:
        return route_result("transit", status="unavailable", reason="확보한 서울 버스 노선·운행시간 자료 범위 밖입니다.")

    def with_basis(route):
        route.update(sources=sources, assumptions=assumptions, observation_days=days, transit_basis="seoul_bus_weekday_observations")
        return route

    access = nx.single_source_dijkstra_path_length(walk_graph, origin["node_id"], cutoff=ACCESS_LIMIT_MIN, weight="time_min")
    egress = nx.single_source_dijkstra_path_length(walk_graph.reverse(copy=False), destination["node_id"],
                                                  cutoff=ACCESS_LIMIT_MIN, weight="time_min")
    boards = {stop: access[snap.node] + wait for stop, snap in matched.items() if snap.node in access}
    finishes = {stop: egress[snap.node] for stop, snap in matched.items() if snap.node in egress}
    if not boards or not finishes:
        return with_basis(route_result("transit", status="unreachable", reason="출발지 또는 목적지에서 12분 내 연결되는 정류장이 없습니다."))
    first = _ride_options(runs, boards, matched)
    direct_total, _, direct = _best_finish(first, finishes)
    transfer_boards, previous = _transfer_boards(first, walk_graph, matched, wait, direct_total)
    transfer_total, _, transfer = _best_finish(_ride_options(runs, transfer_boards, finishes), finishes)
    if transfer is not None and transfer_total < direct_total:
        earlier = previous[transfer.ride.stops[0]][1]
        return with_basis(_render(gis, origin, destination, walk_graph, stops, matched, earlier.ride, transfer.ride, wait))
    if direct is not None:
        return with_basis(_render(gis, origin, destination, walk_graph, stops, matched, direct.ride, None, wait))
    return with_basis(route_result("transit", status="unreachable", reason="관측 운행시간이 있는 노선에서 직행·1회 환승 경로를 찾지 못했습니다."))