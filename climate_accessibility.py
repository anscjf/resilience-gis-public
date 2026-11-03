"""Directed, elevation-aware travel-time scenarios on an observed walking graph.

Walking uses Tobler (1993), V=6*exp(-3.5*abs(dh/dx+0.05)) km/h. The
dimensionless, signed grade is never the graph's existing absolute slope_deg.
Wheelchair travel instead uses an explicit constant-speed scenario and access
filters; Tobler's walking function is not a wheelchair performance model.

No weather, shade, icing, individual capability, population, or vacant-property
observations are inferred. Outputs describe graph/sample scenarios, not safety
certification or the number of residents who can actually travel.
"""

from __future__ import annotations

from collections import Counter
import math
from typing import Any, Hashable, Iterable, Mapping

import networkx as nx


TOBLER_SOURCE = {
    "author": "Tobler, Waldo",
    "year": 1993,
    "title": "Three Presentations on Geographical Analysis and Modeling",
    "publication": "NCGIA Technical Report 93-1, February 1993",
    "url": "https://escholarship.org/content/qt05r820mz/qt05r820mz.pdf",
    "location": "Non-Isotropic Geographic Modeling, Figure II; accompanying text PDF page 4",
}

DEFAULT_SETTINGS = {
    "heat_speed_factor": 0.8,
    "ice_speed_factor": 1.0,
    "slow_speed_factor": 0.6,
    "wheelchair_speed_mps": 0.85,
    "wheelchair_max_slope_deg": None,
    "ice_restriction": "none",
    "ice_slope_threshold_deg": 10.0,
    "ice_north_halfwidth_deg": 45.0,
    "ice_missing_aspect_policy": "retain",
    "max_abs_grade": None,
}


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _settings(settings: Mapping[str, Any] | None) -> dict[str, Any]:
    result = dict(DEFAULT_SETTINGS)
    if settings:
        unknown = set(settings) - set(result)
        if unknown:
            raise ValueError("Unknown climate settings: " + ", ".join(sorted(unknown)))
        result.update(settings)
    for key in ("heat_speed_factor", "ice_speed_factor", "slow_speed_factor"):
        v = _number(result[key])
        if v is None or not 0 < v <= 1:
            raise ValueError(f"{key} must be in (0, 1].")
        result[key] = v
    v = _number(result["wheelchair_speed_mps"])
    if v is None or not 0 < v <= 5:
        raise ValueError("wheelchair_speed_mps must be in (0, 5].")
    result["wheelchair_speed_mps"] = v
    for key in ("wheelchair_max_slope_deg", "ice_slope_threshold_deg"):
        if result[key] is None and key == "wheelchair_max_slope_deg":
            continue
        v = _number(result[key])
        if v is None or not 0 < v < 90:
            raise ValueError(f"{key} must be in (0, 90) degrees.")
        result[key] = v
    width = _number(result["ice_north_halfwidth_deg"])
    if width is None or not 0 <= width <= 180:
        raise ValueError("ice_north_halfwidth_deg must be between 0 and 180.")
    result["ice_north_halfwidth_deg"] = width
    if result["ice_restriction"] not in ("none", "steep", "north_facing_steep"):
        raise ValueError("ice_restriction must be none, steep, or north_facing_steep.")
    if result["ice_missing_aspect_policy"] not in ("retain", "exclude"):
        raise ValueError("ice_missing_aspect_policy must be retain or exclude.")
    if result["max_abs_grade"] is not None:
        v = _number(result["max_abs_grade"])
        if v is None or v <= 0:
            raise ValueError("max_abs_grade must be positive or None.")
        result["max_abs_grade"] = v
    return result


def tobler_speed_kmh(signed_grade: float) -> float:
    """Speed from signed dh/dx, not slope degrees or percent slope."""
    grade = _number(signed_grade)
    if grade is None:
        raise ValueError("signed_grade must be finite.")
    return 6.0 * math.exp(-3.5 * abs(grade + 0.05))


def _elevation(node: Mapping[str, Any]) -> float | None:
    # An explicit missing canonical field must not silently fall back to a
    # different vertical datum. Aliases are only for graphs lacking that field.
    for key in ("elevation_m", "ele", "elevation", "z"):
        if key in node:
            return _number(node[key])
    return None


