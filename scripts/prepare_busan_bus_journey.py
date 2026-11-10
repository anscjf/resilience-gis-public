"""Build Busan bus sections from BIMS ordered stops and official route polylines."""
import argparse
from collections import defaultdict
from hashlib import sha256
from html import unescape
import json
from pathlib import Path
import re
from urllib.parse import quote
from xml.etree import ElementTree

import numpy as np
from pyproj import Transformer
from shapely.geometry import LineString

BUSAN_BIMS = "https://bus.busan.go.kr/busanBIMS/default.asp"
BUSAN_STOPS = "https://bus.busan.go.kr/busanBIMS/StationInfo.asp"
BUSAN_ROUTE_MAP = "https://bus.busan.go.kr/busanBIMS/bus_map/map_main.asp?menuNum=2&mapGubun=daum"
BUSAN_SHAPES = "https://bus.busan.go.kr/busanBIMS/Ajax/busLineCoordList.asp"
BUSAN_LICENSE = "https://www.data.go.kr/catalog/15092750/openapi.json"
MAX_SNAP_M = 70
NEARBY_PROJECTION_M = 6
MAP_SIMPLIFY_M = 4
TO_METRES = Transformer.from_crs(4326, 5179, always_xy=True)
TO_WGS84 = Transformer.from_crs(5179, 4326, always_xy=True)


