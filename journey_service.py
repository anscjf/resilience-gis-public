"""Compare door-side walking, road travel and waiting on the saved GIS networks."""
from __future__ import annotations

from heapq import heappop, heappush
from itertools import count
from math import inf, isfinite

import networkx as nx
from shapely.geometry import shape

from climate_accessibility import DEFAULT_SETTINGS, TOBLER_SOURCE, build_time_graph
from urban_support_data import get_support_layers


CURB_WALK_LIMIT_M = 300
HUB_CURB_WALK_LIMIT_M = 120
FACILITY_SNAP_LIMIT_M = 200
LOCAL_ROADS = {"living_street", "residential", "service", "tertiary", "unclassified"}
WELFARE_TERMS = ("복지관", "복지센터", "복지회관", "복지시설", "경로당", "주간보호", "노인정")
ROUTE_NAMES = {"transit": "기존 대중교통", "drt": "DRT 단독", "hub_drt": "Hub·DRT 연계"}
RIDE_MODES = {"drt", "bus", "rail"}
WAIT_MODES = {"outdoor_wait", "indoor_wait"}


def _fc(features=()):
    return {"type": "FeatureCollection", "features": list(features)}


def line_feature(graph, path, mode, stage, time_min, length_m, sequence=None):
    coordinates = [[graph.nodes[node]["lon"], graph.nodes[node]["lat"]] for node in path]
    if len(coordinates) == 1:
        coordinates.append(coordinates[0].copy())
    properties = {"mode": mode, "stage": stage, "time_min": time_min, "length_m": length_m}
    if sequence is not None:
        properties["sequence"] = sequence
    return {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coordinates},
            "properties": properties}


def stop_feature(lon, lat, name, mode, stage, time_min=0, sequence=None):
    properties = {"name": name, "mode": mode, "stage": stage, "role": stage, "time_min": time_min}
    if mode in WAIT_MODES:
        properties["wait_type"] = "outdoor" if mode == "outdoor_wait" else "indoor"
    if sequence is not None:
        properties["sequence"] = sequence
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": properties}


def route_result(mode, segments=(), stops=(), *, status="ok", reason=None, hub_id=None, transfers=0):
    segments, stops = list(segments), list(stops)
    timed = [feature["properties"] for feature in segments]
    timed.extend(feature["properties"] for feature in stops if feature["properties"]["mode"] in WAIT_MODES)
    timed.sort(key=lambda props: props.get("sequence", inf))
    walk = [props for props in timed if props["mode"] == "walk"]
    rides = [props for props in timed if props["mode"] in RIDE_MODES]

    def total(parts, field):
        return sum(part.get(field, 0) for part in parts)

    walk_min = total(walk, "time_min")
    ride_min = total(rides, "time_min")
    outdoor_walk_min = total((part for part in walk if part.get("exposure") != "indoor"), "time_min")
    outdoor_wait = total((p for p in timed if p["mode"] == "outdoor_wait"), "time_min")
    indoor_wait = total((p for p in timed if p["mode"] == "indoor_wait"), "time_min")
    metrics = {
        "total_min": walk_min + ride_min + outdoor_wait + indoor_wait,
        "walk_min": walk_min, "in_vehicle_min": ride_min,
        "wait_min": outdoor_wait + indoor_wait, "outdoor_wait_min": outdoor_wait,
        "indoor_wait_min": indoor_wait, "outdoor_min": outdoor_walk_min + outdoor_wait,
        "walk_m": total(walk, "length_m"), "ride_m": total(rides, "length_m"),
        "transfers": transfers,
    }
    return {"id": mode, "name": ROUTE_NAMES[mode], "status": status, "reason": reason,
            "reachable": status == "ok", "hub_id": hub_id,
            "metrics": {key: round(value, 3) if status == "ok" else None for key, value in metrics.items()},
            "segments": _fc(segments), "stops": _fc(stops),
            "steps": [{**props, "time_min": round(props["time_min"], 3)}
                      for props in timed if props["time_min"] > 0]}


def _place(record, *, kind=None):
    fields = ("id", "name", "lat", "lon", "node_id", "adm_name", "facility_lon", "facility_lat",
              "access_note", "source", "street_name")
    place = {key: record[key] for key in fields if key in record}
    place["name"] = place["name"].removesuffix(" 접근 예시")
    place["snap_m"] = record.get("snap_m", 0)
    if kind:
        place.update(kind=kind, type=kind)
    return place


def _facility_kind(kind, name):
    if kind in ("hospital", "clinic"):
        return kind
    if kind in ("social_facility", "welfare") or any(term in name for term in WELFARE_TERMS):
        return "welfare"
    return None


