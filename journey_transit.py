"""Ordered bus and rail services with direction-sensitive pedestrian transfers."""
from collections import defaultdict
from functools import lru_cache
import json
import math
from pathlib import Path
from threading import Lock
from typing import NamedTuple
from weakref import WeakKeyDictionary

import networkx as nx


BUS_SNAP_MAX_M = 70.0
RAIL_SNAP_MAX_M = 160.0
ACCESS_LIMIT_MIN = 12.0
TRANSFER_LIMIT_MIN = 5.0
_BUSAN_DISTANCE_BASES = frozenset({
    "bims_route_shape", "bims_section_distance", "osm_route_geometry", "road_network_reconstruction",
})
_HEADWAY_PERIOD_LABELS = {
    "weekday_offpeak": "평일 비첨두", "weekday_peak": "평일 첨두", "holiday": "휴일",
}
_SNAPSHOT_ROOT = Path(__file__).resolve().parent / "data" / "journey"
# Broad search envelopes only prevent loading unrelated cities. Actual service
# availability requires at least two stops of the same directional run to match.
_CITY_ENVELOPES = {
    "seoul": (125.9, 36.6, 128.3, 38.6),
    "daejeon": (126.9, 35.9, 128.0, 36.9),
    "busan": (128.1, 34.6, 130.0, 36.05),
}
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


class BoardWait(NamedTuple):
    minutes: float
    basis: str
    label: str
    headway_min: float | None = None
    headway_range_min: tuple | None = None
    source_id: str | None = None
    headway_period: str | None = None


class SectionTiming(NamedTuple):
    minutes: float
    basis: str
    label: str
    source_id: str | None = None


class BusOperations(NamedTuple):
    routes: dict
    segment_minutes: dict
    sources: tuple


class Run(NamedTuple):
    route_id: str
    route_name: str
    stop_ids: tuple
    minutes: tuple
    mode: str = "bus"
    network: str = "seoul_bus"
    stop_roles: tuple = ()
    board_wait: BoardWait | None = None
    section_distances: tuple = ()
    section_timings: tuple = ()


class TransitNetwork(NamedTuple):
    key: str
    city: str
    mode: str
    stops: dict
    runs: tuple
    sources: tuple
    days: tuple
    segment_unit: str
    timing_basis: str
    assumptions: tuple
    transfers: tuple = ()
    timing_method: str = "source_timing"
    distance_basis: str | None = None
    section_shapes: dict | None = None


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


class Transfer(NamedTuple):
    stop: str
    arrival: Arrival
    minutes: float
    station_reference: bool = False


class TransitPath(NamedTuple):
    rides: tuple = ()
    transfer: Transfer | None = None


@lru_cache(maxsize=3)
def _snapshot(city, mode):
    key = f"{city}_{mode}"
    path = _SNAPSHOT_ROOT / f"{key}_network.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        return None
    unit = data.get("segment_unit", "min")
    if unit not in {"min", "m"}:
        return None
    distance_basis = data.get("distance_basis")
    # Reject the previously bundled Busan chord estimates even when an older
    # data directory is opened with the newer runtime.
    if key == "busan_bus" and unit == "m" and distance_basis not in _BUSAN_DISTANCE_BASES:
        return None
    stops = {f"{key}:{stop}": Stop(*values) for stop, values in data["stops"].items()}
    runs = tuple(
        Run(route_id, name, tuple(f"{key}:{item[0]}" for item in run),
            tuple(item[1] for item in run), mode, key, tuple(item[2] if len(item) > 2 else None for item in run))
        for route_id, name, run in data["runs"]
    )
    label = data.get("timing_label") or data.get("timing_basis") or ("노선 구간거리와 설정 속도" if unit == "m" else
            "평일 구간별 평균 운행시간" if key == "seoul_bus" else "구간별 운행시간 자료")
    transfers = tuple(
        (f"{key}:{start}", f"{key}:{end}", minutes) for start, end, minutes in data.get("transfers", ())
        if f"{key}:{start}" in stops and f"{key}:{end}" in stops and math.isfinite(minutes) and minutes > 0
    )
    method = ("segment_distance_model" if unit == "m" else "observed_mean" if key == "seoul_bus"
              else data.get("timing_basis") or "source_timing")
    return TransitNetwork(key, city, mode, stops, runs, tuple(data["sources"]),
                          tuple(data.get("reference_days", ())), unit, label, tuple(data.get("assumptions", ())),
                          transfers, method, distance_basis, data.get("section_shapes"))


