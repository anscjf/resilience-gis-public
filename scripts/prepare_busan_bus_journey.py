"""Build the Busan route snapshot from BIMS's public ordered-stop download."""
import argparse
from collections import defaultdict
from hashlib import sha256
from html import unescape
import json
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
import re


BUSAN_BIMS = "https://bus.busan.go.kr/busanBIMS/default.asp"
BUSAN_STOPS = "https://bus.busan.go.kr/busanBIMS/StationInfo.asp"
BUSAN_LICENSE = "https://www.data.go.kr/catalog/15092750/openapi.json"


def _distance_m(a, b):
    lon1, lat1, lon2, lat2 = map(radians, (*a[:2], *b[:2]))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return round(2 * 6371008.8 * asin(sqrt(min(1, h))), 2)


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
        # Tourist excursions use a different service than regular city or village buses.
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


def build_busan_snapshot(path):
    date, digest, stops, routes = read_busan_stop_export(path)
    runs = []
    used = set()
    for route, ordered in sorted(routes.items()):
        chain = []
        for sequence, stop in sorted(ordered.items()):
            prior = ordered.get(sequence - 1)
            if prior is None:
                if len(chain) > 1:
                    runs.append([f"busan:{route}", route, chain])
                chain = [[stop, 0]]
            else:
                chain.append([stop, _distance_m(stops[prior], stops[stop])])
        if len(chain) > 1:
            runs.append([f"busan:{route}", route, chain])
    used.update(stop for _, _, chain in runs for stop, _ in chain)
    return {
        "schema_version": 1,
        "scope": "부산시 버스정보관리시스템의 시내·마을버스 노선별 정차 순서",
        "segment_unit": "m",
        "timing_basis": "부산 버스 정류소 직선거리·속도 가정",
        "reference_days": [],
        "assumptions": [
            "부산 버스는 부산시 BIMS 정류소 순서와 좌표를 사용합니다.",
            "차내시간은 인접 정류소 좌표 사이 직선거리와 설정 속도로 추정합니다. 도로 우회와 교통상황에 따라 차이가 발생할 수 있습니다.",
        ],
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
        }],
        "stops": {stop_id: stops[stop_id] for stop_id in sorted(used)},
        "runs": runs,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("station_export", type=Path, help=f"BIMS StationInfo.xls from {BUSAN_STOPS}")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    snapshot = build_busan_snapshot(args.station_export)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len(snapshot['runs'])} runs, {len(snapshot['stops'])} stops")
