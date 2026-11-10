"""Prepare compact city rail snapshots from official station and timetable sources.

Run with the original source files in a scratch directory:
    python scripts/prepare_city_rail_journey.py --inputs .runtime/rail

The local input directory keeps original files outside the deployed application.
Busan expects public timetable pages named busan-<line>-<station>-<direction>.html,
and Daejeon expects [operator_start_code, operator_end_code, seconds, km] records
from the Cyber Station adjacent-pair lookup. See source records in the snapshots.
"""
from argparse import ArgumentParser
from collections import Counter, defaultdict
from hashlib import sha256
from html import unescape
import json
from math import cos, hypot, radians
from pathlib import Path
import re
from statistics import median

import pandas as pd


RESTRICTED_NONE = "공공데이터포털 이용허락범위 제한 없음"
KOGL = "공공누리 제1유형 (출처표시)"
SEOUL_COORDINATES = "https://t-data.seoul.go.kr/dataprovide/trafficdataviewfile.do?data_id=36"
NATIONAL = "https://www.data.go.kr/data/15013205/standard.do"
SEOUL = "https://www.data.go.kr/data/15098251/fileData.do"
SEOUL_TRANSFERS = "https://data.seoul.go.kr/dataList/OA-13290/F/1/datasetView.do"
DAEJEON = "https://www.djtc.kr/kor/cyberStation.do?menuIdx=28"
BUSAN = "https://work.humetro.busan.kr/homepage/default/stationtime/page/list.do?menu_no=1001010301"
BUSAN_LINE_CODES = {"S2601": 1, "S2602": 2, "S2603": 3, "L2604": 4}
SEOUL_LINE_CODES = {
    "I1101": {1}, "I1103": {3}, "I1104": {4}, "I4101": {1}, "I4102": {1},
    "I4103": {4}, "I4104": {4}, "I4106": {3}, "I4401": {1}, "S1102": {2},
    "S1105": {5}, "S1106": {6}, "S1107": {7}, "S1108": {8}, "S1109": {9},
    "S1121": {2}, "S1122": {2}, "S4108": {8},
}
NAME_ALIASES = {"당고개": "불암산", "뚝섬유원지": "자양", "신길온천": "능길",
                "총신대입구": "이수", "운동장앞": "동대문역사문화공원",
                "성내": "잠실나루", "동대문운동장": "동대문역사문화공원"}


def normal_name(value):
    name = re.sub(r"\s|\([^)]*\)", "", str(value)).removesuffix("역")
    return NAME_ALIASES.get(name, name)


def station_row(row):
    code, name = row["역번호"], row["역사명"]
    return [float(row["역경도"]), float(row["역위도"]), name, str(code)]


def source(id_, name, publisher, url, date, license_, path=None, **extra):
    result = {"id": id_, "name": name, "publisher": publisher, "url": url,
              "reference_date": date, "license": license_, **extra}
    if path:
        result.update(filename=path.name, sha256=sha256(path.read_bytes()).hexdigest())
    return result


def snapshot(scope, sources, timing_basis, timing_label, assumptions, stops, runs, transfers=()):
    used = {stop_id for _, _, chain in runs for stop_id, _ in chain}
    return {"schema_version": 1, "scope": scope, "sources": sources, "timing_basis": timing_basis,
            "timing_label": timing_label, "assumptions": assumptions, "stops": {key: stops[key] for key in sorted(used)}, "runs": runs,
            "transfers": [row for row in transfers if set(row[:2]) <= used]}


def duration_seconds(value):
    a, b = value.split(":")
    return 60 * int(a) + int(b)


def trip_seconds(arrival, departure):
    value = arrival or departure
    if not value or value == "00:00:00":
        return None
    hour, minute, second = map(int, value.split(":"))
    return (hour * 60 + minute) * 60 + second


def geographic_distance_km(a, b):
    return hypot((a[0] - b[0]) * cos(radians((a[1] + b[1]) * .5)), a[1] - b[1]) * 111.2