@lru_cache(maxsize=3)
def _bus_operations(city):
    path = _SNAPSHOT_ROOT / f"{city}_bus_operations.json"
    if not path.is_file():
        return BusOperations({}, {}, ())
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema_version") != 1:
        return BusOperations({}, {}, ())
    return BusOperations(data.get("routes", {}), data.get("segment_minutes", {}), tuple(data.get("sources", ())))


def _positive(value):
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def _section_key(route_id, start, end):
    return "|".join((route_id, start.split(":", 1)[-1], end.split(":", 1)[-1]))


def _boarding_wait(run, entry, waits, policy, period):
    minutes = waits[run.mode]
    if run.mode != "bus" or policy == "fixed" or run.network == "seoul_bus":
        label = "버스 설정 대기" if run.mode == "bus" else "지하철 설정 대기"
        return BoardWait(minutes, "fixed_wait", label)
    periods = entry.get("headways")
    interval = periods.get(period) if periods else entry.get("headway_min")
    if _positive(interval):
        headway = interval
        interval_range = None
    elif (isinstance(interval, (tuple, list)) and len(interval) == 2
          and all(_positive(value) for value in interval) and interval[0] <= interval[1]):
        headway = sum(interval) / 2
        interval_range = tuple(interval)
    else:
        return BoardWait(minutes, "fixed_wait_fallback", "공개 배차자료 미연결 · 설정 대기")
    label = entry.get("headway_label") or "공개 배차간격의 절반"
    if periods and period in _HEADWAY_PERIOD_LABELS:
        label = f"{_HEADWAY_PERIOD_LABELS[period]} · {label}"
    return BoardWait(headway / 2, "published_headway_half", label, headway, interval_range,
                     entry.get("headway_source_id"), period if periods else None)


def _section_timing(run, network, operations, index, value, minutes_per_meter, entry):
    if index == 0:
        return SectionTiming(0., network.timing_method, network.timing_basis)
    observed = operations.segment_minutes.get(_section_key(run.route_id, *run.stop_ids[index-1:index+1]))
    if _positive(observed):
        source_id = operations.sources[0].get("id") if len(operations.sources) == 1 else None
        return SectionTiming(observed, "observed_section_time", "구간별 관측 운행시간", source_id)
    if isinstance(observed, dict) and _positive(observed.get("minutes")):
        return SectionTiming(
            observed["minutes"], observed.get("timing_basis") or observed.get("basis") or "observed_section_time",
            observed.get("timing_label") or observed.get("label") or "구간별 관측 운행시간",
            observed.get("source_id"),
        )
    if not _positive(value):
        return None
    runtime = entry.get("published_route_runtime_min")
    distance = entry.get("published_route_distance_m")
    if network.segment_unit == "m" and _positive(runtime) and _positive(distance):
        return SectionTiming(value * runtime / distance, "published_route_time_allocation",
                             entry.get("published_runtime_label") or "공식 노선 운행시간의 거리비례 배분",
                             entry.get("published_runtime_source_id"))
    minutes = value * minutes_per_meter if network.segment_unit == "m" else value
    return SectionTiming(minutes, network.timing_method, network.timing_basis)


def _prepare_runs(network, operations, waits, policy, minutes_per_meter, period):
    for run in network.runs:
        entry = operations.routes.get(run.route_id, {})
        wait = _boarding_wait(run, entry, waits, policy, period)
        if network.segment_unit == "min" and not operations.segment_minutes:
            yield run._replace(board_wait=wait)
            continue
        timings = tuple(_section_timing(run, network, operations, index, value, minutes_per_meter, entry)
                        for index, value in enumerate(run.minutes))
        if any(timing is None for timing in timings):
            continue
        yield run._replace(minutes=tuple(timing.minutes for timing in timings), section_timings=timings,
                           section_distances=tuple(value if _positive(value) else None for value in run.minutes)
                           if network.segment_unit == "m" else (),
                           board_wait=wait)