def _destinations(gis):
    bootstrap = gis.bootstrap()
    result = []
    for record in bootstrap.get("destinations", []):
        kind = _facility_kind(record.get("type"), record.get("name", ""))
        if kind and record["node_id"] in gis.walk and record.get("snap_m", 0) <= FACILITY_SNAP_LIMIT_M:
            result.append(_place(record, kind=kind))
    known = {(d["name"], d["node_id"]) for d in result}
    known_ids = {d["id"] for d in result}
    # Keep observed points/representative building points even when the regional
    # bootstrap only has a short list of example destinations.
    layers = bootstrap.get("layers", {})
    for layer in ("landmarklabels", "buildings"):
        for feature in layers.get(layer, {}).get("features", []):
            properties = feature.get("properties", {})
            name, geometry = properties.get("name"), feature.get("geometry")
            if not name or not geometry:
                continue
            kind = _facility_kind(properties.get("kind", properties.get("building")), name)
            if not kind:
                continue
            osm_id = properties.get("osm_id", properties.get("osm_way_id"))
            if not osm_id:
                continue
            facility_id = "osm_facility_" + str(osm_id)
            if facility_id in known_ids:
                continue
            point = shape(geometry).representative_point()
            if point.is_empty:
                continue
            node, distance = gis._snap(point.x, point.y)
            if distance > FACILITY_SNAP_LIMIT_M or (name, node) in known:
                continue
            road_point = gis.walk.nodes[node]
            result.append(_place({
                "id": facility_id, "name": name, "lat": road_point["lat"], "lon": road_point["lon"],
                "node_id": node, "facility_lat": point.y, "facility_lon": point.x, "snap_m": round(distance, 1),
                "source": "OpenStreetMap", "access_note": "시설 대표좌표에서 가까운 실제 보행망 접속점",
            }, kind=kind))
            known.add((name, node))
            known_ids.add(facility_id)
    return result


def _road_length(attrs):
    length = attrs.get("length_m")
    if (length is None or not isfinite(length) or length <= 0
            or any(attrs.get(key) in {"no", "private"} for key in ("access", "motor_vehicle", "vehicle"))):
        return None
    return length


def _curb_nodes(drive, walk):
    eligible = set()
    for start, end, attrs in drive.edges(data=True):
        if (_road_length(attrs) is not None and attrs.get("highway") in LOCAL_ROADS
                and not attrs.get("barrier") and attrs.get("service") not in {"driveway", "parking_aisle"}):
            eligible.update((start, end))
    return eligible.intersection(walk)


def _curb_paths(walk, node, eligible, limit_m):
    distances, paths = nx.single_source_dijkstra(walk, node, cutoff=limit_m, weight="length_m")
    return {curb: (paths[curb], sum(walk[u][v]["time_min"] for u, v in zip(paths[curb], paths[curb][1:])), distance)
            for curb, distance in distances.items() if curb in eligible}


def _road_times(drive, exits, pickups, metres_per_min):
    """Reverse Dijkstra using destination-side walk costs as initial labels.

    Retain the two best distinct alighting curbs at each node. Only one can be
    the pickup node itself, so this allows a positive-length ride even when
    boarding and alighting could otherwise occur at the same shared curb.
    """
    queue, serial = [], count()
    labels, boarding = {}, {}
    for node, data in exits.items():
        heappush(queue, (data[1], next(serial), node, node, None))
    pending = set(pickups)
    while queue and pending:
        cost, _, node, alight, next_node = heappop(queue)
        at_node = labels.setdefault(node, {})
        if len(at_node) >= 2 or alight in at_node:
            continue
        at_node[alight] = (cost, next_node)
        if node in pending and node != alight:
            pending.remove(node)
            boarding[node] = (cost, alight)
        for upstream, attrs in drive.pred[node].items():
            length = _road_length(attrs)
            if length is not None:
                heappush(queue, (cost + length / metres_per_min, next(serial), upstream, alight, node))
    return boarding, labels


def _walk_feature(walk, leg, stage, sequence):
    path, minutes, length = leg
    return line_feature(walk, path, "walk", stage, minutes, length, sequence)


def _stop(graph, node, name, mode, stage, minutes=0, sequence=None):
    point = graph.nodes[node]
    return stop_feature(point["lon"], point["lat"], name, mode, stage, minutes, sequence)


