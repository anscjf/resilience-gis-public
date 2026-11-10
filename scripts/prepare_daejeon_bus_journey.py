"""Build a Daejeon bus snapshot from public OSM PTv2 route relations.

Supply an Overpass response with route relations and their way/node descendants:
[out:json][timeout:55];rel[route=bus](36.303,127.413,36.360,127.485);out body;>;out body qt;
An additional public OSM map extract may supply stop names for an 'out skel' response.
"""
import argparse
from collections import Counter
from hashlib import sha256
import json
from math import dist
from pathlib import Path

from pyproj import Transformer
from shapely.geometry import LineString, Point


OSM_SOURCE = "https://www.openstreetmap.org/copyright"
OSM_DB_LICENSE = "https://opendatacommons.org/licenses/odbl/1-0/"
SUPPORTED_NETWORKS = {"대전광역시 시내버스", "계룡시 시내버스"}


def _road_chains(members, ways, xy):
    """Join consecutive OSM route ways only when their ends touch."""
    pieces = [ways[m["ref"]] for m in members if m["type"] == "way" and m["ref"] in ways
              and m.get("role", "") in ("", "forward", "backward")]
    chains = []
    chain = []
    for index, way in enumerate(pieces):
        if len(way) < 2 or any(node not in xy for node in way):
            if len(chain) > 1:
                chains.append(LineString([xy[node] for node in chain]))
            chain = []
            continue
        if chain and chain[-1] in (way[0], way[-1]):
            oriented = way if chain[-1] == way[0] else list(reversed(way))
            chain.extend(oriented[1:])
            continue
        if len(chain) > 1:
            chains.append(LineString([xy[node] for node in chain]))
        next_ends = (pieces[index + 1][0], pieces[index + 1][-1]) if index + 1 < len(pieces) else ()
        chain = list(reversed(way)) if way[0] in next_ends and way[-1] not in next_ends else list(way)
    if len(chain) > 1:
        chains.append(LineString([xy[node] for node in chain]))
    return [chain for chain in chains if chain.length > 0]


def _platform_members(members, xy, tags):
    """Keep ordered platforms and stop-only positions, folding paired stop/platform nodes."""
    boardings = [m for m in members if m["type"] == "node" and m.get("role", "").startswith(("stop", "platform"))]
    for index, member in enumerate(boardings):
        node = member["ref"]
        if node not in xy:
            yield None
            continue
        role = member["role"]
        if role.startswith("stop"):
            neighbors = boardings[max(0, index - 1):index] + boardings[index + 1:index + 2]
            name = tags.get(node, {}).get("name")
            paired = any(
                neighbor["role"].startswith("platform") and neighbor["ref"] in xy
                and dist(xy[node], xy[neighbor["ref"]]) <= (
                    65 if name and name == tags.get(neighbor["ref"], {}).get("name") else 16
                )
                for neighbor in neighbors
            )
            if paired:
                continue
        yield node, role.removeprefix("platform_").removeprefix("stop_")


def _projections(node, xy, chains):
    point = Point(xy[node])
    return [(index, chain.project(point), distance) for index, chain in enumerate(chains)
            if (distance := chain.distance(point)) <= 45]


def _segment_length(previous, current, previous_refs, current_refs, xy):
    straight = dist(xy[previous], xy[current])
    projected = [
        (a_offset + b_offset, b_measure - a_measure)
        for a_chain, a_measure, a_offset in previous_refs
        for b_chain, b_measure, b_offset in current_refs
        if a_chain == b_chain and max(1, straight - 85) <= b_measure - a_measure <= max(650, 5 * straight)
    ]
    if projected:
        return round(min(projected)[1], 2), "route_way"
    return round(straight, 2), "straight"