def _match_network(gis, network, bounds):
    west, south, east, north = bounds
    maximum = RAIL_SNAP_MAX_M if network.mode == "rail" else BUS_SNAP_MAX_M
    matched = {}
    for key, stop in network.stops.items():
        if west <= stop.lon <= east and south <= stop.lat <= north:
            node, distance = gis._snap(stop.lon, stop.lat)
            if distance <= maximum:
                matched[key] = Snap(node, distance)
    runs = []
    for run in network.runs:
        local = [index for index, stop in enumerate(run.stop_ids) if stop in matched]
        if len(local) < 2:
            continue
        # Legs cannot board before the first or alight after the last matched
        # stop. Keep every intervening stop, including detours outside the area.
        start, end = local[0], local[-1] + 1
        runs.append(run._replace(stop_ids=run.stop_ids[start:end], minutes=(0.,) + run.minutes[start + 1:end],
                                 stop_roles=run.stop_roles[start:end]))
    served = {stop for run in runs for stop in run.stop_ids}
    if not served:
        return None
    shapes = None
    if network.section_shapes:
        keys = {_section_key(run.route_id, start, end) for run in runs for start, end in zip(run.stop_ids, run.stop_ids[1:])}
        shapes = {key: network.section_shapes[key] for key in keys if key in network.section_shapes}
    return network._replace(stops={stop: network.stops[stop] for stop in served}, runs=tuple(runs), section_shapes=shapes), {
        stop: snap for stop, snap in matched.items() if stop in served
    }


def _local_networks(gis):
    with _SNAP_LOCK:
        cached = _SNAP_CACHE.get(gis)
    if cached is not None:
        return cached

    nodes = gis.walk.nodes.values()
    if not nodes:
        return (), {}
    west, east = min(n["lon"] for n in nodes) - .002, max(n["lon"] for n in nodes) + .002
    south, north = min(n["lat"] for n in nodes) - .002, max(n["lat"] for n in nodes) + .002
    networks, matched = [], {}
    for city, (w, s, e, n) in _CITY_ENVELOPES.items():
        if east < w or west > e or north < s or south > n:
            continue
        for mode in ("bus", "rail"):
            network = _snapshot(city, mode)
            if network is None:
                continue
            local = _match_network(gis, network, (west, south, east, north))
            if local:
                limited, snaps = local
                networks.append(limited)
                matched.update(snaps)
    result = tuple(networks), matched
    with _SNAP_LOCK:
        _SNAP_CACHE[gis] = result
    return result


def available_transit_modes(gis):
    networks, _ = _local_networks(gis)
    return sorted({network.mode for network in networks})



def _ride_options(runs, board_minutes, exits, *, distinct_services=False):
    """Sweep directional runs, carrying the best boarding time along each run."""
    arrivals = {}
    boarding_time = board_minutes if callable(board_minutes) else lambda _run, stop: board_minutes.get(stop, math.inf)
    for run in runs:
        service = (run.network, run.route_id)
        best, in_vehicle, board_index = math.inf, 0., 0
        for index, (stop, segment) in enumerate(zip(run.stop_ids, run.minutes)):
            role = run.stop_roles[index] if run.stop_roles else None
            if math.isfinite(best):
                best += segment
                in_vehicle += segment
                key = (stop, service) if distinct_services else stop
                if role != "entry_only" and stop in exits and best < (arrivals[key].minutes if key in arrivals else math.inf):
                    arrivals[key] = Arrival(best, Ride(run, board_index, index, in_vehicle))
            boarding = boarding_time(run, stop)
            if role != "exit_only" and boarding < best:
                best, in_vehicle, board_index = boarding, 0., index
    return arrivals


def _best_finish(arrivals, finishes):
    return min(
        ((arrival.minutes + finishes[stop], stop, arrival)
         for stop, arrival in arrivals.items() if stop in finishes),
        default=(math.inf, "", None),
    )


def _best_two_by_stop(labels, minutes):
    """Retain two distinct services so one can be excluded when boarding again."""
    by_stop = defaultdict(list)
    for (stop, _), label in labels.items():
        by_stop[stop].append(label)
    return {stop: sorted(choices, key=minutes)[:2] for stop, choices in by_stop.items()}