def seoul_stops(rail_rows, schedule, coordinate_corrections):
    indexed = defaultdict(list)
    for row in rail_rows:
        for line in SEOUL_LINE_CODES.get(row["노선번호"], set()):
            indexed[(line, normal_name(row["역사명"]))].append(station_row(row))
    # A transfer is a distinct platform node per line even when the authority
    # reports two station codes for a common physical position.
    stops, lookup, names = {}, {}, defaultdict(list)
    for row in schedule.drop_duplicates(["호선", "역사코드"]).to_dict("records"):
        line, raw_code = int(row["호선"]), row["역사코드"]
        name = normal_name(row["역사명"])
        options = indexed.get((line, name), [])
        if not options and line == 2 and name == '까치산':
            options = indexed.get((5, name), [])  # Official station reference point at the shared terminal.
        if not options:
            print("No Seoul station match:", line, raw_code, name)
            continue
        exact = [item for item in options if item[3] == raw_code]
        candidates = exact or options
        if max((geographic_distance_km(a, b) for a in candidates for b in candidates), default=0) > .5:
            print("Ambiguous Seoul station:", line, raw_code, name)
            continue
        stop_id = f"seoul-rail-{line}-{raw_code}"
        position = coordinate_corrections.get((line, name), candidates[0][:2])
        stops[stop_id] = [*position, row["역사명"], raw_code]
        lookup[(line, raw_code)] = stop_id
        names[(line, name)].append(stop_id)
    return stops, lookup, names


def seoul_ride_patterns(schedule, stops, lookup):
    timed_edges, pattern_counts = defaultdict(list), defaultdict(Counter)
    groups = schedule.groupby(["호선", "방향", "열차코드", "출발역", "도착역"], sort=True)
    for (raw_line, direction, *_), trip in groups:
        line = int(raw_line)
        timed_stops = []
        for code, arrival, departure in trip[["역사코드", "열차도착시간", "열차출발시간"]].itertuples(index=False, name=None):
            timestamp = trip_seconds(arrival, departure)
            if timestamp is not None:
                timed_stops.append((timestamp, lookup.get((line, code))))
        pattern = []
        previous = None
        for timestamp, stop in sorted(set(timed_stops), key=lambda point: (point[0], point[1] or "")):
            seconds = timestamp - previous[0] if previous else 0
            connected = (previous is not None and previous[1] and stop and stop != previous[1]
                         and 20 <= seconds <= 660
                         and geographic_distance_km(stops[previous[1]], stops[stop]) < 8)
            if connected:
                timed_edges[(line, direction, previous[1], stop)].append(seconds)
                pattern.append(stop)
            else:
                if len(pattern) > 1:
                    pattern_counts[(line, direction)][tuple(pattern)] += 1
                pattern = [stop] if stop else []
            previous = timestamp, stop
        if len(pattern) > 1:
            pattern_counts[(line, direction)][tuple(pattern)] += 1

    runs = []
    for (line, direction), patterns in sorted(pattern_counts.items()):
        represented = defaultdict(set)
        # Keep full service patterns and skip their short-turn subsets. Runs
        # never connect across unobserved segments or unmatched coordinates.
        for pattern, observations in sorted(patterns.items(), key=lambda pair: (-len(pair[0]), -pair[1], pair[0])):
            if observations < 2 or pattern in represented[pattern[0]]:
                continue
            if any(len(timed_edges[(line, direction, a, b)]) < 3 for a, b in zip(pattern, pattern[1:])):
                continue
            chain = [[pattern[0], 0]]
            chain.extend([b, round(median(timed_edges[(line, direction, a, b)]) / 60, 5)]
                         for a, b in zip(pattern, pattern[1:]))
            runs.append([f"seoul-rail-{line}", f"서울 {line}호선", chain])
            for index, stop in enumerate(pattern[:-1]):
                represented[stop].update(pattern[index:end] for end in range(index + 2, len(pattern) + 1))
    return runs


def seoul_transfers(path, names):
    pairs = {}
    for row in pd.read_csv(path, encoding="cp949", dtype=str).fillna("").to_dict("records"):
        from_line = row["호선"]
        to_line = row["환승노선"].removesuffix("호선")
        if not from_line.isdigit() or not to_line.isdigit() or from_line == to_line:
            continue
        name = normal_name(row["환승역명"])
        starts = names.get((int(from_line), name), [])
        ends = names.get((int(to_line), name), [])
        if len(starts) == len(ends) == 1 and re.fullmatch(r"\d+:\d+", row["환승소요시간"]):
            pairs[(starts[0], ends[0])] = round(duration_seconds(row["환승소요시간"]) / 60, 5)
    # The 9호선 operating company is not part of this origin-station file.
    # The provided corridor time also applies in the opposite direction
    # where a directional observation is absent.
    for (start, end), minutes in list(pairs.items()):
        pairs.setdefault((end, start), minutes)
    return [[start, end, minutes] for (start, end), minutes in sorted(pairs.items())]


