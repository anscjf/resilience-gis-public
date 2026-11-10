"""Build a versioned Seoul bus comparison snapshot from public Seoul files."""
import argparse
from collections import defaultdict
import csv
from hashlib import sha256
from io import TextIOWrapper
import json
from pathlib import Path
from statistics import mean
from zipfile import ZipFile
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from urban_support_data import _xlsx_records

LICENSE = "공공누리 제1유형 (출처표시)"
ROUTE_SOURCE = "https://data.seoul.go.kr/dataList/OA-1095/F/1/datasetView.do"
TIME_SOURCE = "https://data.seoul.go.kr/dataList/OA-21217/S/1/datasetView.do"


def read_observations(path, dates, keys):
    """Average the positive daily stop-pair means, keeping the directional sequence."""
    times = defaultdict(dict)
    with ZipFile(path) as archive:
        filename, = [item for item in archive.namelist() if item.lower().endswith(".csv")]
        with archive.open(filename) as rows:
            reader = csv.DictReader(TextIOWrapper(rows, encoding="cp949"))
            for row in reader:
                date = row["기준_날짜"]
                if date not in dates:
                    continue
                key = (row["노선_ID"], row["출발_정류장_ID"], row["도착_정류장_ID"],
                       row["출발_정류장_순서"], row["도착_정류장_순서"])
                if key not in keys:
                    continue
                seconds = float(row["운행시간"] or 0)
                if 0 < seconds <= 3600:
                    times[key][date] = seconds
    return {key: round(mean(values.values()) / 60, 5) for key, values in times.items()}


def build(args):
    stops, routes, names = {}, defaultdict(dict), {}
    for row in _xlsx_records(args.stops_xlsx):
        stop, route = row["NODE_ID"], row["ROUTE_ID"]
        if not stop or not route or not row["X좌표"] or not row["Y좌표"] or not row["순번"]:
            continue
        lon, lat = float(row["X좌표"]), float(row["Y좌표"])
        if not (124 <= lon <= 132 and 33 <= lat <= 39):
            continue
        stops.setdefault(stop, [round(lon, 7), round(lat, 7), row["정류소명"], row["ARS_ID"]])
        routes[route][int(row["순번"])] = stop
        names[route] = row["노선명"]

    possible = set()
    for route, sequence in routes.items():
        for index, stop in sequence.items():
            if index + 1 in sequence:
                possible.add((route, stop, sequence[index + 1], str(index), str(index + 1)))
    times = read_observations(args.times_zip, set(args.dates), possible)
    used, lines = set(), []
    for route, sequence in sorted(routes.items()):
        chain = []
        for index, stop in sorted(sequence.items()):
            previous = sequence.get(index - 1)
            travel = times.get((route, previous, stop, str(index - 1), str(index)))
            if travel is None or not chain:
                if len(chain) > 1:
                    lines.append([route, names[route], chain])
                    used.update(item[0] for item in chain)
                chain = [[stop, 0]]
            else:
                chain.append([stop, travel])
        if len(chain) > 1:
            lines.append([route, names[route], chain])
            used.update(item[0] for item in chain)

    snapshot = {
        "schema_version": 1,
        "scope": "서울시 공개 노선 중 정류장 순서와 평일 운행시간이 일치한 구간",
        "reference_days": sorted(args.dates),
        "sources": [
            {"id": "seoul_bus_route_stops", "name": "서울시 버스 노선별 정류소 정보", "publisher": "서울특별시",
             "url": ROUTE_SOURCE, "license": LICENSE, "reference_date": args.stops_date,
             "filename": args.stops_xlsx.name, "sha256": sha256(args.stops_xlsx.read_bytes()).hexdigest()},
            {"id": "seoul_bus_segment_times", "name": "서울시 노선별 정류장 구간별 평균 운행시간 정보",
             "publisher": "서울특별시", "url": TIME_SOURCE, "license": LICENSE,
             "reference_date": args.times_period, "filename": args.times_zip.name,
             "sha256": sha256(args.times_zip.read_bytes()).hexdigest()},
        ],
        "stops": {stop: stops[stop] for stop in sorted(used)},
        "runs": lines,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len({line[0] for line in lines})} routes, {len(used)} stops, {len(times)} matched sections")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stops_xlsx", type=Path)
    parser.add_argument("times_zip", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--stops-date", required=True)
    parser.add_argument("--times-period", required=True)
    parser.add_argument("--dates", nargs="+", required=True, help="Weekday observation dates, YYYYMMDD")
    build(parser.parse_args())