def build_daejeon_snapshot(path, tag_supplement=None):
    raw = path.read_bytes()
    source = json.loads(raw)
    reference = source["osm3s"]["timestamp_osm_base"]
    records = source["elements"]
    nodes = {row["id"]: (row["lon"], row["lat"]) for row in records if row["type"] == "node"}
    tags = {row["id"]: row["tags"] for row in records if row["type"] == "node" and row.get("tags")}
    supplement_digest = None
    if tag_supplement:
        supplement_raw = tag_supplement.read_bytes()
        supplement_digest = sha256(supplement_raw).hexdigest()
        supplement = json.loads(supplement_raw)['elements']
        for row in supplement:
            if row["type"] == "node" and row.get("tags"):
                tags.setdefault(row["id"], row["tags"])
    project = Transformer.from_crs("EPSG:4326", "EPSG:5179", always_xy=True)
    xy = {node: project.transform(*point) for node, point in nodes.items()}
    ways = {row["id"]: row["nodes"] for row in records if row["type"] == "way"}
    routes = sorted((
        row for row in records
        if row["type"] == "relation" and row.get("tags", {}).get("route") == "bus"
        and row["tags"].get("public_transport:version") == "2"
        and row["tags"].get("network") in SUPPORTED_NETWORKS and row["tags"].get("ref")
    ), key=lambda row: row["id"])
    runs = []
    stops = {}
    distance_basis = Counter()
    for route in routes:
        route_id = f"daejeon:osm:{route['id']}"
        name = route["tags"]["ref"]
        path_chains = _road_chains(route["members"], ways, xy)
        run = []
        last_node = None
        last_refs = []
        for member in _platform_members(route["members"], xy, tags):
            if member is None:
                if len(run) > 1:
                    runs.append([route_id, name, run])
                run = []
                last_node = None
                continue
            node, role = member
            if last_node is not None and dist(xy[last_node], xy[node]) < 1:
                continue
            info = tags.get(node, {})
            stop = f"node:{node}"
            stop_name = info.get("name:ko") or info.get("name") or f"정류소 ({node})"
            stops[stop] = [*nodes[node], stop_name, info.get("ref", info.get("local_ref", ""))]
            refs = _projections(node, xy, path_chains)
            metres = 0
            if last_node is not None:
                metres, basis = _segment_length(last_node, node, last_refs, refs, xy)
                distance_basis[basis] += 1
            row = [stop, metres]
            if role in {"entry_only", "exit_only"}:
                row.append(role)
            run.append(row)
            last_node, last_refs = node, refs
        if len(run) > 1:
            runs.append([route_id, name, run])
    if not runs:
        raise ValueError("No public Daejeon PTv2 bus routes found in the extract")
    used = {row[0] for _, _, run in runs for row in run}
    return {
        "schema_version": 1,
        "scope": "대전 동구·도심권에 연결되는 OpenStreetMap 대전·계룡 버스 노선",
        "segment_unit": "m",
        "timing_basis": "대전 버스 노선 거리·속도 가정",
        "reference_days": [],
        "distance_basis_counts": dict(distance_basis),
        "assumptions": [
            "대전 버스는 OpenStreetMap의 방향별 노선과 승하차 순서를 사용합니다.",
            "차내시간은 정류소 사이 노선 도로망 거리와 설정 속도로 추정합니다. 연결을 확인할 수 없는 일부 구간은 정류소 사이 직선거리를 적용합니다.",
        ],
        "sources": [{
            "id": "daejeon_osm_bus_routes",
            "name": "대전권 버스 노선·정류소 (OpenStreetMap)",
            "publisher": "© OpenStreetMap contributors",
            "url": OSM_SOURCE,
            "license": "Open Data Commons Open Database License 1.0 (ODbL)",
            "license_url": OSM_DB_LICENSE,
            "reference_date": reference[:10],
            "osm_timestamp": reference,
            "sha256": sha256(raw).hexdigest(),
            **({"stop_tag_supplement_sha256": supplement_digest} if supplement_digest else {}),
        }],
        "stops": {stop: stops[stop] for stop in sorted(used)},
        "runs": runs,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("overpass_export", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--tag-supplement", type=Path)
    args = parser.parse_args()
    snapshot = build_daejeon_snapshot(args.overpass_export, args.tag_supplement)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len(snapshot['runs'])} runs, {len(snapshot['stops'])} stops; {snapshot['distance_basis_counts']}")