def build_seoul(inputs, rail_rows, coords, coordinate_catalog):
    times_path, transfer_path = inputs / "seoul-full.csv", inputs / "seoul-transfers.csv"
    schedule = pd.read_csv(times_path, encoding="cp949", dtype=str).fillna("")
    schedule = schedule[(schedule["주중주말"] == "DAY") & (schedule["급행여부"] == "0")]
    tdata = json.loads(coordinate_catalog.read_text(encoding="utf-8"))
    by_name = defaultdict(list)
    for lon, lat, name in tdata["stations"]:
        by_name[normal_name(name)].append([lon, lat])
    # The KRIC file places two of these stations on the adjacent station.
    # Use the Seoul master coordinates for the same-name representative points.
    coordinate_corrections = {
        (4, "이촌"): min(by_name["이촌"], key=lambda xy: geographic_distance_km(xy, [126.973816, 37.522476])),
        (5, "마곡"): by_name["마곡"][0],
    }
    stops, lookup, names = seoul_stops(rail_rows, schedule, coordinate_corrections)
    return snapshot(
        "서울교통공사 평일 1~9호선 일반열차 시각표와 역 좌표가 연결된 구간",
        [source("seoul_rail_timetable", "서울 도시철도 열차운행시각표", "서울교통공사", SEOUL,
                "2026-09-14", RESTRICTED_NONE, times_path),
         source("seoul_rail_transfer_times", "환승역 거리 및 소요시간", "서울교통공사", SEOUL_TRANSFERS,
                "2025-03-31", KOGL, transfer_path), coords,
         source("seoul_tdata_station_corrections", "서울 T Data 역사마스터 좌표", "서울특별시",
                SEOUL_COORDINATES, "2026-11-03 조회", KOGL, coordinate_catalog,
                scope="4호선 이촌역과 5호선 마곡역 좌표 보정")],
        "official_timetable_median", "서울 지하철 평일 일반열차 시각표",
        ["서울 지하철 차내시간은 평일 일반열차 시각표의 인접역 시각 차이 중앙값입니다.",
         "서울 지하철 간 환승은 공개된 역사 환승시간을 적용하고, 한 방향만 제공된 경우 양방향에 적용합니다."],
        stops, seoul_ride_patterns(schedule, stops, lookup), seoul_transfers(transfer_path, names))


def build_daejeon(inputs, rail_rows, coords):
    path = inputs / "daejeon-pairs.json"
    forward = {(start - 1000, end - 1000): seconds for start, end, seconds, _ in json.loads(path.read_text(encoding="utf-8"))}
    indexed = {int(row["역번호"]): station_row(row) for row in rail_rows if row["노선번호"] == "S3001"}
    codes = sorted(indexed)
    ids = {code: f"daejeon-rail-1-{code}" for code in codes}
    runs = []
    for ordered in (codes, codes[::-1]):
        chain = [[ids[ordered[0]], 0]]
        for a, b in zip(ordered, ordered[1:]):
            chain.append([ids[b], round(forward[(min(a, b), max(a, b))] / 60, 5)])
        runs.append(["daejeon-rail-1", "대전 1호선", chain])
    return snapshot(
        "대전 도시철도 1호선 판암~반석",
        [source("daejeon_rail_station_times", "사이버스테이션 인접역 소요시간", "대전교통공사",
                DAEJEON, "2026-11-11 조회", "공개 운행안내의 역간 시간 사실값", path,
                acquisition_url="https://www.djtc.kr/kor/ajaxfindStationTimeDistInfo.do",
                acquisition_note="oper=ajaxfindStationTimeDistInfo; str_stn_no=1101~1121; end_stn_no=str_stn_no+1"), coords],
        "operator_standard_segment_time", "대전 지하철 표준 역간시간",
        ["대전 지하철 차내시간은 대전교통공사 사이버스테이션의 표준 인접역 소요시간을 양방향에 적용합니다."],
        {ids[code]: record for code, record in indexed.items()}, runs)


def busan_departures(path):
    data = path.read_text(encoding="utf-8")
    table = re.search(r'<table class="tbl-type01 timetable-detail">(.+?)</table>', data, re.S)[1]
    departures = set()
    for row in re.findall(r"<tr>(.*?)</tr>", table, re.S):
        hour = re.search(r'<th scope="row">\s*(\d+)\s*</th>', row)
        weekday = re.search(r"<td[^>]*>(.*?)</td>", row, re.S)
        if not hour or not weekday:
            continue
        for term, minute in re.findall(r'<span class="blind">([^<]*)행</span>\s*(\d+)\s*<span class="blind">분 출발</span>',
                                       weekday[1]):
            hours = int(hour[1])
            time = (hours if hours else 24) * 60 + int(minute)
            departures.add((time, normal_name(unescape(term))))
    if not departures:
        raise ValueError(f"No weekday schedule in {path}")
    return departures