def _aspect(edge: Mapping[str, Any], start: Mapping[str, Any], end: Mapping[str, Any]) -> float | None:
    """Terrain aspect only: no substitution of the road's compass bearing."""
    for key in ("terrain_aspect_deg", "aspect_deg"):
        if key in edge:
            value = _number(edge[key])
            return value % 360 if value is not None and 0 <= value <= 360 else None
    angles = []
    for node in (start, end):
        value = _number(node.get("terrain_aspect_deg", node.get("aspect_deg")))
        if value is None or not 0 <= value <= 360:
            return None
        angles.append(math.radians(value))
    x = sum(math.cos(v) for v in angles)
    y = sum(math.sin(v) for v in angles)
    if math.hypot(x, y) < 1e-9:
        return None
    return math.degrees(math.atan2(y, x)) % 360


def _is_stairs(edge: Mapping[str, Any]) -> bool:
    flag = edge.get("stairs")
    return flag is True or flag == 1 or str(flag).lower() in ("true", "yes") or edge.get("highway") == "steps"


def _edge_records(graph: nx.Graph):
    if graph.is_multigraph():
        yield from graph.edges(keys=True, data=True)
    else:
        for u, v, data in graph.edges(data=True):
            yield u, v, None, data


def build_time_graph(
    walk_graph: nx.Graph,
    *,
    condition: str = "normal",
    mobility: str = "standard",
    settings: Mapping[str, Any] | None = None,
) -> tuple[nx.DiGraph, dict[str, Any]]:
    """Build directed edges weighted in minutes; never mutate the input graph.

    Undirected input edges get independently evaluated forward/reverse arcs.
    Directed input preserves its directions. Missing elevation/length excludes
    an arc; it is never filled with zero slope. Supplied terrain aspect must be
    clockwise degrees from north. An optional ice restriction is an experimental
    scenario rule, not a measurement of ice or a statutory road prohibition.
    """
    if condition not in ("normal", "heat", "ice"):
        raise ValueError("condition must be normal, heat, or ice.")
    if mobility not in ("standard", "slow", "wheelchair"):
        raise ValueError("mobility must be standard, slow, or wheelchair.")
    config = _settings(settings)
    result = nx.DiGraph()
    result.graph.update(walk_graph.graph)
    result.graph.update(weight_unit="minutes", condition=condition, mobility=mobility)
    # Reuse read-only scalar node attributes through a fresh attribute dict.
    result.add_nodes_from((node_id, dict(data)) for node_id, data in walk_graph.nodes(data=True))
    quality = Counter()
    quality["input_nodes"] = walk_graph.number_of_nodes()
    quality["input_edges"] = walk_graph.number_of_edges()
    quality["nodes_missing_elevation"] = sum(_elevation(d) is None for _, d in walk_graph.nodes(data=True))
    excluded = Counter()
    for u, v, key, edge in _edge_records(walk_graph):
        directions = [(u, v)] if walk_graph.is_directed() or u == v else [(u, v), (v, u)]
        for start_id, end_id in directions:
            quality["arcs_considered"] += 1
            start, end = walk_graph.nodes[start_id], walk_graph.nodes[end_id]
            length = _number(edge.get("length_m"))
            if length is None or length <= 0:
                excluded["invalid_length"] += 1
                continue
            z0, z1 = _elevation(start), _elevation(end)
            if z0 is None or z1 is None:
                excluded["missing_elevation"] += 1
                continue
            grade = (z1 - z0) / length
            if not math.isfinite(grade):
                excluded["nonfinite_grade"] += 1
                continue
            angle = math.degrees(math.atan(abs(grade)))
            if abs(grade) > 1:
                quality["arcs_grade_over_1"] += 1
            if config["max_abs_grade"] is not None and abs(grade) > config["max_abs_grade"]:
                excluded["user_grade_quality_limit"] += 1
                continue
            if mobility == "wheelchair":
                if _is_stairs(edge):
                    excluded["wheelchair_stairs"] += 1
                    continue
                if config["wheelchair_max_slope_deg"] is not None and angle >= config["wheelchair_max_slope_deg"]:
                    excluded["wheelchair_user_slope_limit"] += 1
                    continue
            aspect = _aspect(edge, start, end)
            if aspect is None:
                quality["arcs_missing_terrain_aspect"] += 1
            ice_proxy = False
            if condition == "ice" and config["ice_restriction"] != "none" and angle >= config["ice_slope_threshold_deg"]:
                quality["ice_steep_arcs"] += 1
                if config["ice_restriction"] == "steep":
                    ice_proxy = True
                elif aspect is None:
                    quality["ice_steep_arcs_missing_aspect"] += 1
                    if config["ice_missing_aspect_policy"] == "exclude":
                        excluded["ice_missing_aspect"] += 1
                        continue
                else:
                    ice_proxy = min(aspect, 360 - aspect) <= config["ice_north_halfwidth_deg"]
                if ice_proxy:
                    excluded["ice_scenario_rule"] += 1
                    continue
            if mobility == "wheelchair":
                speed_mps = config["wheelchair_speed_mps"]
            else:
                speed_mps = tobler_speed_kmh(grade) / 3.6
                if mobility == "slow":
                    speed_mps *= config["slow_speed_factor"]
            speed_mps *= config["heat_speed_factor"] if condition == "heat" else config["ice_speed_factor"] if condition == "ice" else 1.0
            if speed_mps <= 0 or not math.isfinite(speed_mps):
                excluded["unrepresentable_speed"] += 1
                continue
            time_min = length / speed_mps / 60.0
            if not math.isfinite(time_min):
                excluded["unrepresentable_time"] += 1
                continue
            data = {
                "length_m": length, "time_min": time_min,
                "grade": grade, "slope_deg": angle,
                "terrain_aspect_deg": aspect, "speed_mps": speed_mps,
                "stairs": _is_stairs(edge), "source_edge_key": key,
            }
            # Parallel edges are collapsed only after all filters, retaining
            # the actually fastest eligible edge and its own distance.
            if not result.has_edge(start_id, end_id) or time_min < result[start_id][end_id]["time_min"]:
                result.add_edge(start_id, end_id, **data)
    quality["included_directed_arcs"] = result.number_of_edges()
    quality["isolated_nodes_after_filters"] = nx.number_of_isolates(result)
    metadata = {
        "condition": condition, "mobility": mobility, "settings": config,
        "method": {
            "walking_function": "v_kmh = 6 * exp(-3.5 * abs(signed_grade + 0.05))",
            "grade_formula": "signed_grade = (DEM_elevation_to_m - DEM_elevation_from_m) / edge_length_m",
            "time_formula": "time_min = edge_length_m / speed_mps / 60",
            "routing_weight": "time_min", "matrix_unit": "minutes",
            "length_assumption": "edge length_m is the mapped horizontal road length in metres",
            "directionality": "uphill and downhill evaluated independently; original directed restrictions preserved",
            "applies_to": "walking only; slow is a user speed-factor scenario; wheelchair uses independent constant-speed access scenario",
            "wheelchair_time_formula": "time_min = edge_length_m / wheelchair_speed_mps / 60 / climate_speed_factor",
            "ice_proxy_formula": "abs(atan(signed_grade)) >= user slope threshold; north rule additionally requires supplied terrain aspect within north halfwidth",
            "source": dict(TOBLER_SOURCE),
            "validation_scope": "equation, units and graph consistency tested; no locally measured travel-time calibration or individual safety validation",
        },
        "data_quality": {**dict(quality), "excluded_arcs_by_reason": dict(excluded)},
        "assumptions": [
            "10-minute reach, speed factors and slope cutoffs are editable planning scenarios, not observed individual abilities.",
            "Heat changes speed only through the stated user factor; no shade, thermal exposure, rest-stop or health measurement is inferred.",
            "Ice restrictions are optional terrain/grade conditions, not observed ice or road-safety certification. The default restriction is none.",
            "Terrain aspect is not substituted by road bearing; missing-aspect retention/exclusion follows the stated scenario policy.",
            "Wheelchair speed and optional slope cutoff are user scenarios; the 1:12 facility ramp criterion is not applied as a universal road prohibition.",
            "DEM endpoint elevations can smooth hills or exaggerate very short-edge grades; bridges, tunnels and stairs are not surveyed longitudinal profiles.",
            "Missing elevation or length excludes edges; unreachable results can reflect missing data or scenario restrictions.",
        ],
    }
    return result, metadata


