"""Read and aggregate observed county apartment transaction prices."""
from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterator
import csv
from datetime import date, datetime, timezone
import hashlib
import io
import json
import math
from pathlib import Path
import re
from statistics import median
import unicodedata


PRICE_KEY = "price_per_m2_manwon"
COUNT_KEY = "price_n_transactions"
MOLIT_SOURCE = {
    "id": "molit_apartment_trade_csv",
    "name": "국토교통부 실거래가 공개시스템 아파트 매매 자료",
    "publisher": "국토교통부",
    "url": "https://rt.molit.go.kr/pt/xls/xls.do",
    "catalog_url": "https://www.data.go.kr/data/3050988/fileData.do",
    "measure": "해제 거래 등을 제외한 공개 아파트 매매의 거래금액/전용면적 중위값",
    "floor_area_definition": "전용면적",
}

_HEADER_FIELDS = {
    "address": ("시군구", "법정동주소", "소재지"),
    "code": ("법정동코드", "법정동시군구코드", "지역코드", "LAWD_CD"),
    "price": ("거래금액(만원)", "거래금액", "거래가격(만원)"),
    "area": ("전용면적(㎡)", "전용면적"),
    "date": ("계약일자", "계약일(YYYYMMDD)", "계약체결일"),
    "month": ("계약년월", "계약연월"),
    "day": ("계약일", "계약일자(일)"),
    "cancel_date": ("해제사유발생일", "해제사유발생일자", "해제일자", "해제일", "취소일자"),
    "cancel_flag": ("해제여부", "계약해제여부", "취소여부"),
    "rights": ("권리구분",),
    "presale_right": ("분양권여부",),
    "occupancy_right": ("입주권여부",),
    "building": ("주택유형", "건물용도", "건축물유형", "거래대상"),
    "transaction": ("거래구분", "계약구분"),
}
_ABSENT = {"", "-", "--", "–", "—", "0", "00000000"}
_NOT_CANCELLED = _ABSENT | {"N", "NO", "아니오", "정상", "미해제", "해당없음"}
_NOT_RIGHTS = _ABSENT | {"N", "NO", "아니오", "일반", "일반매매", "해당없음"}
_PROVINCES = {
    "서울": "서울특별시", "부산": "부산광역시", "대구": "대구광역시", "인천": "인천광역시",
    "광주": "광주광역시", "대전": "대전광역시", "울산": "울산광역시", "세종": "세종특별자치시",
    "경기": "경기도", "강원": "강원특별자치도", "강원도": "강원특별자치도",
    "충북": "충청북도", "충남": "충청남도", "전북": "전북특별자치도", "전라북도": "전북특별자치도",
    "전남": "전라남도", "경북": "경상북도", "경남": "경상남도", "제주": "제주특별자치도",
    "제주도": "제주특별자치도",
}


def _key(value: str) -> str:
    return re.sub(r"[\s_()]", "", unicodedata.normalize("NFKC", value)).lower()


def _address_parts(value: str) -> list[str]:
    parts = value.strip().split()
    if parts:
        parts[0] = _PROVINCES.get(parts[0], parts[0])
    return parts


class CountyIndex:
    """Match full province/county names or checked 5/10-digit legal codes."""

    def __init__(self, regions: list[dict]):
        self.by_code = {str(region["region_code"]): region for region in regions}
        self.by_name = {}
        for region in regions:
            name = "".join(_address_parts(region["region_name"]))
            self.by_name[name] = region
            # The official address for the single-tier city does not repeat its name.
            if name == "세종특별자치시세종특별자치시":
                self.by_name["세종특별자치시"] = region

    def match(self, address: str, code: str) -> dict | None:
        parts = _address_parts(address)
        address_region = None
        for size in range(len(parts), 0, -1):
            region = self.by_name.get("".join(parts[:size]))
            if region and (size == len(parts) or parts[size].endswith(("동", "읍", "면", "리", "가"))):
                address_region = region
                break
        if code.strip() in _ABSENT:
            return address_region
        code = code.strip()
        if len(code) not in (5, 10) or not code.isascii() or not code.isdecimal():
            return None
        code_region = self.by_code.get(code[:5])
        if parts and code_region != address_region:
            return None
        return code_region


def load_county_prices(directory: Path, year: str) -> dict[str, dict]:
    """Keep the newest same-year snapshot for each observed county."""
    paths = [directory / f"apartment_prices_{source}_{year}.json" for source in ("seoul", "molit")]
    paths.extend(directory.glob(f"apartment_prices_molit_{year}_*.json"))
    snapshots = []
    for path in paths:
        if not path.is_file():
            continue
        cache = json.loads(path.read_text(encoding="utf-8"))
        if str(cache["reference_year"]) != str(year) or cache["unit"] != "만원/㎡":
            raise ValueError(f"아파트 가격 캐시의 연도 또는 단위 불일치: {path.name}")
        cached_at = cache.get("retrieved_at") or cache.get("imported_at")
        observed_at = datetime.fromisoformat(cached_at) if cached_at else datetime.min
        if observed_at.tzinfo is None:
            observed_at = observed_at.replace(tzinfo=timezone.utc)
        snapshots.append((observed_at, path.name, cache, cached_at))

    result = {}
    for _, name, cache, cached_at in sorted(snapshots, key=lambda snapshot: snapshot[:2]):
        for record in cache["records"]:
            value = record[PRICE_KEY]
            count = record[COUNT_KEY]
            if not isinstance(count, int) or count <= 0 or not math.isfinite(value) or value <= 0:
                raise ValueError(f"아파트 가격 캐시의 거래 건수 또는 단위가격 오류: {name}")
            result[str(record["region_code"])] = {
                **record,
                "source": cache["source"],
                "reference_period": cache["reference_period"],
                "reference_year": str(year),
                "granularity": cache["granularity"],
                "snapshot": {"file": name, "cached_at": cached_at},
            }
    return result


