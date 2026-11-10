"""Read-only lookup of observed nationwide official statistics.

The packaged KOSIS snapshot is actual 2025 data fetched on 2026-11-03.
There is no fallback to Dongjak, no inferred price/income and no neutral imputation.
County totals are contextual statistics, not the population of an arbitrary AOI.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import copy
import json
from pathlib import Path
import re
from typing import Any

from housing_prices import COUNT_KEY, PRICE_KEY, load_county_prices


DATA_DIR = Path(__file__).resolve().parent / "data" / "national_stats"
REQUIRED_METRICS = ("registered_population", "older_population", "older_rate_pct",
                    "registered_disability_count", "registered_disability_rate_pct",
                    "recipient_rate_pct", PRICE_KEY, COUNT_KEY)
ALIASES = {"강원도": "강원특별자치도", "전라북도": "전북특별자치도",
           "제주도": "제주특별자치도", "서울시": "서울특별시",
           "부산시": "부산광역시", "대구시": "대구광역시",
           "인천시": "인천광역시", "광주시": "광주광역시",
           "대전시": "대전광역시", "울산시": "울산광역시"}


def _normalized(value: Any) -> str:
    text = str(value or "").strip()
    # The city name '경기도 광주시' must not be mistaken for 광주광역시.
    for old, new in ALIASES.items():
        if text == old or text.startswith(old + " "):
            text = new + text[len(old):]
            break
    return re.sub(r"[\s,]+", "", text)


def _map_social_classes(records: list[dict]) -> dict:
    """Classify both observed rates against the same nationwide year."""
    groups = defaultdict(list)
    for row in records:
        older = row.get("older_rate_pct")
        disability = row.get("registered_disability_rate_pct")
        if older is not None and disability is not None:
            groups[row["year"]].append((str(row["region_code"]), older, disability))
    result = {}
    for rows in groups.values():
        if len(rows) < 3:
            continue
        older_values = sorted(row[1] for row in rows)
        disability_values = sorted(row[2] for row in rows)
        for code, older, disability in rows:
            rank_sum = (bisect_left(older_values, older) + bisect_right(older_values, older)
                        + bisect_left(disability_values, disability) + bisect_right(disability_values, disability))
            result[code] = min(2, 3 * rank_sum // (4 * len(rows)))
    return result


class NationalStatsStore:
    def __init__(self, data_dir: str | Path | None = None):
        directory = Path(data_dir) if data_dir is not None else DATA_DIR
        path = directory if directory.suffix.lower() == ".json" else directory / "kosis_county_2025.json"
        self.snapshot = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "records": [], "sources": [], "limitations": ["공식 통계 캐시 파일이 없습니다."]}
        self.records = self.snapshot.get("records", [])
        self.by_code = {str(row["region_code"]): row for row in self.records}
        self.map_social_classes = _map_social_classes(self.records)
        self.county_prices = load_county_prices(path.parent, str(self.snapshot.get("reference_year", "2025")))

    def _resolve(self, region_name: str | None, region_code: str | None) -> tuple[dict | None, list[dict], str]:
        name = _normalized(region_name)
        code = str(region_code or "").strip()
        # KOSIS population codes are MOIS codes; SGIS codes are NOT interchangeable.
        code5 = code[:5] if len(code) in (5, 10) and code.isdigit() else code
        if code5 in self.by_code:
            row = self.by_code[code5]
            # With both fields supplied, reject contradictory names rather than
            # accepting an ambiguous code from another classification system.
            if not name or _normalized(row["name"]) in name or _normalized(row["short_name"]) == name:
                return row, [], "mois_code"
        if not name:
            return None, [], "not_collected"
        matches = [row for row in self.records
                   if name == _normalized(row["region_name"])
                   or name == _normalized(row["name"])
                   or name == _normalized(row["short_name"])]
        if not matches:
            # Full reverse-geocoder address may include a dong or road. Match
            # the longest actual province+county path, never a loose suffix.
            matches = [row for row in self.records if _normalized(row["region_name"]) in name]
            if matches:
                longest = max(len(_normalized(row["region_name"])) for row in matches)
                matches = [row for row in matches if len(_normalized(row["region_name"])) == longest]
        if len(matches) == 1:
            return matches[0], [], "verified_name"
        return None, [{"region_code": row["region_code"], "region_name": row["region_name"]}
                      for row in matches], "ambiguous" if matches else "not_collected"

    def lookup(self, region_name: str | None = None, region_code: str | None = None,
               lat: float | None = None, lon: float | None = None) -> dict:
        row, alternatives, resolution = self._resolve(region_name, region_code)
        sources = copy.deepcopy(self.snapshot.get("sources", []))
        metrics = {key: row.get(key) if row else None for key in REQUIRED_METRICS}
        price = self.county_prices.get(str(row["region_code"])) if row else None
        if price is not None:
            metrics.update({key: price[key] for key in (PRICE_KEY, COUNT_KEY)})
            sources.append(copy.deepcopy(price["source"]))
        indicators = {}
        for key, value in metrics.items():
            source_id = "disability2025" if "disability" in key else "population2025"
            source = next((item for item in sources if item["id"] == source_id), None)
            if key == "recipient_rate_pct":
                source = None
            price_field = key in (PRICE_KEY, COUNT_KEY)
            if price_field:
                source = copy.deepcopy(price["source"]) if price else None
            indicators[key] = {
                "value": value, "status": "observed" if value is not None else "not_collected",
                "unit": "%" if key.endswith("pct") else "만원/㎡" if key == PRICE_KEY else "건" if key == COUNT_KEY else "명",
                "reference_date": row["year"] if row and value is not None else None,
                "granularity": row["granularity"] if row and value is not None else None,
                "region_code": row["region_code"] if row else None,
                "source": source if value is not None else None,
                "context_only": True,
            }
            if price_field and price is not None:
                indicators[key].update(
                    reference_date=price["reference_year"],
                    reference_period=copy.deepcopy(price["reference_period"]),
                    granularity=price["granularity"],
                    n_transactions=price[COUNT_KEY],
                    snapshot=copy.deepcopy(price["snapshot"]),
                )
        if row and metrics["registered_disability_rate_pct"] is not None:
            indicators["registered_disability_rate_pct"]["calculation"] = (
                "같은 2025년·동일한 광역명과 시군구명의 등록장애인수 / 주민등록 총인구 × 100")
            indicators["registered_disability_rate_pct"]["denominator_source"] = next(
                item for item in sources if item["id"] == "population2025")
        missing = [key for key, value in metrics.items() if value is None]
        reasons = {key: "해당 지역·공간단위의 공식 관측값이 캐시에 없습니다." for key in missing}
        for key in (PRICE_KEY, COUNT_KEY):
            if key in missing:
                reasons[key] = "해당 시군구의 아파트 매매 실거래 집계 미확보. 국토교통부 공개 CSV를 가져올 수 있습니다."
        if "recipient_rate_pct" in missing:
            reasons["recipient_rate_pct"] = "전국 동일 기준의 수급률 캐시 미확보. 동작구 통계를 다른 지역에 대입하지 않습니다."
        return {
            "status": "observed" if row else resolution,
            "region_name": row["region_name"] if row else region_name,
            "region_code": row["region_code"] if row else region_code,
            "region_code_system": "행정안전부 행정구역 코드(시군구 5자리)",
            "requested_region_name": region_name, "requested_region_code": region_code,
            "year": row["year"] if row else None,
            "granularity": "시군구 집계(일반구 포함)" if row else None,
            "map_social_class": self.map_social_classes.get(str(row["region_code"])) if row else None,
            "metrics": metrics, "indicators": indicators, "missing": missing,
            "missing_reasons": reasons, "sources": sources if row else [],
            "resolution": resolution, "alternatives": alternatives,
            "local_scoring_supported": False,
            "context_only": True,
            "aoi_population_known": False,
            "retrieved_at": self.snapshot.get("retrieved_at"),
            "cache_record_count": len(self.records),
            "limitations": list(self.snapshot.get("limitations", [])) + [
                "임의 지도 선택영역·읍면동·개별 도로노드의 통계가 아니라 해당 시군구 집계 참고값입니다.",
                "위경도만으로 통계지역을 추측하지 않습니다. 공식 지역명 또는 코드가 필요합니다.",
                "지표 미확보는 0 또는 0.5가 아니며, 입지평가에서 제외하고 가중치를 재정규화해야 합니다."],
        }

    def available_regions(self, query: str = "", limit: int = 50) -> list[dict]:
        name = _normalized(query)
        return [{"region_code": row["region_code"], "region_name": row["region_name"], "year": row["year"]}
                for row in self.records if not name or name in _normalized(row["region_name"])][:max(0, min(int(limit), 300))]


_STORE: NationalStatsStore | None = None


def lookup_region_stats(region_name: str | None = None, region_code: str | None = None,
                        lat: float | None = None, lon: float | None = None) -> dict:
    global _STORE
    if _STORE is None:
        _STORE = NationalStatsStore()
    return _STORE.lookup(region_name, region_code, lat, lon)