def _points(values: Iterable[Hashable | Mapping[str, Any]], kind: str) -> list[dict[str, Any]]:
    records = []
    seen = set()
    for i, value in enumerate(values):
        record = dict(value) if isinstance(value, Mapping) else {"node_id": value}
        if "node_id" not in record:
            raise ValueError(f"{kind}[{i}] has no node_id.")
        record["id"] = str(record.get("id", f"{kind}_{i + 1:02d}"))
        if record["id"] in seen:
            raise ValueError(f"Duplicate {kind} id: {record['id']}")
        seen.add(record["id"])
        records.append(record)
    return records


def _path(predecessors: Mapping, source: Hashable, target: Hashable) -> list[Hashable] | None:
    if target == source:
        return [source]
    if target not in predecessors:
        return None
    nodes = [target]
    seen = {target}
    while nodes[-1] != source:
        options = predecessors.get(nodes[-1], [])
        if not options or options[0] in seen:
            return None
        nodes.append(options[0])
        seen.add(nodes[-1])
    nodes.reverse()
    return nodes


def _geometry(graph: nx.Graph, path: list[Hashable], properties: dict) -> dict | None:
    coords = []
    for node_id in path:
        data = graph.nodes[node_id]
        lon, lat = _number(data.get("lon")), _number(data.get("lat"))
        if lon is None or lat is None:
            return None
        coords.append([lon, lat])
    if len(coords) == 1:
        # A zero-length connection has a real origin and no invented segment.
        geometry = {"type": "Point", "coordinates": coords[0]}
    else:
        geometry = {"type": "LineString", "coordinates": coords}
    return {"type": "Feature", "geometry": geometry, "properties": properties}