def _transfer_options(first, walk, matched, wait, ceiling, targets, station_links):
    by_node = defaultdict(list)
    for stop in targets:
        by_node[matched[stop].node].append(stop)
    labels = {}

    def total(transfer):
        return transfer.arrival.minutes + transfer.minutes + wait

    def add(board, transfer):
        run = transfer.arrival.ride.run
        key = (board, (run.network, run.route_id))
        if total(transfer) < (total(labels[key]) if key in labels else ceiling):
            labels[key] = transfer

    for stop, arrivals in sorted(first.items(), key=lambda item: (item[1][0].minutes, item[0])):
        cutoff = min(TRANSFER_LIMIT_MIN, ceiling - arrivals[0].minutes - wait)
        if cutoff < 0:
            break
        station_exits = station_links.get(stop, {}) if station_links else {}
        for board, minutes in station_exits.items():
            if board in targets:
                for arrival in arrivals:
                    add(board, Transfer(stop, arrival, minutes, True))
        links = nx.single_source_dijkstra_path_length(walk, matched[stop].node, cutoff=cutoff, weight="time_min")
        for node, minutes in links.items():
            for board in by_node.get(node, ()):
                if board not in station_exits:
                    for arrival in arrivals:
                        add(board, Transfer(stop, arrival, minutes))
    return _best_two_by_stop(labels, total)


def _different_service(options, run, stop):
    for transfer in options.get(stop, ()):
        previous = transfer.arrival.ride.run
        if (previous.network, previous.route_id) != (run.network, run.route_id):
            return transfer
    return None


def _choose_path(walk, matched, runs, access, egress, waits, mode, station_links=None):
    runs_by_mode = {key: tuple(run for run in runs if run.mode == key) for key in waits}
    board_stops = {key: {stop for run in group for stop in run.stop_ids if stop in matched}
                   for key, group in runs_by_mode.items() if group}
    def wait_for(run):
        return run.board_wait.minutes if run.board_wait else waits[run.mode]

    minimum_waits = {key: min(wait_for(run) for run in runs_by_mode[key]) for key in board_stops}
    first = {}
    finishes = {stop: egress[snap.node] for stop, snap in matched.items() if snap.node in egress}
    if not finishes:
        return TransitPath()
    best_time, best = math.inf, TransitPath()
    for key, stops in board_stops.items():
        approach = {stop: access[matched[stop].node] for stop in stops if matched[stop].node in access}

        def board(run, stop):
            return approach.get(stop, math.inf) + wait_for(run)

        labels = _ride_options(runs_by_mode[key], board, matched, distinct_services=True)
        first[key] = _best_two_by_stop(labels, lambda arrival: arrival.minutes)
        if mode != "mixed":
            total, _, arrival = _best_finish({stop: choices[0] for stop, choices in first[key].items()}, finishes)
            if arrival is not None and total < best_time:
                best_time, best = total, TransitPath((arrival.ride,))

    for from_mode, arrivals in first.items():
        for to_mode, targets in board_stops.items():
            if mode == "mixed" and from_mode == to_mode:
                continue
            stations = station_links if from_mode == to_mode == "rail" else None
            # The best wait of any target run is an admissible pruning bound.
            # Each boarding pays the wait of the actual run it uses.
            options = _transfer_options(arrivals, walk, matched, minimum_waits[to_mode], best_time, targets, stations)

            def board(run, stop):
                transfer = _different_service(options, run, stop)
                return transfer.arrival.minutes + transfer.minutes + wait_for(run) if transfer else math.inf

            total, _, arrival = _best_finish(_ride_options(runs_by_mode[to_mode], board, finishes), finishes)
            if arrival is not None and total < best_time:
                transfer = _different_service(options, arrival.ride.run, arrival.ride.stops[0])
                best_time, best = total, TransitPath((transfer.arrival.ride, arrival.ride), transfer)
    return best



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
    if any(distance > BUS_SNAP_MAX_M for _, distance in nodes):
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


def _route_geometry(ride, network):
    if not network.section_shapes:
        return None
    coordinates = []
    for start, end in zip(ride.stops, ride.stops[1:]):
        part = network.section_shapes.get(_section_key(ride.run.route_id, start, end))
        if not part or len(part) < 2:
            return None
        coordinates.extend(part[1:] if coordinates and coordinates[-1] == part[0] else part)
    return coordinates or None