def _vehicle_route(mode, drive, walk, approaches, exits, boarding, labels, speed, wait, hub_open):
    if not approaches:
        return route_result(mode, status="unreachable", reason="보행망으로 연결되는 승차 지점을 찾지 못했습니다.")
    options = []
    for first_leg, hub, curb_legs in approaches:
        for pickup, leg in curb_legs.items():
            if pickup in boarding:
                cost = leg[1] + boarding[pickup][0] + (first_leg[1] if first_leg is not None else 0)
                options.append((cost, hub["id"] if hub else "", str(pickup), pickup, leg, first_leg, hub))
    if not options:
        return route_result(mode, status="unreachable",
                            reason="승차 지점에서 시설 인근까지 실제 차량 구간을 만들 수 없습니다.")
    _, hub_id, _, pickup, pickup_walk, first_leg, hub = min(options, key=lambda item: item[:3])
    _, alight = boarding[pickup]
    ride_path = [pickup]
    while ride_path[-1] != alight:
        ride_path.append(labels[ride_path[-1]][alight][1])
    ride_length = sum(drive[u][v]["length_m"] for u, v in zip(ride_path, ride_path[1:]))
    segments = []
    stops = []
    if hub:
        segments.append(_walk_feature(walk, first_leg, "walk_to_hub", 1))
        stops.append(_stop(walk, hub["node_id"], hub["name"], "walk", "hub", sequence=2))
    if hub and hub_open:
        stops.append(_stop(walk, hub["node_id"], hub["name"], "indoor_wait", "wait", wait, 3))
    segments.append(_walk_feature(walk, pickup_walk, "walk_to_pickup", 4))
    if not hub or not hub_open:
        stops.append(_stop(walk, pickup, "DRT 승차 지점", "outdoor_wait", "wait", wait, 5))
    stops.append(_stop(drive, pickup, "DRT 승차 지점", "drt", "pickup", sequence=6))
    segments.append(line_feature(drive, ride_path, "drt", "ride_drt", ride_length / speed, ride_length, 7))
    stops.append(_stop(drive, alight, "DRT 하차 지점", "drt", "dropoff", sequence=8))
    exit_path, exit_min, exit_length = exits[alight]
    segments.append(_walk_feature(walk, (exit_path[::-1], exit_min, exit_length), "walk_to_destination", 9))
    return route_result(mode, segments, stops, hub_id=hub_id or None)


def _drt_routes(gis, origin, destination, hubs, walk, settings):
    drive = gis.drive if gis.drive.is_directed() else gis.drive.to_directed(as_view=True)
    curb = _curb_nodes(drive, walk)
    exits = _curb_paths(walk.reverse(copy=False), destination["node_id"], curb, CURB_WALK_LIMIT_M)
    if not exits:
        reason = "시설 인근 보행망에서 DRT 하차 지점과 연결되지 않습니다."
        return [route_result("drt", status="unreachable", reason=reason),
                route_result("hub_drt", status="unreachable", reason=reason) if hubs
                else route_result("hub_drt", status="unavailable", reason="연계에 사용할 거점을 먼저 선택하세요.")]
    starts = _curb_paths(walk, origin["node_id"], curb, CURB_WALK_LIMIT_M)
    hub_approaches = []
    if hubs:
        previous, times = nx.dijkstra_predecessor_and_distance(walk, origin["node_id"], weight="time_min")
        for hub in hubs:
            node = hub["node_id"]
            if node not in times:
                continue
            path = [node]
            while previous[path[-1]]:
                path.append(previous[path[-1]][0])
            path.reverse()
            length = sum(walk[u][v]["length_m"] for u, v in zip(path, path[1:]))
            curb_legs = _curb_paths(walk, node, curb, HUB_CURB_WALK_LIMIT_M)
            if curb_legs:
                hub_approaches.append(((path, times[node], length), hub, curb_legs))
    speed = settings["drt_speed_kmh"] * 1000 / 60
    pickup_nodes = set(starts)
    for _, _, legs in hub_approaches:
        pickup_nodes.update(legs)
    boarding, labels = _road_times(drive, exits, pickup_nodes, speed)
    direct = _vehicle_route("drt", drive, walk, [(None, None, starts)] if starts else [],
                            exits, boarding, labels, speed, settings["drt_wait_min"], False)
    hub_route = (_vehicle_route("hub_drt", drive, walk, hub_approaches, exits, boarding, labels, speed,
                                settings["hub_drt_wait_min"], settings["hub_open"]) if hubs
                 else route_result("hub_drt", status="unavailable", reason="연계에 사용할 거점을 먼저 선택하세요."))
    return [direct, hub_route]