def busan_time_offset(first, second):
    counts = Counter()
    for minute, terminal in first:
        if not 9 * 60 <= minute < 16 * 60:
            continue
        for offset in range(1, 6):
            if (minute + offset, terminal) in second:
                counts[offset] += 1
    if not counts:
        return None, 0
    offset, matches = min(counts.items(), key=lambda item: (-item[1], item[0]))
    return offset, matches


def build_busan(inputs, rail_rows, coords):
    indexed = defaultdict(dict)
    for row in rail_rows:
        line = BUSAN_LINE_CODES.get(row["노선번호"])
        if line:
            indexed[line][int(row["역번호"])] = station_row(row)

    stops, runs = {}, []
    timing_digest = sha256()
    for line, locations in sorted(indexed.items()):
        codes = sorted(locations)
        ids = {code: f"busan-rail-{line}-{code}" for code in codes}
        stops.update({ids[code]: record for code, record in locations.items()})
        for direction in (0, 1):
            schedules = {}
            for code in codes:
                path = inputs / f"busan-{line}-{code}-{direction}.html"
                schedules[code] = busan_departures(path) if path.exists() else set()
                timing_digest.update(json.dumps(sorted(schedules[code]), ensure_ascii=False).encode("utf-8"))
            pairs = list(zip(codes, codes[1:]))
            forward = [busan_time_offset(schedules[a], schedules[b]) for a, b in pairs]
            backward = [busan_time_offset(schedules[b], schedules[a]) for a, b in pairs[::-1]]
            reverse = sum(count for _, count in backward) > sum(count for _, count in forward)
            offsets, ordered = (backward, codes[::-1]) if reverse else (forward, codes)
            if any(support < 5 for _, support in offsets):
                print("Busan schedule gaps:", line, direction,
                      [destination for destination, (_, support) in zip(ordered[1:], offsets) if support < 5])
            chain = [[ids[ordered[0]], 0]]
            for destination, (offset, support) in zip(ordered[1:], offsets):
                if support < 5:
                    if len(chain) > 1:
                        runs.append([f"busan-rail-{line}", f"부산 {line}호선", chain])
                    chain = [[ids[destination], 0]]
                else:
                    chain.append([ids[destination], offset])
            if len(chain) > 1:
                runs.append([f"busan-rail-{line}", f"부산 {line}호선", chain])
    return snapshot(
        "부산교통공사 도시철도 1~4호선 중 공개 시간표에서 연속 시각이 연결된 구간",
        [source("busan_rail_timetable", "부산 도시철도 역별 열차시각표", "부산교통공사", BUSAN,
                "2026-11-11 조회", "공개 운행안내 시각에서 산출한 역간 사실값",
                extracted_times_sha256=timing_digest.hexdigest()), coords],
        "official_timetable_offset", "부산 지하철 평일 시각표",
        ["부산 지하철 차내시간은 평일 9~16시 같은 행선지 열차의 인접역 시각 차이 중 최빈값으로 산정합니다."],
        stops, runs)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--inputs", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("data/journey"))
    parser.add_argument("--seoul-coordinate-catalog", type=Path, default=Path("data/station_buffer_seoul_tdata.json"))
    parser.add_argument("--city", choices=("seoul", "daejeon", "busan"))
    args = parser.parse_args()
    stations = args.inputs / "station-national.xlsx"
    rail_rows = pd.read_excel(stations, dtype=str).dropna(subset=["역위도", "역경도"]).to_dict("records")
    coords = source("national_rail_stations", "전국 도시철도 역사정보", "국가철도공단·도시철도 운영기관",
                    NATIONAL, "2026-06-30", RESTRICTED_NONE, stations,
                    original_url="https://data.kric.go.kr/rips/M_01_01/detail.do?id=32")
    builders = {"seoul": lambda a, b, c: build_seoul(a, b, c, args.seoul_coordinate_catalog),
                "daejeon": build_daejeon, "busan": build_busan}
    args.output.mkdir(parents=True, exist_ok=True)
    for city in [args.city] if args.city else builders:
        result = builders[city](args.inputs, rail_rows, coords)
        if not result["stops"] or not result["runs"]:
            raise ValueError(f"{city}: empty snapshot")
        path = args.output / f"{city}_rail_network.json"
        path.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
        print(city, len(result["stops"]), len(result["runs"]), len(result["transfers"]), path.stat().st_size)


if __name__ == "__main__":
    main()