def _ride_feature(gis, ride, network, sequence):
    mode = network.mode
    points = [network.stops[stop] for stop in ride.stops]
    coordinates = _route_geometry(ride, network)
    if coordinates:
        length = sum(_great_circle(*a, *b) for a, b in zip(coordinates, coordinates[1:]))
        basis = "official_route_shape" if network.distance_basis == "bims_route_shape" else network.distance_basis
    else:
        road = _drive_alignment(gis, points) if mode == "bus" else None
        if road:
            coordinates, length = road
            basis = "road_network_alignment"
        else:
            coordinates = [[stop.lon, stop.lat] for stop in points]
            length = sum(_great_circle(a.lon, a.lat, b.lon, b.lat) for a, b in zip(points, points[1:]))
            basis = "station_sequence" if mode == "rail" else "stop_sequence"
    # The displayed geometry can be schematic or reconstructed. For distance
    # models retain the source distance used for timing separately.
    sections = slice(ride.first + 1, ride.last + 1)
    distances = ride.run.section_distances[sections]
    modeled_distance = sum(distances) if distances and all(distance is not None for distance in distances) else None
    timings = ride.run.section_timings[sections]
    timing_labels = list(dict.fromkeys(timing.label for timing in timings))
    timing_methods = list(dict.fromkeys(timing.basis for timing in timings)) or [network.timing_method]
    timing_basis = timing_methods[0] if len(timing_methods) == 1 else "mixed_section_timing"
    timing_label = " · ".join(timing_labels) if timing_labels else network.timing_basis
    source_ids = list(dict.fromkeys(timing.source_id for timing in timings if timing.source_id))
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coordinates},
        "properties": {"mode": mode, "stage": f"{mode}_ride", "role": f"{mode}_ride", "sequence": sequence,
                       "time_min": ride.minutes, "length_m": modeled_distance if modeled_distance is not None else length,
                       "distance_m": round(modeled_distance, 1) if modeled_distance is not None else None,
                       "distance_basis": network.distance_basis,
                       "route_id": ride.run.route_id, "route_name": ride.run.route_name, "geometry_basis": basis,
                       "timing_basis": timing_basis, "time_basis": timing_basis, "timing_label": timing_label,
                       "timing_source_ids": source_ids, "timing_methods": timing_methods,
                       "city": network.city, "stop_count": len(points)},
    }


def _render(gis, origin, destination, walk, networks, matched, path):
    from journey_service import line_feature, route_result, stop_feature

    segments, markers, legs = [], [], []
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

    previous = origin["node_id"]
    for index, ride in enumerate(path.rides):
        network = networks[ride.run.network]
        mode = network.mode
        board_id, exit_id = ride.stops[0], ride.stops[-1]
        board, exit = network.stops[board_id], network.stops[exit_id]
        if index and path.transfer.station_reference:
            arrival = path.transfer.arrival.ride
            alight = networks[arrival.run.network].stops[path.transfer.stop]
            sequence += 1
            segments.append({
                "type": "Feature",
                "geometry": {"type": "LineString", "coordinates": [[alight.lon, alight.lat], [board.lon, board.lat]]},
                "properties": {"mode": "walk", "stage": "station_transfer_walk", "sequence": sequence,
                               "time_min": path.transfer.minutes, "exposure": "indoor",
                               "geometry_basis": "station_transfer_reference"},
            })
        else:
            add_walk(previous, matched[board_id].node, "transfer_walk" if index else "walk_to_stop")
        sequence += 1
        wait_mode = "indoor_wait" if mode == "rail" else "outdoor_wait"
        wait = ride.run.board_wait
        marker = stop_feature(board.lon, board.lat, board.name, wait_mode, "wait", wait.minutes, sequence)
        marker["properties"].update({
            "route_name": ride.run.route_name, "stop_id": board_id.split(":", 1)[1],
            "ars_id" if mode == "bus" else "station_code": board.ars, "snap_m": round(matched[board_id].distance, 1), "boarding_role": "transfer" if index else "board",
            "wait_transport": mode, "wait_basis": wait.basis, "wait_label": wait.label,
            "headway_min": wait.headway_min, "headway_range_min": wait.headway_range_min,
            "headway_period": wait.headway_period, "wait_source_id": wait.source_id,
        })
        markers.append(marker)
        sequence += 1
        feature = _ride_feature(gis, ride, network, sequence)
        segments.append(feature)
        markers.append(stop_feature(exit.lon, exit.lat, exit.name, mode, "alight", sequence=sequence))
        props = feature["properties"]
        legs.append({key: props[key] for key in ("mode", "route_name", "route_id", "geometry_basis",
                                                "distance_m", "distance_basis", "timing_basis", "timing_label",
                                                "timing_source_ids", "timing_methods", "city", "stop_count")})
        legs[-1].update({
            "from": board.name, "to": exit.name, "time_min": round(ride.minutes, 3),
            "board_wait_min": round(wait.minutes, 3), "wait_basis": wait.basis, "wait_label": wait.label,
            "headway_min": wait.headway_min, "headway_range_min": wait.headway_range_min,
            "headway_period": wait.headway_period, "wait_source_id": wait.source_id,
        })
        previous = matched[exit_id].node
    add_walk(previous, destination["node_id"], "walk_from_stop")
    result = route_result("transit", segments, markers, transfers=len(path.rides) - 1)
    result["transit_legs"] = legs
    result["transit_modes"] = list(dict.fromkeys(ride.run.mode for ride in path.rides))
    return result