def read_busan_stop_export(path):
    raw = path.read_bytes()
    content = raw.decode("cp949")
    date_match = re.search(r"(\d{4}-\d{2}-\d{2})\s*기준", content)
    if not date_match:
        raise ValueError("BIMS export reference date not found")
    rows = re.findall(r"<tr\b[^>]*>(.*?)</tr>", content, flags=re.S | re.I)
    if not rows or "정류소순번" not in rows[0]:
        raise ValueError("Expected the BIMS ordered-stop download")
    stops = {}
    routes = defaultdict(dict)
    for row in rows[1:]:
        cells = [unescape(cell.strip()) for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", row, flags=re.S | re.I)]
        if len(cells) != 11:
            raise ValueError("Unexpected BIMS ordered-stop row")
        route, sequence, name, _, _, _, _, lon, lat, ars, stop_id = cells
        if route.startswith("시티투어"):
            continue
        point = [float(lon), float(lat), name, ars]
        if not (124 <= point[0] <= 132 and 33 <= point[1] <= 39 and route and name and stop_id):
            raise ValueError(f"Invalid BIMS stop {route} {sequence} {stop_id}")
        if stops.setdefault(stop_id, point) != point:
            raise ValueError(f"Conflicting coordinates for BIMS stop {stop_id}")
        if int(sequence) in routes[route]:
            raise ValueError(f"Repeated BIMS sequence for route {route}: {sequence}")
        routes[route][int(sequence)] = stop_id
    return date_match[1], sha256(raw).hexdigest(), stops, routes


def read_route_shape(path):
    text = path.read_bytes().decode("cp949")
    root = ElementTree.fromstring(re.sub(r"<\?xml[^?]*\?>", "", text, count=1).strip())
    rows = list(root.iter("coord"))
    if len(rows) < 3:
        raise ValueError(f"Missing BIMS shape in {path}")
    # getCoord2 in BIMS's map client reads row 1 solely as the viewport centre.
    rows = rows[1:]
    route_ids = {row.attrib["value1"] for row in rows}
    if len(route_ids) != 1:
        raise ValueError(f"Multiple BIMS route IDs in {path}")
    lon, lat = np.asarray([(float(row.attrib["value2"]), float(row.attrib["value3"])) for row in rows]).T
    if not (np.isfinite(lon).all() and np.isfinite(lat).all()
            and ((128 <= lon) & (lon <= 130)).all() and ((34 <= lat) & (lat <= 36)).all()):
        raise ValueError(f"Invalid BIMS shape coordinates in {path}")
    line = np.column_stack(TO_METRES.transform(lon, lat))
    keep = np.r_[True, np.linalg.norm(np.diff(line, axis=0), axis=1) > 1e-6]
    return route_ids.pop(), line[keep]


def project_stops(line, stops):
    starts = line[:-1]
    vectors = np.diff(line, axis=0)
    lengths = np.linalg.norm(vectors, axis=1)
    measures = np.r_[0., np.cumsum(lengths)]
    candidates = []
    for stop in stops:
        fraction = np.clip(np.einsum("ij,ij->i", stop - starts, vectors) / lengths**2, 0, 1)
        feet = starts + vectors * fraction[:, None]
        offset = np.linalg.norm(feet - stop, axis=1)
        near = np.flatnonzero(offset <= MAX_SNAP_M)
        along = measures[:-1] + fraction * lengths
        local = []
        for edge in near:
            candidate = (float(along[edge]), float(offset[edge]), edge, feet[edge])
            if local and candidate[0] - local[-1][0] < NEARBY_PROJECTION_M:
                if candidate[1] < local[-1][1]:
                    local[-1] = candidate
            else:
                local.append(candidate)
        candidates.append(local)
    return candidates


def align_stop_order(line, stops, sequences):
    """Maximize the number of connected consecutive stop pairs on one ordered polyline."""
    candidates = project_stops(line, stops)
    states = [((0, 0, 0.), None)]
    history = []
    for index, local in enumerate(candidates):
        new_states = []
        max_section = (max(1200., float(np.linalg.norm(stops[index] - stops[index - 1])) * 8)
                       if index and sequences[index] == sequences[index - 1] + 1 else 0.)
        for anchor in [*local, None]:
            best_score, best_prior = None, None
            for prior_index, (score, previous) in enumerate(states):
                connected = 0
                penalty = anchor[1] if anchor is not None else 0.
                if previous is not None and anchor is not None and max_section:
                    length = anchor[0] - previous[0]
                    if not 0.1 <= length <= max_section:
                        continue
                    connected = 1
                    penalty += length * 0.01
                key = (score[0] + connected, score[1] + int(anchor is not None), score[2] - penalty)
                if best_score is None or key > best_score:
                    best_score, best_prior = key, prior_index
            new_states.append((best_score, anchor, best_prior))
        history.append(new_states)
        states = [(score, anchor) for score, anchor, _ in new_states]
    last = max(range(len(states)), key=lambda i: states[i][0])
    score = states[last][0]
    anchors = []
    for row in reversed(history):
        _, anchor, last = row[last]
        anchors.append(anchor)
    return score, anchors[::-1]


def section_geometry(line, start, end):
    points = np.vstack([start[3], line[start[2]+1:end[2]+1], end[3]])
    if len(points) > 2:
        points = np.asarray(LineString(points).simplify(MAP_SIMPLIFY_M, preserve_topology=False).coords)
    lon, lat = TO_WGS84.transform(points[:, 0], points[:, 1])
    return [[round(float(x), 6), round(float(y), 6)] for x, y in zip(lon, lat)]


def build_busan_snapshot(path, shape_dir, shape_date):
    date, digest, stops, routes = read_busan_stop_export(path)
    runs, used = [], set()
    section_shapes, shape_lengths, ambiguous_keys = {}, {}, set()
    shape_manifest = []
    rejected_sections = 0
    all_sections = 0
    for label, ordered in sorted(routes.items()):
        shape_path = shape_dir / f"{quote(label, safe='')}.xml"
        all_sections += sum(sequence - 1 in ordered for sequence in ordered)
        if not shape_path.is_file():
            continue
        route_number, shape = read_route_shape(shape_path)
        route_id = f"busan:{label}"
        sequences, ids = zip(*sorted(ordered.items()))
        lon, lat = np.asarray([stops[stop][:2] for stop in ids]).T
        points = np.column_stack(TO_METRES.transform(lon, lat))
        forward = align_stop_order(shape, points, sequences)
        backward = align_stop_order(shape[::-1], points, sequences)
        if backward[0] > forward[0]:
            shape = shape[::-1]
            _, anchors = backward
        else:
            _, anchors = forward
        chain = [[ids[0], 0]]
        for index in range(1, len(ids)):
            start, end = anchors[index - 1], anchors[index]
            if start is None or end is None or sequences[index] != sequences[index - 1] + 1:
                if len(chain) > 1:
                    runs.append([route_id, label, chain])
                chain = [[ids[index], 0]]
                rejected_sections += 1
                continue
            length = round(end[0] - start[0], 2)
            if length <= 0:
                raise ValueError(f"Nonpositive aligned section for {label}, stop {ids[index]}")
            chain.append([ids[index], length])
            key = f"{route_id}|{ids[index-1]}|{ids[index]}"
            geometry = section_geometry(shape, start, end)
            if key in section_shapes and (abs(shape_lengths[key] - length) > 5 or section_shapes[key] != geometry):
                ambiguous_keys.add(key)
            else:
                section_shapes[key], shape_lengths[key] = geometry, length
        if len(chain) > 1:
            runs.append([route_id, label, chain])
        shape_manifest.append([label, route_number, sha256(shape_path.read_bytes()).hexdigest()])
    for key in ambiguous_keys:
        section_shapes.pop(key)
    used.update(stop for _, _, chain in runs for stop, _ in chain)
    if not runs:
        raise ValueError("No route-aligned Busan sections found")
    return {
        "schema_version": 1,
        "scope": "부산시 BIMS 공개 운행선형에 정차 순서를 맞춘 버스 구간",
        "segment_unit": "m",
        "distance_basis": "bims_route_shape",
        "timing_basis": "segment_distance_model",
        "timing_label": "부산 BIMS 운행 경로 거리·속도 가정",
        "reference_days": [],
        "assumptions": [
            "부산 버스 구간거리는 BIMS 운행선형에 정류소를 정차 순서대로 투영해 선형을 따라 산정했습니다.",
            "정류소와 선형이 70m 안에서 연결되지 않거나 순서대로 맞지 않는 구간은 탐색에서 제외합니다.",
        ],
        "coverage": {
            "ordered_stop_routes": len(routes),
            "source_shape_routes": len(shape_manifest),
            "covered_routes": len({run[1] for run in runs}),
            "ordered_stop_sections": all_sections,
            "aligned_sections": sum(len(chain) - 1 for _, _, chain in runs),
            "unmatched_sections_on_shape_routes": rejected_sections,
            "ambiguous_map_sections": len(ambiguous_keys),
        },
        "sources": [{
            "id": "busan_bims_route_stops",
            "name": "부산시 BIMS 노선별 정류소",
            "publisher": "부산광역시",
            "url": BUSAN_BIMS,
            "download_url": BUSAN_STOPS,
            "license": "부산버스정보시스템 이용허락범위 제한 없음",
            "license_url": BUSAN_LICENSE,
            "reference_date": date,
            "sha256": digest,
        }, {
            "id": "busan_bims_route_shapes",
            "name": "부산시 BIMS 노선 지도 운행선형",
            "publisher": "부산광역시",
            "url": BUSAN_ROUTE_MAP,
            "endpoint": BUSAN_SHAPES,
            "license": "부산버스정보시스템 이용허락범위 제한 없음",
            "license_url": BUSAN_LICENSE,
            "reference_date": shape_date,
            "sha256": sha256(json.dumps(shape_manifest, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest(),
        }],
        "route_source_ids": {label: source_id for label, source_id, _ in shape_manifest},
        "stops": {stop_id: stops[stop_id] for stop_id in sorted(used)},
        "runs": runs,
        "section_shapes": section_shapes,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("station_export", type=Path, help=f"BIMS StationInfo.xls from {BUSAN_STOPS}")
    parser.add_argument("output", type=Path)
    parser.add_argument("--shape-dir", required=True, type=Path,
                        help="Raw busLineCoordList XML files named as URL-encoded route label plus .xml")
    parser.add_argument("--shape-date", required=True, help="Date of the BIMS route-shape retrieval (YYYY-MM-DD)")
    args = parser.parse_args()
    snapshot = build_busan_snapshot(args.station_export, args.shape_dir, args.shape_date)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(json.dumps(snapshot["coverage"], ensure_ascii=False))