def _walking_graph(gis, bootstrap, area_id, settings):
    support = get_support_layers(area_id, bootstrap)
    aspects = support["layers"].get("terrain_aspect", {}).get("features", [])
    base = gis.walk
    if aspects:
        base = base.copy()
        for feature in aspects:
            props = feature.get("properties", {})
            node = props.get("node_id")
            if node not in base:
                try:
                    node = int(node)
                except (ValueError, TypeError):
                    continue
            if node in base:
                base.nodes[node]["terrain_aspect_deg"] = props.get("aspect_deg", props.get("terrain_aspect_deg"))
    climate = {key: settings[key] for key in DEFAULT_SETTINGS if key in settings}
    return build_time_graph(base, condition=settings["condition"], mobility=settings["mobility"], settings=climate)


class JourneyService:
    def options(self, gis, area_id):
        from journey_transit import available_transit_modes

        context = gis.get_candidate_context()
        return {"area_id": area_id, "available_transit_modes": available_transit_modes(gis),
                "origins": [_place(origin, kind="origin") for origin in context["demand_points"]],
                "destinations": _destinations(gis),
                "hubs": [_place(hub, kind="hub") for hub in context["candidates"]]}

    def compare(self, gis, payload):
        from journey_transit import compare_transit

        settings = {**DEFAULT_SETTINGS, "area_id": "dongjak", "condition": "normal", "mobility": "standard",
                    "ice_restriction": "north_facing_steep",
                    "drt_wait_min": 8, "hub_drt_wait_min": 8, "hub_open": True,
                    "drt_speed_kmh": 18, "journey_transit_mode": "combined", "bus_wait_policy": "published_headway",
                    "bus_headway_period": "weekday_offpeak", "transit_wait_min": 7,
                    "rail_wait_min": 5, "regional_bus_speed_kmh": 18, **payload}
        area_id = settings["area_id"]
        options = self.options(gis, area_id)
        origin = next((p for p in options["origins"] if p["id"] == settings["origin_id"]), None)
        destination = next((p for p in options["destinations"] if p["id"] == settings["destination_id"]), None)
        if origin is None or destination is None:
            raise ValueError("현재 영역에서 확인할 수 있는 출발 표본과 목적지를 선택하세요.")
        available = {p["id"]: p for p in options["hubs"]}
        hub_ids = list(dict.fromkeys(settings.get("hub_ids", [])))
        if any(hub_id not in available for hub_id in hub_ids):
            raise ValueError("현재 영역에 없는 거점이 포함되어 있습니다.")
        bootstrap = gis.bootstrap()
        walk, quality = _walking_graph(gis, bootstrap, area_id, settings)
        routes = [compare_transit(gis, origin, destination, walk, settings),
                  *_drt_routes(gis, origin, destination, [available[hub_id] for hub_id in hub_ids], walk, settings)]
        assumptions = [
            "전체 이동시간은 보행·차내·실내외 대기의 합이며, 실외 노출시간은 실외 보행과 실외 대기의 합입니다.",
            "목적지는 시설 대표좌표와 가까운 보행망 접속점입니다. 시설 내부 이동시간은 제외합니다.",
            f"DRT 승·하차 지점은 실제 보행망과 생활도로가 접하는 노드에서 탐색합니다. 출발·도착 접속 보행 {CURB_WALK_LIMIT_M}m, 거점에서 승차 지점까지 {HUB_CURB_WALK_LIMIT_M}m 이내입니다.",
            f"DRT 차내시간은 일방통행을 반영한 차량망의 거리와 설정 속도 {settings['drt_speed_kmh']:g}km/h로 계산합니다. 두 DRT 대안의 대기시간은 설정값입니다.",
            "DRT 단독은 실외에서 대기합니다. Hub·DRT는 거점 개방 시 실내에서 대기한 뒤 승차 지점으로 이동합니다.",
            "정차 공간, 시설 출입구, 휠체어 탑승 장비와 거점의 운영 여건은 현장 확인이 필요합니다.",
        ]
        sources = [
            {"name": "실제 보행·차량망 및 시설 대표위치", "publisher": "OpenStreetMap contributors",
             "url": "https://www.openstreetmap.org/copyright"},
            {"name": "표고·지형경사", "publisher": "Mapzen Terrain Tiles / USGS",
             "url": "https://registry.opendata.aws/terrain-tiles/"},
            {"name": TOBLER_SOURCE["title"], "publisher": TOBLER_SOURCE["author"], "year": TOBLER_SOURCE["year"],
             "url": TOBLER_SOURCE["url"]},
        ]
        assumptions.extend(routes[0].get("assumptions", []))
        sources.extend(routes[0].get("sources", []))
        return {"area_id": area_id, "origin": origin, "destination": destination, "condition": settings["condition"],
                "mobility": settings["mobility"], "settings": settings, "routes": routes,
                "walk_graph_quality": quality, "assumptions": assumptions, "sources": sources}