def _with_basis(route, networks, mode, available_modes, waits, bus_speed, mobility, operations):
    assumptions = [
        f"출발·도착 보행 각 {ACCESS_LIMIT_MIN:g}분, 다른 노선으로 환승 최대 1회·지상 환승 보행 {TRANSFER_LIMIT_MIN:g}분 이내입니다.",
        "보행망의 동일 접속점 간 지상 환승 이동은 0분으로 계산합니다.",
    ]
    sources = {}
    days = set()
    for network in networks:
        days.update(network.days)
        for source in network.sources:
            sources[source.get("id") or source["name"]] = source
        assumptions.extend(network.assumptions)
        if network.days and network.key == "seoul_bus":
            first, last = network.days[0], network.days[-1]
            assumptions.append(f"서울 버스 차내시간은 {first[:4]}년 {int(first[4:6])}월 {int(first[6:])}~{int(last[6:])}일의 평일 관측 평균입니다.")
    modes = {network.mode for network in networks}
    bus_legs = [leg for leg in route.get("transit_legs", ()) if leg["mode"] == "bus"]
    for leg in bus_legs:
        applied_ids = set(leg["timing_source_ids"])
        if leg["wait_source_id"]:
            applied_ids.add(leg["wait_source_id"])
        for source in operations.get(leg["city"], BusOperations({}, {}, ())).sources:
            if source.get("id") in applied_ids:
                sources[source["id"]] = source
    if any(segment["properties"].get("geometry_basis") == "station_transfer_reference"
           for segment in route["segments"]["features"]):
        assumptions.append("공식 환승 소요시간이 연결된 지하철 환승은 해당 시간을 실내 보행으로 반영합니다.")
    if "bus" in modes:
        assumptions.append(f"버스 정류장은 {BUS_SNAP_MAX_M:g}m 이내 보행망에 연결하고 승차 대기는 실외로 분류합니다.")
    if any(leg["wait_basis"] == "published_headway_half" for leg in bus_legs):
        assumptions.append("공개 배차간격의 절반을 기대 대기로 적용합니다. 범위로 제공된 간격은 양 끝값의 평균을 사용합니다.")
    if any(leg["wait_basis"] != "published_headway_half" for leg in bus_legs):
        assumptions.append(f"설정 대기를 사용하는 버스 노선은 승차당 {waits['bus']:g}분을 적용합니다.")
    if "rail" in modes:
        assumptions.append(f"지하철 승차당 실내 대기는 {waits['rail']:g}분입니다. 역은 {RAIL_SNAP_MAX_M:g}m 이내 보행망에 연결합니다.")
    bus_timing_methods = {method for leg in bus_legs for method in leg["timing_methods"]}
    if "segment_distance_model" in bus_timing_methods:
        assumptions.append(f"별도 운행시간 자료가 없는 구간은 운행거리와 설정 평균속도 {bus_speed:g}km/h로 추정합니다.")
    if "published_route_time_allocation" in bus_timing_methods:
        assumptions.append("공개 노선 전체 운행시간을 구간 운행거리 비율로 배분해 차내시간을 추정합니다.")
    if "published_first_last_time_difference" in bus_timing_methods:
        assumptions.append("첫·막차 시각표가 연결되는 구간은 공표 시각의 양의 차이를 적용합니다.")
    uses_distance_model = bool(bus_timing_methods & {"segment_distance_model", "published_route_time_allocation"})
    if mobility == "wheelchair":
        assumptions.append("휠체어 여정은 차량 및 역사 내 승하차 편의시설을 이용할 수 있는 조건으로 계산합니다.")
    basis = "seoul_bus_weekday_observations" if {network.key for network in networks} == {"seoul_bus"} else (
        "modeled_transit_network" if uses_distance_model else "observed_transit_network"
    )
    route.update(
        sources=list(sources.values()), assumptions=list(dict.fromkeys(assumptions)),
        observation_days=sorted(days), transit_basis=basis, requested_transit_mode=mode,
        available_transit_modes=available_modes,
    )
    return route