def compute_time_matrix(
    walk_graph: nx.Graph,
    demand_node_ids: Iterable[Hashable | Mapping[str, Any]],
    candidate_node_ids: Iterable[Hashable | Mapping[str, Any]],
    *,
    condition: str = "normal",
    mobility: str = "standard",
    settings: Mapping[str, Any] | None = None,
    threshold_min: float = 10.0,
    include_routes: bool = False,
) -> dict[str, Any]:
    """Return demand-row × candidate-column minimum-time matrices.

    distance_matrix_m is length along the selected *minimum-time* path, not an
    unlabeled time value or necessarily the shortest-distance path. None means
    unavailable/unreachable in this graph/scenario. Coverage counts only the
    supplied sample origins, with no population allocation or inferred demand.
    """
    threshold = _number(threshold_min)
    if threshold is None or threshold <= 0:
        raise ValueError("threshold_min must be positive and finite.")
    demands, candidates = _points(demand_node_ids, "demand"), _points(candidate_node_ids, "candidate")
    graph, metadata = build_time_graph(walk_graph, condition=condition, mobility=mobility, settings=settings)
    time_matrix, length_matrix = [], []
    routes = {c["id"]: {} for c in candidates} if include_routes else None
    for demand in demands:
        origin = demand["node_id"]
        if origin in graph:
            predecessors, times = nx.dijkstra_predecessor_and_distance(graph, origin, weight="time_min")
        else:
            predecessors, times = {}, {}
        time_row, length_row = [], []
        for candidate in candidates:
            target = candidate["node_id"]
            path = _path(predecessors, origin, target) if target in times else None
            time = times.get(target) if path is not None else None
            length = sum(graph[a][b]["length_m"] for a, b in zip(path, path[1:])) if path is not None else None
            time_row.append(time)
            length_row.append(length)
            if include_routes and path is not None:
                properties = {"demand_id": demand["id"], "candidate_id": candidate["id"], "condition": condition,
                              "mobility": mobility, "time_min": time, "distance_m": length,
                              "within_threshold": time <= threshold}
                routes[candidate["id"]][demand["id"]] = {
                    "node_ids": path, "time_min": time, "distance_m": length,
                    "geometry": _geometry(graph, path, properties),
                }
        time_matrix.append(time_row)
        length_matrix.append(length_row)
    n = len(demands)
    origin_results = []
    for demand, row in zip(demands, time_matrix):
        available = [(v, j) for j, v in enumerate(row) if v is not None]
        best = min(available) if available else None
        origin_results.append({"id": demand["id"], "min_time_min": best[0] if best else None,
                               "nearest_candidate_id": candidates[best[1]]["id"] if best else None,
                               "within_threshold": best is not None and best[0] <= threshold,
                               "unreachable": best is None})
    candidate_results = []
    for j, candidate in enumerate(candidates):
        values = [row[j] for row in time_matrix if row[j] is not None]
        lengths = [row[j] for row in length_matrix if row[j] is not None]
        covered = sum(t <= threshold for t in values)
        candidate_results.append({"id": candidate["id"], "covered_sample_count": covered,
                                  "covered_sample_pct": covered / n * 100 if n else None,
                                  "reachable_sample_count": len(values),
                                  "mean_time_min": sum(values) / len(values) if values else None,
                                  "mean_network_distance_m": sum(lengths) / len(lengths) if lengths else None})
    covered = sum(row["within_threshold"] for row in origin_results)
    unreachable = sum(row["unreachable"] for row in origin_results)
    metadata["data_quality"]["missing_demand_node_ids"] = [d["node_id"] for d in demands if d["node_id"] not in graph]
    metadata["data_quality"]["missing_candidate_node_ids"] = [c["node_id"] for c in candidates if c["node_id"] not in graph]
    metadata["data_quality"]["demand_ids_missing_elevation"] = [d["id"] for d in demands if d["node_id"] in graph and _elevation(graph.nodes[d["node_id"]]) is None]
    metadata["data_quality"]["candidate_ids_missing_elevation"] = [c["id"] for c in candidates if c["node_id"] in graph and _elevation(graph.nodes[c["node_id"]]) is None]
    response = {
        "condition": condition, "mobility": mobility,
        "demand_ids": [d["id"] for d in demands], "candidate_ids": [c["id"] for c in candidates],
        "time_matrix_min": time_matrix, "distance_matrix_m": length_matrix,
        "coverage": {"label": "표본 출발점의 시나리오 도달률", "threshold_min": threshold,
                     "candidate_count": len(candidates), "scope": "union of all supplied candidates; not an inferred population or a selected subset unless the caller passes that subset",
                     "total_sample_origins": n, "covered_sample_count": covered,
                     "covered_sample_pct": covered / n * 100 if n else None,
                     "unreachable_sample_count": unreachable,
                     "outside_threshold_sample_count": n - covered - unreachable,
                     "covered_pair_count": sum(v is not None and v <= threshold for row in time_matrix for v in row),
                     "origin_results": origin_results, "candidate_results": candidate_results},
        "method": metadata["method"], "settings": metadata["settings"],
        "assumptions": metadata["assumptions"], "data_quality": metadata["data_quality"],
    }
    if include_routes:
        response["routes"] = routes
    return response