def _csv_records(raw: bytes, name: str) -> tuple[str, dict[str, int], Iterator[list[str]]]:
    try:
        content = raw.decode("utf-8-sig")
        encoding = "UTF-8"
    except UnicodeDecodeError:
        content = raw.decode("cp949")
        encoding = "CP949"
    reader = csv.reader(io.StringIO(content, newline=""), strict=True)
    for row_number, header in enumerate(reader):
        if row_number >= 100:
            break
        indices = {_key(value): index for index, value in enumerate(header)}
        fields = {}
        for field, aliases in _HEADER_FIELDS.items():
            for alias in aliases:
                if _key(alias) in indices:
                    fields[field] = indices[_key(alias)]
                    break
        has_date = "date" in fields or "day" in fields
        if {"price", "area"} <= fields.keys() and has_date and {"address", "code"} & fields.keys():
            if not {"cancel_date", "cancel_flag"} & fields.keys():
                raise ValueError(f"거래 해제 확인 열이 없습니다: {name}")
            return encoding, fields, reader
    raise ValueError(f"아파트 실거래 CSV 헤더를 찾을 수 없습니다: {name}")


def _contract_date(values: dict[str, str]) -> date | None:
    full_date = values.get("date") or values.get("day", "")
    if values.get("month") and not values.get("date"):
        month = re.sub(r"[-./\s]", "", values["month"])
        if len(month) == 6 and full_date.isdecimal() and len(full_date) in (1, 2):
            full_date = month + full_date.zfill(2)
    digits = re.sub(r"[-./\s]", "", full_date)
    if len(digits) != 8 or not digits.isdecimal():
        return None
    try:
        return date(int(digits[:4]), int(digits[4:6]), int(digits[6:]))
    except ValueError:
        return None


def _positive(value: str) -> float | None:
    try:
        number = float(value.replace(",", ""))
    except ValueError:
        return None
    return number if math.isfinite(number) and number > 0 else None


def aggregate_molit_csv(files: list[Path], regions: list[dict], year: int) -> dict:
    """Build a county price snapshot from public apartment-sale CSV exports."""
    start, end = date(year, 1, 1), date(year, 12, 31)
    index = CountyIndex(regions)
    unit_prices = defaultdict(list)
    county_files = {}
    input_files = []
    seen_hashes = set()
    counts = Counter()
    for path in files:
        raw = path.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        if sha in seen_hashes:
            raise ValueError(f"중복 CSV 입력: {path.name}")
        seen_hashes.add(sha)
        encoding, fields, reader = _csv_records(raw, path.name)
        input_files.append({"name": path.name, "sha256": sha, "encoding": encoding})
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue
            counts["input_rows"] += 1
            values = {field: row[i].strip() if i < len(row) else "" for field, i in fields.items()}
            if len(row) <= max(fields.values()):
                counts["malformed_rows"] += 1
                continue
            if values.get("cancel_date", "").upper() not in _ABSENT or values.get("cancel_flag", "").upper() not in _NOT_CANCELLED:
                counts["cancelled_or_unknown_status"] += 1
                continue
            has_rights = any(values.get(key, "").upper() not in _NOT_RIGHTS
                             for key in ("rights", "presale_right", "occupancy_right"))
            if (has_rights
                    or values.get("building", "") not in _ABSENT | {"아파트", "아파트(매매)"}
                    or values.get("transaction", "") not in _ABSENT | {"매매", "아파트 매매", "직거래", "중개거래"}):
                counts["rights_or_other_type"] += 1
                continue
            contracted = _contract_date(values)
            if contracted is None:
                counts["invalid_contract_date"] += 1
                continue
            if not start <= contracted <= end:
                counts["outside_period"] += 1
                continue
            price = _positive(values["price"])
            area = _positive(values["area"])
            if price is None or area is None or not math.isfinite(price / area):
                counts["invalid_price_or_area"] += 1
                continue
            region = index.match(values.get("address", ""), values.get("code", ""))
            if region is None:
                counts["unmatched_region"] += 1
                continue
            code = str(region["region_code"])
            previous_file = county_files.setdefault(code, path)
            if previous_file != path:
                raise ValueError(f"동일 시군구가 여러 CSV에 포함됩니다: {region['region_name']}. 시군구가 겹치지 않는 파일을 사용하세요.")
            unit_prices[code].append(price / area)
            counts["valid_transactions"] += 1
    if not unit_prices:
        raise ValueError("조건을 충족하고 지역이 확인된 아파트 매매 거래가 없습니다.")
    records = [{
        "region_code": code,
        "region_name": index.by_code[code]["region_name"],
        PRICE_KEY: round(median(values), 3),
        COUNT_KEY: len(values),
    } for code, values in sorted(unit_prices.items())]
    return {
        "version": 1,
        "reference_year": str(year),
        "reference_period": {"start": start.isoformat(), "end": end.isoformat()},
        "imported_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
        "granularity": "시군구",
        "unit": "만원/㎡",
        "source": MOLIT_SOURCE,
        "input_files": input_files,
        "counts": dict(counts),
        "records": records,
        "coverage_note": "제공된 CSV에서 확인된 유효거래의 집계. 원본이 없는 지역 또는 거래가 없는 지역은 미확보 처리.",
    }