def compare_transit(gis, origin, destination, walk_graph, settings):
    """Search direct and one-transfer bus, rail, and mixed-mode journeys."""
    from journey_service import route_result

    mode = settings.get("journey_transit_mode", "combined")
    networks, matched = _local_networks(gis)
    available_modes = sorted({network.mode for network in networks})
    chosen = tuple(network for network in networks if mode in ("combined", "mixed", network.mode))
    required = {"bus", "rail"} if mode == "mixed" else {mode} if mode in ("bus", "rail") else set()
    if not chosen or not required.issubset(available_modes):
        label = {"rail": "지하철", "bus": "버스", "mixed": "버스·지하철 환승"}.get(mode, "대중교통")
        route = route_result("transit", status="unavailable", reason=f"분석 영역에 연결되는 {label} 노선 자료가 부족합니다.")
        route.update(requested_transit_mode=mode, available_transit_modes=available_modes)
        return route
    waits = {"bus": float(settings.get("transit_wait_min", 7.0)),
             "rail": float(settings.get("rail_wait_min", 5.0))}
    bus_speed = float(settings.get("regional_bus_speed_kmh", 18.0))
    minutes_per_meter = 60 / (bus_speed * 1000)
    policy = settings.get("bus_wait_policy", "published_headway")
    period = settings.get("bus_headway_period", "weekday_offpeak")
    operations = {network.city: _bus_operations(network.city) for network in chosen if network.mode == "bus"}
    empty = BusOperations({}, {}, ())
    runs = tuple(run for network in chosen for run in _prepare_runs(
        network, operations.get(network.city, empty) if network.mode == "bus" else empty,
        waits, policy, minutes_per_meter, period))
    access = nx.single_source_dijkstra_path_length(walk_graph, origin["node_id"], cutoff=ACCESS_LIMIT_MIN, weight="time_min")
    egress = nx.single_source_dijkstra_path_length(walk_graph.reverse(copy=False), destination["node_id"],
                                                  cutoff=ACCESS_LIMIT_MIN, weight="time_min")
    station_links = defaultdict(dict)
    for network in chosen:
        for start, end, minutes in network.transfers:
            if start in matched and end in matched:
                station_links[start][end] = minutes
    path = _choose_path(walk_graph, matched, runs, access, egress, waits, mode, station_links)
    if not path.rides:
        route = route_result("transit", status="unreachable", reason="보행·환승 한도 내에서 도달하는 대중교통 경로가 없습니다.")
        return _with_basis(route, chosen, mode, available_modes, waits, bus_speed, settings.get("mobility"), operations)
    used = {ride.run.network for ride in path.rides}
    selected = {network.key: network for network in chosen if network.key in used}
    route = _render(gis, origin, destination, walk_graph, selected, matched, path)
    return _with_basis(route, selected.values(), mode, available_modes, waits, bus_speed, settings.get("mobility"), operations)
