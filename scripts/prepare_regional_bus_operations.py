"""Build regional bus operations from the public files and BIMS XML responses."""
from __future__ import annotations

import argparse
import csv
from hashlib import sha256
import json
from math import asin, cos, radians, sin, sqrt
from pathlib import Path
import re
from statistics import mean
from xml.etree import ElementTree as ET
from zipfile import ZipFile


DJ_SOURCE = {
    "id": "daejeon_route_headways_20260629",
    "name": "대전시 운송업체별 노선 현황",
    "publisher": "대전광역시",
    "url": "https://www.data.go.kr/data/15081779/fileData.do",
    "license": "이용허락범위 제한 없음",
    "reference_date": "2026-06-29",
}
BIMS_URL = "https://bus.busan.go.kr/busanBIMS/bus_map/map_main.asp"
BIMS_LICENSE = "공개 운행안내의 배차·시각에서 산출한 사실값"
XLSX_NS = {"x": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
HEADWAY_PERIODS = {"weekday_peak": "text2", "weekday_offpeak": "text3", "holiday": "text4"}
SCHEDULE_LABEL = "BIMS 공표 첫·막차 정류소 시각 차"


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_xml(path):
    return ET.fromstring(path.read_bytes().decode("cp949"))


def normalized(value):
    return re.sub(r"\s+", "", value or "")


def numeric(value, *, low=0, high=300):
    if not re.fullmatch(r"\d+(?:\.\d+)?", value or ""):
        return None
    number = float(value)
    return number if low < number <= high else None


def headway(value):
    text = normalized(value).removesuffix("분")
    parts = re.split(r"[~～–-]", text)
    parsed = [numeric(part, high=300) for part in parts]
    if any(value is None for value in parsed):
        return None
    if len(parsed) == 1:
        return parsed[0]
    if len(parsed) == 2 and parsed[0] <= parsed[1]:
        return parsed
    return None


def load_daejeon(network, csv_file, osm_file):
    rows = {}
    with csv_file.open(encoding="cp949", newline="") as f:
        for row in csv.DictReader(f):
            label = normalized(row["노선번호"])
            interval = headway(row["배차간격(분)"])
            if label in rows and rows[label]["interval"] != interval:
                raise ValueError(f"Ambiguous Daejeon headway for {label}")
            if interval is not None:
                rows[label] = {"interval": interval, "ends": {row["기점"], row["종점"]}}

    route_tags = {}
    if osm_file:
        route_tags = {
            str(record["id"]): record.get("tags", {})
            for record in load_json(osm_file)["elements"]
            if record["type"] == "relation"
        }
    # Station names with a longer OSM spelling are confirmed by the route endpoints.
    end_aliases = {"원내동차고지": "원내차고지", "대전역동광장": "대전역", "비래동종점": "비래동"}
    result = {}
    for route_id, label, _ in network["runs"]:
        official = normalized(label)
        if official not in rows and official in {"1", "2", "4"}:
            express = "급행" + official
            tags = route_tags.get(route_id.rsplit(":", 1)[-1], {})
            ends = {end_aliases.get(tags.get(key), tags.get(key)) for key in ("from", "to")}
            if tags.get("ref") == label and rows.get(express, {}).get("ends") == ends:
                official = express
        if official not in rows:
            continue
        result[route_id] = {
            "headway_min": rows[official]["interval"],
            "headway_source_id": DJ_SOURCE["id"],
            "headway_label": "대전시 공표 노선 배차간격",
            "official_route_label": official,
        }
    return {
        "schema_version": 1,
        "sources": [{**DJ_SOURCE, "sha256": sha256(csv_file.read_bytes()).hexdigest()}],
        "routes": result,
    }


def time_minutes(value):
    match = re.fullmatch(r"(\d{1,2}):(\d\d)", value or "")
    if not match:
        return None
    hour, minute = map(int, match.groups())
    return 60 * hour + minute if hour < 30 and minute < 60 else None


def elapsed(left, right):
    start, stop = time_minutes(left), time_minutes(right)
    if start is None or stop is None:
        return None
    if stop < start and start >= 20 * 60 and stop <= 5 * 60:
        stop += 24 * 60
    duration = stop - start
    return duration if 0 <= duration <= 30 else None


def schedule_segments(stops, times, source_id):
    if len(stops) != len(times):
        return {}
    if any(
        int(clock.get("value1", "0")) != index or normalized(clock.get("text1")) != normalized(stop.get("text1"))
        for index, (stop, clock) in enumerate(zip(stops, times), 1)
    ):
        return {}
    values = {}
    for before, after, start, finish in zip(stops, stops[1:], times, times[1:]):
        from_id, to_id = before["value1"], after["value1"]
        if from_id == to_id:
            continue
        samples = [
            diff for key in ("text2", "text3")
            if (diff := elapsed(start.get(key), finish.get(key))) is not None
        ]
        if not samples or not any(samples):
            continue
        values.setdefault((from_id, to_id), []).extend(samples)
    return {
        ids: {
            "minutes": round(mean(samples), 3),
            "source_id": source_id,
            "timing_basis": "published_first_last_time_difference",
            "timing_label": SCHEDULE_LABEL,
        }
        for ids, samples in values.items()
    }


def xlsx_rows(path):
    with ZipFile(path) as archive:
        strings = ["".join(value.itertext()) for value in ET.fromstring(archive.read("xl/sharedStrings.xml"))]
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    for row in sheet.findall(".//x:row", XLSX_NS):
        columns = {}
        for cell in row:
            value = cell.find("x:v", XLSX_NS)
            if value is not None and value.text is not None:
                column = cell.attrib["r"].rstrip("0123456789")
                columns[column] = strings[int(value.text)] if cell.get("t") == "s" else value.text
        yield columns


def workbook_runtime(path):
    rows = list(xlsx_rows(path))
    if "26. 1. 10." not in rows[0].get("A", "") or normalized(rows[4].get("L")) != "운행시간(분)":
        raise ValueError("Unexpected Busan operations workbook format/date")
    result = {}
    for row in rows[5:]:
        label = normalized(row.get("B"))
        distance = numeric(row.get("K"), high=300)
        minutes = numeric(row.get("L"), high=600)
        ends = {normalized(row.get("D")), normalized(row.get("F"))}
        if label and distance and minutes and all(ends):
            values = (distance * 1000, minutes, ends)
            if label in result and result[label] != values:
                raise ValueError(f"Ambiguous Busan operating plan for {label}")
            result[label] = values
    return result


def geodesic(start, end):
    lon, lat, lon2, lat2 = map(radians, (*start, *end))
    value = sin((lat2 - lat) / 2)**2 + cos(lat) * cos(lat2) * sin((lon2 - lon) / 2)**2
    return 12_742_017.6 * asin(sqrt(min(1, value)))


def shape_length(path):
    if not path.is_file():
        return None
    coords = [(float(row.attrib["value2"]), float(row.attrib["value3"])) for row in list(read_xml(path))[1:]]
    return sum(geodesic(a, b) for a, b in zip(coords, coords[1:]))


def load_busan(network, raw_dir, shapes, workbook, reference_date):
    busan_headway = "busan_bims_route_headways"
    busan_schedule = "busan_bims_stop_first_last"
    busan_workbook = "busan_operations_workbook_20260110"
    sources = [
        {"id": busan_headway, "name": "부산 BIMS 노선별 배차간격", "publisher": "부산광역시",
         "url": BIMS_URL, "license": BIMS_LICENSE, "reference_date": reference_date,
         "method": "출퇴근시·평상시·공휴일 공표 간격"},
        {"id": busan_schedule, "name": "부산 BIMS 정류소별 첫·막차 시각", "publisher": "부산광역시",
         "url": BIMS_URL, "license": BIMS_LICENSE, "reference_date": reference_date,
         "method": "현재 노선의 정류소 순서·명칭이 일치하는 첫차 및 막차 인접 시각 차의 평균. 양쪽 시각 차가 0분이거나 운행 경로 기준 시속 100km를 넘는 구간은 제외."},
    ]
    if workbook:
        sources.append({
            "id": busan_workbook, "name": "부산시 시내버스 운행계통",
            "publisher": "부산광역시",
            "url": "https://www.busan.go.kr/ghopen09/view?schCommand=List&schIndx=21444",
            "reference_date": "2026-01-10",
            "sha256": sha256(workbook.read_bytes()).hexdigest(),
            "method": "노선명과 기종점이 일치하고 공표 운행거리와 현행 BIMS 노선도 길이가 10% 이내인 노선의 전체 운행시간.",
        })
    planned = workbook_runtime(workbook) if workbook else {}
    by_route = {}
    for route_id, label, stops in network["runs"]:
        by_route.setdefault((route_id, label), {}).update({(a[0], b[0]): b[1] for a, b in zip(stops, stops[1:])})

    routes, timings = {}, {}
    for (route_id, label), edge_m in sorted(by_route.items()):
        source_id = network["route_source_ids"].get(label)
        path = raw_dir / f"line-{source_id}.xml"
        if not path.is_file():
            continue
        line, intervals, *stops = (row.attrib for row in read_xml(path))
        if normalized(line.get("text1")) != label or line.get("value1") != source_id:
            continue
        values = {}
        periods = {key: val for key, column in HEADWAY_PERIODS.items() if (val := headway(intervals.get(column))) is not None}
        if periods:
            values.update(
                headways=periods,
                headway_source_id=busan_headway,
                headway_label="부산 BIMS 공표 배차간격",
            )
        time_file = raw_dir / f"first-last-{source_id}.xml"
        if time_file.is_file():
            schedules = schedule_segments(stops, [row.attrib for row in read_xml(time_file)], busan_schedule)
            timings.update({
                f"{route_id}|{a}|{b}": data
                for (a, b), data in schedules.items()
                if (a, b) in edge_m and edge_m[(a, b)] * .06 / data["minutes"] <= 100
            })
        if label in planned:
            distance, minutes, ends = planned[label]
            observed_ends = {normalized(line.get("text3")), normalized(line.get("text4"))}
            length = shape_length(shapes / f"{label}.xml")
            if ends == observed_ends and length and abs(length / distance - 1) <= .10:
                values.update(
                    published_route_runtime_min=minutes,
                    published_route_distance_m=distance,
                    published_runtime_source_id=busan_workbook,
                )
        if values:
            routes[route_id] = values
    return {"schema_version": 1, "sources": sources, "routes": routes, "segment_minutes": timings}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("city", choices=("daejeon", "busan"))
    parser.add_argument("network", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--daejeon-csv", type=Path)
    parser.add_argument("--daejeon-osm", type=Path)
    parser.add_argument("--bims-raw", type=Path, help="BIMS line-<numeric id>.xml and first-last-<numeric id>.xml files")
    parser.add_argument("--bims-shapes", type=Path, help="BIMS busLineCoordList raw XML named <route label>.xml")
    parser.add_argument("--busan-workbook", type=Path)
    parser.add_argument("--reference-date")
    args = parser.parse_args()
    network = load_json(args.network)
    if args.city == "daejeon":
        if not args.daejeon_csv:
            parser.error("--daejeon-csv is required for Daejeon")
        result = load_daejeon(network, args.daejeon_csv, args.daejeon_osm)
    else:
        if not all((args.bims_raw, args.bims_shapes, args.reference_date)):
            parser.error("--bims-raw, --bims-shapes and --reference-date are required for Busan")
        result = load_busan(network, args.bims_raw, args.bims_shapes, args.busan_workbook, args.reference_date)
    args.output.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + "\n", encoding="utf-8")
    print(f"{len(result['routes'])} routes, {len(result.get('segment_minutes', {}))} scheduled segments")


if __name__ == "__main__":
    main()
