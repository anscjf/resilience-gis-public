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


class Run(NamedTuple):
    route_id: str
    route_name: str
    stop_ids: tuple
    minutes: tuple
    mode: str = "bus"
    network: str = "seoul_bus"
    stop_roles: tuple = ()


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
                          transfers, method)


def _match_network(gis, network, bounds):
    west, south, east, north = bounds
    maximum = RAIL_SNAP_MAX_M if network.mode == "rail" else BUS_SNAP_MAX_M
    matched = {}
    for key, stop in network.stops.items():
        if west <= stop.lon <= east and south <= stop.lat <= north:
            node, distance = gis._snap(stop.lon, stop.lat)
            if distance <= maximum:
                matched[key] = Snap(node, distance)
    runs = tuple(run for run in network.runs if sum(stop in matched for stop in run.stop_ids) >= 2)
    served = {stop for run in runs for stop in run.stop_ids}
    if not served:
        return None
    return network._replace(stops={stop: network.stops[stop] for stop in served}, runs=runs), {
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
    first = {}
    finishes = {stop: egress[snap.node] for stop, snap in matched.items() if snap.node in egress}
    if not finishes:
        return TransitPath()
    best_time, best = math.inf, TransitPath()
    for key, stops in board_stops.items():
        boards = {stop: access[matched[stop].node] + waits[key]
                  for stop in sorted(stops) if matched[stop].node in access}
        labels = _ride_options(runs_by_mode[key], boards, matched, distinct_services=True)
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
            wait = waits[to_mode]
            options = _transfer_options(arrivals, walk, matched, wait, best_time, targets, stations)

            def board(run, stop):
                transfer = _different_service(options, run, stop)
                return transfer.arrival.minutes + transfer.minutes + wait if transfer else math.inf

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


def _ride_feature(gis, ride, network, sequence):
    mode = network.mode
    points = [network.stops[stop] for stop in ride.stops]
    road = _drive_alignment(gis, points) if mode == "bus" else None
    if road:
        coordinates, length = road
        basis = "road_network_alignment"
    else:
        coordinates = [[stop.lon, stop.lat] for stop in points]
        length = sum(_great_circle(a.lon, a.lat, b.lon, b.lat) for a, b in zip(points, points[1:]))
        basis = "station_sequence" if mode == "rail" else "stop_sequence"
    timing_basis = network.timing_method
    return {
        "type": "Feature",
        "geometry": {"type": "LineString", "coordinates": coordinates},
        "properties": {"mode": mode, "stage": f"{mode}_ride", "role": f"{mode}_ride", "sequence": sequence,
                       "time_min": ride.minutes, "length_m": length, "route_id": ride.run.route_id,
                       "route_name": ride.run.route_name, "geometry_basis": basis,
                       "timing_basis": timing_basis, "time_basis": timing_basis, "timing_label": network.timing_basis, "city": network.city, "stop_count": len(points)},
    }



def _render(gis, origin, destination, walk, networks, matched, path, waits):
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
        marker = stop_feature(board.lon, board.lat, board.name, wait_mode, "wait", waits[mode], sequence)
        marker["properties"].update({
            "route_name": ride.run.route_name, "stop_id": board_id.split(":", 1)[1],
            "ars_id" if mode == "bus" else "station_code": board.ars, "snap_m": round(matched[board_id].distance, 1), "boarding_role": "transfer" if index else "board",
            "wait_transport": mode,
        })
        markers.append(marker)
        sequence += 1
        feature = _ride_feature(gis, ride, network, sequence)
        segments.append(feature)
        markers.append(stop_feature(exit.lon, exit.lat, exit.name, mode, "alight", sequence=sequence))
        props = feature["properties"]
        legs.append({key: props[key] for key in ("mode", "route_name", "route_id", "geometry_basis",
                                                "timing_basis", "timing_label", "city", "stop_count")})
        legs[-1].update({"from": board.name, "to": exit.name, "time_min": round(ride.minutes, 3)})
        previous = matched[exit_id].node
    add_walk(previous, destination["node_id"], "walk_from_stop")
    result = route_result("transit", segments, markers, transfers=len(path.rides) - 1)
    result["transit_legs"] = legs
    result["transit_modes"] = list(dict.fromkeys(ride.run.mode for ride in path.rides))
    return result


def _with_basis(route, networks, mode, available_modes, waits, bus_speed, mobility):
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
    if any(segment["properties"].get("geometry_basis") == "station_transfer_reference"
           for segment in route["segments"]["features"]):
        assumptions.append("공식 환승 소요시간이 연결된 지하철 환승은 해당 시간을 실내 보행으로 반영합니다.")
    if "bus" in modes:
        assumptions.append(f"버스 승차당 실외 대기는 {waits['bus']:g}분입니다. 정류장은 {BUS_SNAP_MAX_M:g}m 이내 보행망에 연결합니다.")
    if "rail" in modes:
        assumptions.append(f"지하철 승차당 실내 대기는 {waits['rail']:g}분입니다. 역은 {RAIL_SNAP_MAX_M:g}m 이내 보행망에 연결합니다.")
    if any(network.segment_unit == "m" for network in networks):
        assumptions.append(f"버스 차내시간에 구간거리를 사용하는 경우 설정 평균속도 {bus_speed:g}km/h로 추정합니다.")
    if mobility == "wheelchair":
        assumptions.append("휠체어 여정은 차량 및 역사 내 승하차 편의시설을 이용할 수 있는 조건으로 계산합니다.")
    basis = "seoul_bus_weekday_observations" if {network.key for network in networks} == {"seoul_bus"} else (
        "modeled_transit_network" if any(network.segment_unit == "m" for network in networks) else "observed_transit_network"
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
    runs = tuple(run._replace(minutes=tuple(value * minutes_per_meter for value in run.minutes))
                 if network.segment_unit == "m" else run for network in chosen for run in network.runs)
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
        return _with_basis(route, chosen, mode, available_modes, waits, bus_speed, settings.get("mobility"))
    used = {ride.run.network for ride in path.rides}
    selected = {network.key: network for network in chosen if network.key in used}
    route = _render(gis, origin, destination, walk_graph, selected, matched, path, waits)
    return _with_basis(route, selected.values(), mode, available_modes, waits, bus_speed, settings.get("mobility"))