def compare_scenarios(
    walk_graph: nx.Graph,
    demand_node_ids: Iterable[Hashable | Mapping[str, Any]],
    candidate_node_ids: Iterable[Hashable | Mapping[str, Any]],
    *,
    mobility: str = "standard",
    settings: Mapping[str, Any] | None = None,
    threshold_min: float = 10.0,
    distance_threshold_m: float = 500.0,
    include_routes: bool = False,
) -> dict[str, Any]:
    """Compare three explicit scenarios with an original distance-only baseline.

    The distance benchmark intentionally does not apply climate/elevation or
    wheelchair filters; differences therefore describe distinct planning rules,
    not a validated prediction error. Thresholds are not claimed equivalent.
    """
    distance_threshold = _number(distance_threshold_m)
    if distance_threshold is None or distance_threshold <= 0:
        raise ValueError("distance_threshold_m must be positive and finite.")
    demands, candidates = _points(demand_node_ids, "demand"), _points(candidate_node_ids, "candidate")
    valid_distance_graph = nx.subgraph_view(walk_graph, filter_edge=(
        (lambda u, v, key: _number(walk_graph[u][v][key].get("length_m")) is not None and float(walk_graph[u][v][key]["length_m"]) > 0)
        if walk_graph.is_multigraph() else
        (lambda u, v: _number(walk_graph[u][v].get("length_m")) is not None and float(walk_graph[u][v]["length_m"]) > 0)
    ))
    distances = []
    for demand in demands:
        row = nx.single_source_dijkstra_path_length(valid_distance_graph, demand["node_id"], weight="length_m") if demand["node_id"] in valid_distance_graph else {}
        distances.append([row.get(candidate["node_id"]) for candidate in candidates])
    scenarios = {condition: compute_time_matrix(walk_graph, demands, candidates, condition=condition,
                 mobility=mobility, settings=settings, threshold_min=threshold_min, include_routes=include_routes)
                 for condition in ("normal", "heat", "ice")}
    pairs = sum(v is not None and v <= distance_threshold for row in distances for v in row)
    comparison = []
    for condition, result in scenarios.items():
        distance_only = time_only = 0
        for drow, trow in zip(distances, result["time_matrix_min"]):
            for distance, time in zip(drow, trow):
                distance_covered = distance is not None and distance <= distance_threshold
                time_covered = time is not None and time <= threshold_min
                distance_only += distance_covered and not time_covered
                time_only += time_covered and not distance_covered
        comparison.append({"condition": condition, "covered_pair_count": result["coverage"]["covered_pair_count"],
                           "covered_sample_count": result["coverage"]["covered_sample_count"],
                           "covered_sample_pct": result["coverage"]["covered_sample_pct"],
                           "distance_only_pair_count": distance_only, "time_only_pair_count": time_only})
    return {
        "scenarios": scenarios, "comparison": comparison,
        "distance_benchmark": {"distance_matrix_m": distances, "threshold_m": distance_threshold,
                               "covered_pair_count": pairs,
                               "covered_sample_count": sum(any(v is not None and v <= distance_threshold for v in row) for row in distances),
                               "label": "기존 도로망 거리 조건; 기후·고도·휠체어 제한 미적용"},
        "assumptions": ["Distance and time thresholds are independently chosen; their disagreement is a scenario comparison, not observed model accuracy."],
    }
