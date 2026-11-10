"""Exploratory ML and auditable GIS-based site selection.

KMeans learns only from the packaged, observed Dongjak administrative statistics.
The genetic algorithm is a separate, explicit multi-criteria search over actual
road-node candidates and network distances supplied by GISEngine. Neither method
predicts health outcomes, proves vulnerability, or verifies a building is vacant.
"""
from __future__ import annotations

import copy
import itertools
import json
import math
from pathlib import Path
import threading
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd
from sklearn.cluster import KMeans
from sklearn.preprocessing import StandardScaler

from gis_layers import STATION_BUFFER_M, candidate_station_buffer

ROOT = Path(__file__).resolve().parent
LOCAL_DATA = ROOT / "data" / "ai_region_features_2024.geojson"
FEATURE_LABELS = {
    "older_rate_pct": "65세 이상 비율(2024, %)",
    "registered_disability_rate_pct": "등록장애인 비율(2024, %)",
    "recipient_rate_pct": "기초생활보장 수급률(2024, %)",
    "terrain_ge10deg_area_pct": "지형경사 10도 이상 면적률(%)",
    "station500_gap_pct": "역 500m 직선버퍼 밖 면적률(%)",
}
FEATURE_KEYS = tuple(FEATURE_LABELS)
DEFAULT_WEIGHTS = {"demand": 0.40, "access_gap": 0.30, "slope": 0.20,
                   "price": 0.10, "vehicle": 0.00}
SOCIAL_DEMAND_METRICS = {"older": "older_rate_pct", "disability": "registered_disability_rate_pct",
                         "welfare": "recipient_rate_pct"}
DEMAND_WEIGHT_OPTIONS = ("older_demand_weight", "disability_demand_weight", "welfare_demand_weight",
                         "priority_demand_multiplier")
MAX_HUB_COUNT = 10
EXACT_COMBINATION_LIMIT = 50_000
SCORE_LABELS = {
    "demand": "사회지표 가중 표본출발점 도달률",
    "access_gap": "기존 역 접근공백 가중 표본출발점 도달률",
    "slope": "선정 후보의 상대적 저경사 적합도",
    "price": "신뢰 가능한 지역 단위가격의 상대적 예산참고 적합도",
    "vehicle": "선정 후보의 차량도로 연결 적합도",
}


def combination_batches(combinations, batch_size):
    iterator = iter(combinations)
    while batch := list(itertools.islice(iterator, batch_size)):
        yield batch


def greedy_swap_site_sets(ordered_candidates, hub_count, score_batch, batch_size):
    """Build a set, then improve it with bounded one-candidate exchanges."""
    priority = {candidate: i for i, candidate in enumerate(ordered_candidates)}
    checked = {}

    def ordered(columns):
        return tuple(sorted(columns, key=priority.__getitem__))

    def rank(columns, metrics):
        return (*metrics, tuple(-priority[candidate] for candidate in columns))

    def choose(alternatives):
        best = None
        for batch in combination_batches(alternatives, batch_size):
            complete = len(batch[0]) == hub_count
            pending = [columns for columns in batch if columns not in checked] if complete else batch
            scores = dict(zip(pending, score_batch(pending))) if pending else {}
            if complete:
                checked.update(scores)
                scores = checked
            for columns in batch:
                entry = (rank(columns, scores[columns]), columns)
                if best is None or entry[0] > best[0]:
                    best = entry
        return best

    selected = ()
    for _ in range(hub_count):
        _, selected = choose(ordered((*selected, candidate))
                             for candidate in ordered_candidates if candidate not in selected)

    for _ in range(8):
        outside = [candidate for candidate in ordered_candidates if candidate not in selected]
        if not outside:
            break
        swaps = (ordered((*selected[:i], *selected[i + 1:], candidate))
                 for i in range(hub_count) for candidate in outside)
        best_rank, replacement = choose(swaps)
        if best_rank <= rank(selected, checked[selected]):
            break
        selected = replacement
    return selected, checked


def _native(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _native(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_native(v) for v in value]
    if isinstance(value, np.ndarray):
        return _native(value.tolist())
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, (float, np.floating)):
        return float(value) if math.isfinite(float(value)) else None
    return value


def _finite(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label}: 숫자가 필요합니다.")
    try:
        result = float(value)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"{label}: 유효한 관측값이 없습니다.") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label}: 유한한 숫자가 필요합니다.")
    return result


def _integer(value: Any, label: str, low: int, high: int) -> int:
    number = _finite(value, label)
    if number != int(number) or not low <= number <= high:
        raise ValueError(f"{label}: {low}~{high} 범위의 정수가 필요합니다.")
    return int(number)


def _minmax(values: np.ndarray) -> np.ndarray:
    values = np.asarray(values, dtype=float)
    spread = float(values.max() - values.min())
    return ((values - values.min()) / spread if spread > 1e-12
            else np.full(values.shape, 0.5, dtype=float))


def _metric(record: dict, *keys: str, default: Any = None) -> Any:
    metrics = record.get("metrics") or {}
    for key in keys:
        if key in metrics and metrics[key] is not None:
            return metrics[key]
        if key in record and record[key] is not None:
            return record[key]
    return default


def _county_observation(point, metric):
    county = point.get('regional_context') or {}
    indicator = (county.get('indicators') or {}).get(metric) or {}
    code = str(county.get('region_code') or '')
    if (point.get('administrative_assignment') != 'exact_polygon_covers'
            or county.get('status') != 'observed' or indicator.get('status') != 'observed'
            or not (len(code) == 5 and code.isdigit()) or str(indicator.get('region_code')) != code
            or indicator.get('granularity') != '시군구'):
        return None
    return indicator, code


def _county_social_column(demands, metric):
    """Accept one comparable official indicator for every verified origin."""
    values, county_values, signature = [], {}, None
    for demand in demands:
        observed = _county_observation(demand, metric)
        if observed is None:
            return None
        indicator, code = observed
        source = indicator.get('source') or {}
        date = str(indicator.get('reference_date') or '')
        if not date.isdigit() or len(date) != 4 or not source.get('orgId') or not source.get('tableId'):
            return None
        current = (date, str(source['orgId']), str(source['tableId']))
        if signature is not None and signature != current:
            return None
        signature = current
        try:
            value = _finite(indicator.get('value'), metric)
        except ValueError:
            return None
        if not 0 <= value <= 100 or code in county_values and county_values[code] != value:
            return None
        county_values[code] = value
        values.append(value)
    return np.asarray(values), signature[0], sorted(county_values)


def _county_prices(candidates):
    """Keep all price comparisons on one verified period and measurement basis."""
    prices, counts, county_values, signature = [], [], {}, None
    for candidate in candidates:
        observed = _county_observation(candidate, 'price_per_m2_manwon')
        if observed is None:
            return None
        indicator, code = observed
        source = indicator.get('source') or {}
        period = indicator.get('reference_period') or {}
        current = (indicator.get('reference_date'), period.get('start'), period.get('end'), source.get('id'),
                   source.get('publisher'), source.get('floor_area_definition'), source.get('measure'))
        if indicator.get('unit') != '만원/㎡' or not all(current) or signature is not None and signature != current:
            return None
        signature = current
        try:
            price = _finite(indicator.get('value'), '시군구 실거래 단위가격')
            count = _integer(indicator.get('n_transactions'), '시군구 실거래 표본수', 1, 2**31 - 1)
        except ValueError:
            return None
        if price <= 0 or code in county_values and county_values[code] != (price, count):
            return None
        county_values[code] = (price, count)
        prices.append(price)
        counts.append(count)
    basis = {'source_granularity': 'county', 'reference_date': signature[0],
             'reference_period': {'start': signature[1], 'end': signature[2]},
             'source_id': signature[3], 'county_region_codes': sorted(county_values)}
    return np.asarray(prices), np.asarray(counts), basis


PRIORITY_MULTIPLIER = 2.0
STATION_BUFFER_POLICY = "maximize_verified_outside_with_sample_reach_then_objective"


def set_station_buffer_reach(context, reachable, scope):
    if not context.get("prefer_outside_station_500m"):
        return None
    eligible = np.asarray([
        candidate["station_buffer_500m"]["status"] == "outside" and bool(reach)
        for candidate, reach in zip(context["candidates"], reachable)
    ], dtype=bool)
    context["station_buffer_eligible"] = eligible
    context["station_buffer_reach_scope"] = scope
    for candidate, value in zip(context["candidates"], eligible):
        candidate["station_buffer_preference_eligible"] = bool(value)
    return eligible


def station_buffer_preference(context, selected):
    eligible = context.get("station_buffer_eligible")
    if eligible is None:
        return None
    statuses = [candidate["station_buffer_500m"]["status"] for candidate in context["candidates"]]
    selected_statuses = [statuses[j] for j in selected]
    keys = ("inside", "outside", "unknown")
    return {"radius_m": STATION_BUFFER_M, "policy": STATION_BUFFER_POLICY,
            "reach_scope": context["station_buffer_reach_scope"],
            "candidate_counts": {key: statuses.count(key) for key in keys},
            "eligible_candidate_count": int(eligible.sum()),
            "selected_counts": {key: selected_statuses.count(key) for key in keys},
            "selected_eligible_count": int(eligible[list(selected)].sum()),
            "used_in_selection": bool(eligible.any() and not eligible.all()),
            "reference": context.get("station_buffer_reference", {})}


def _linked_neighborhood(point, metric):
    local = point.get("neighborhood_context") or {}
    if local.get("assignment") != "unique_polygon_covers":
        return {}
    return local.get(metric) or {}


def _linked_social(point):
    row = _linked_neighborhood(point, "social")
    unit = row.get("social_unit")
    if unit not in {"administrative_dong", "administrative_dong_age"} or row.get("social_class") not in (0, 1, 2):
        return {}
    code = str(row.get("adm_code") or "")
    if (len(code) != 10 or not code.isdigit() or not row.get("social_year")
            or not row.get("social_reference_period")):
        return {}
    fields = ("elderly_pct", "disability_pct") if unit == "administrative_dong" else ("elderly_pct",)
    try:
        if not all(0 <= _finite(row.get(field), field) <= 100 for field in fields):
            return {}
    except ValueError:
        return {}
    return row


def _linked_price(point):
    row = _linked_neighborhood(point, "price")
    code = str(row.get("legal_dong_code") or "")
    if (row.get("price_unit") != "legal_dong" or row.get("price_class") not in (0, 1, 2)
            or len(code) != 10 or not code.isdigit() or not row.get("price_source_id") or not row.get("price_year")):
        return {}
    try:
        _integer(row.get("price_n_transactions"), "법정동 실거래 표본수", 30, 2**31 - 1)
        if _finite(row.get("price_per_m2_manwon"), "법정동 실거래 단위가격") <= 0:
            return {}
    except ValueError:
        return {}
    return row


def _neighborhood_social_columns(rows):
    """Do not normalize only a subset, or mix observation periods."""
    if not rows or not all(rows):
        return {}, None
    dates = {str(row["social_reference_period"]) for row in rows}
    if len(dates) != 1:
        return {}, None
    columns = {"older_rate_pct": _minmax(np.asarray([row["elderly_pct"] for row in rows], dtype=float))}
    if all(row["social_unit"] == "administrative_dong" for row in rows):
        columns["registered_disability_rate_pct"] = _minmax(np.asarray([row["disability_pct"] for row in rows], dtype=float))
    return columns, next(iter(dates))


def _neighborhood_prices(rows):
    """Use complete legal-dong prices from one dataset and observation year."""
    if not rows or not all(rows):
        return None
    signatures = {(str(row["price_year"]), row["price_source_id"]) for row in rows}
    if len(signatures) != 1:
        return None
    date, source = next(iter(signatures))
    basis = {"source_granularity": "legal_dong", "reference_date": date, "source_id": source,
             "legal_dong_codes": sorted({row["legal_dong_code"] for row in rows})}
    return (np.asarray([row["price_per_m2_manwon"] for row in rows], dtype=float),
            np.asarray([row["price_n_transactions"] for row in rows], dtype=int), basis)


def _neighborhood_priority(social, prices, base_weights, multiplier):
    eligible = np.asarray([bool(s and p) for s, p in zip(social, prices)], dtype=bool)
    qualifying = np.asarray([s.get("social_class") == 2 and p.get("price_class") == 0
                             for s, p in zip(social, prices)], dtype=bool)
    weighted = qualifying & (base_weights > 0) & (multiplier > 1)
    age_only = np.asarray([s.get("social_unit") == "administrative_dong_age" for s in social], dtype=bool)
    return qualifying, weighted, {
        "rule": "local_high_social_low_legal_dong_price",
        "multiplier": multiplier,
        "eligible_origin_count": int(eligible.sum()),
        "eligible_both_origin_count": int((eligible & ~age_only).sum()),
        "eligible_age_only_origin_count": int((eligible & age_only).sum()),
        "qualifying_origin_count": int(qualifying.sum()),
        "qualifying_both_origin_count": int((qualifying & ~age_only).sum()),
        "qualifying_age_only_origin_count": int((qualifying & age_only).sum()),
        "weighted_origin_count": int(weighted.sum()),
        "weighted_both_origin_count": int((weighted & ~age_only).sum()),
        "weighted_age_only_origin_count": int((weighted & age_only).sum()),
    }


class NoObservedCriteriaError(ValueError):
    """None of the requested evaluation weights has usable source data."""


class AIEngine:
    def __init__(self, gis_engine: Any, *, source_path: str | Path | None = None):
        self.gis = gis_engine
        self.source_path = Path(source_path) if source_path else LOCAL_DATA
        self._lock = threading.RLock()
        self._cluster_cache: dict | None = None
        self.model_: KMeans | None = None
        self.scaler_: StandardScaler | None = None

    @staticmethod
    def _validated_frame(frame: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        required = {"adm_cd", "name", *FEATURE_KEYS}
        missing = sorted(required.difference(frame.columns))
        if missing:
            raise ValueError("AI 입력자료 필드 누락: " + ", ".join(missing))
        if len(frame) != 15:
            raise ValueError(f"동작구 15개 행정동 관측자료가 필요합니다: 현재 {len(frame)}개.")
        frame = frame.copy()
        if frame["adm_cd"].isna().any() or frame["adm_cd"].astype(str).duplicated().any():
            raise ValueError("행정동 코드가 누락되거나 중복되어 공간 결합을 확인할 수 없습니다.")
        if frame.crs is None or frame.geometry.isna().any() or frame.geometry.is_empty.any():
            raise ValueError("AI 지도의 좌표계 또는 행정동 경계가 없습니다.")
        if not frame.geometry.is_valid.all():
            raise ValueError("AI 지도 경계의 유효성을 확인해야 합니다.")
        if not frame.geometry.geom_type.isin(["Polygon", "MultiPolygon"]).all():
            raise ValueError("AI 지역분류에는 행정동 면 경계가 필요합니다.")
        for key in FEATURE_KEYS:
            values = pd.to_numeric(frame[key], errors="coerce").to_numpy(dtype=float)
            if not np.isfinite(values).all() or np.any(values < -1e-6) or np.any(values > 100 + 1e-6):
                raise ValueError(f"{FEATURE_LABELS[key]} 관측값의 누락 또는 범위 오류가 있습니다.")
            frame[key] = np.clip(values, 0, 100)
        frame["adm_cd"] = frame["adm_cd"].astype(str)
        return frame.sort_values("adm_cd", kind="stable").reset_index(drop=True)

    def _load_regions(self) -> gpd.GeoDataFrame:
        if not self.source_path.exists():
            raise FileNotFoundError(f"패키지의 실제 AI 통계·경계 자료가 없습니다: {self.source_path}")
        if self.source_path.suffix.lower() == ".gpkg":
            frame = gpd.read_file(self.source_path, layer="social2024_terrain_station_access")
        else:
            frame = gpd.read_file(self.source_path)
        if "station500_gap_pct" not in frame and "station500_area_pct" in frame:
            frame["station500_gap_pct"] = 100 - pd.to_numeric(frame["station500_area_pct"], errors="coerce")
        return self._validated_frame(frame)

    def clusters(self, payload: dict | None = None) -> dict:
        requested = payload or {}
        if requested.get("area_id") or requested.get("statistics_scope") == "national":
            raise ValueError("이 지역의 5개 지표·행정동 경계 학습자료가 확보되지 않았습니다. 동작구 분류 결과를 다른 지역에 적용하지 않습니다.")
        with self._lock:
            if self._cluster_cache is not None:
                return copy.deepcopy(self._cluster_cache)
            frame = self._load_regions()
            matrix = frame[list(FEATURE_KEYS)].to_numpy(dtype=float)
            self.scaler_ = StandardScaler()
            scaled = self.scaler_.fit_transform(matrix)
            if len(np.unique(scaled, axis=0)) < 3:
                raise ValueError("서로 다른 실제 관측 지표가 3종류 미만이어서 3개 유형을 학습할 수 없습니다.")
            self.model_ = KMeans(n_clusters=3, random_state=42, n_init=10, algorithm="lloyd")
            labels = self.model_.fit_predict(scaled)
            centers = self.scaler_.inverse_transform(self.model_.cluster_centers_)
            # Numeric cluster IDs are stable presentation IDs, not a risk ranking.
            order = sorted(range(3), key=lambda j: tuple(np.round(centers[j], 8)))
            remap = {old: new for new, old in enumerate(order)}
            colors = ["#327da8", "#b47a2b", "#8464ae"]
            short = ["고령", "등록장애", "수급", "경사면적", "역접근공백"]
            groups = []
            for old in order:
                cid = remap[old]
                z = self.model_.cluster_centers_[old]
                prominent = np.argsort(-z, kind="stable")[:2]
                if float(z[prominent[0]]) < 0.25:
                    name = "지표값이 상대적으로 낮은 유형"
                else:
                    parts = [short[int(j)] for j in prominent if z[j] >= 0.10]
                    name = "·".join(parts) + " 지표형"
                members = frame.loc[labels == old, "name"].astype(str).tolist()
                profile = {key: round(float(centers[old, j]), 4) for j, key in enumerate(FEATURE_KEYS)}
                descriptions = [f"{FEATURE_LABELS[FEATURE_KEYS[int(j)]]}: 평균 {centers[old, int(j)]:.1f}"
                                for j in prominent]
                groups.append({"id": cid, "name": name, "color": colors[cid],
                               "profile": profile, "member_names": members,
                               "description": "; ".join(descriptions),
                               "standardized_profile": {key: round(float(z[j]), 4)
                                                        for j, key in enumerate(FEATURE_KEYS)}})
            frame["cluster_id"] = [remap[int(x)] for x in labels]
            names = {x["id"]: x["name"] for x in groups}
            frame["cluster_name"] = frame["cluster_id"].map(names)
            frame["cluster_color"] = frame["cluster_id"].map(dict(enumerate(colors)))
            keep = ["adm_cd", "name", *FEATURE_KEYS, "cluster_id", "cluster_name", "cluster_color", "geometry"]
            geojson = json.loads(frame[keep].to_crs(4326).to_json(drop_id=True))
            self._cluster_cache = _native({
                "features": geojson, "clusters": groups, "feature_labels": FEATURE_LABELS,
                "summary": "15개 행정동의 실제 5개 지표를 표준화하여 3개 탐색 유형으로 분류했습니다. 유형 번호는 위험 순위가 아닙니다.",
                "method": "StandardScaler → KMeans(n_clusters=3, random_state=42, n_init=10). 행정동 코드 정렬 후 실제 관측자료로 학습.",
                "model": {"algorithm": "KMeans", "samples": 15, "features": 5, "clusters": 3,
                          "seed": 42, "n_init": 10, "inertia": float(self.model_.inertia_)},
                "scope": "사회통계 2024년, 지형 및 직선버퍼 면적 지표. 소표본의 상대적 지역유형 탐색.",
                "limitations": ["건강·이동 취약성 또는 개인의 위험을 예측하거나 검증한 모형이 아닙니다.",
                                "등록장애인 비율은 모든 이동 제약이나 건강 상태를 대표하지 않습니다.",
                                "역 500m 면적공백은 인구 비중이나 실제 보행 도달권이 아닙니다."],
            })
            return copy.deepcopy(self._cluster_cache)

    def _prepare_context(self, payload: dict) -> dict:
        # GISEngine applies mobility/ice restrictions before returning its active
        # distance_matrix_m. Pass the complete payload, not only nested settings.
        context = self.gis.get_candidate_context(copy.deepcopy(payload))
        regional_mode = bool(context.get("area_id") or context.get("statistics_scope") == "national"
                             or payload.get("area_id") or payload.get("statistics_scope") == "national")
        neighborhood_scope = str(context.get("area_id") or payload.get("area_id") or "").startswith("area_")
        candidates = copy.deepcopy(context.get("candidates") or [])
        demands = copy.deepcopy(context.get("demand_points") or [])
        if not candidates or not demands:
            raise ValueError("실제 도로 후보와 주거도로 표본출발점 자료가 필요합니다.")
        ids = [str(x.get("id", "")) for x in candidates]
        demand_ids = [str(x.get("id", "")) for x in demands]
        if "" in ids or len(ids) != len(set(ids)) or "" in demand_ids or len(demand_ids) != len(set(demand_ids)):
            raise ValueError("후보 또는 표본출발점 ID가 누락되거나 중복되었습니다.")
        mobility = payload.get("mobility", "standard")
        has_active_constraints = (context.get("active_mobility") == mobility
                                  or context.get("active_condition") == "ice")
        matrix_key = ("wheelchair_distance_matrix_m"
                      if mobility == "wheelchair" and not has_active_constraints
                      else "distance_matrix_m")
        if matrix_key not in context:
            raise ValueError(f"요청한 이동 조건의 실제 네트워크 거리행렬이 없습니다: {matrix_key}")
        raw_matrix = context[matrix_key]
        distances = np.array([[np.inf if v is None else float(v) for v in row]
                              for row in raw_matrix], dtype=float)
        if distances.shape != (len(demands), len(candidates)):
            raise ValueError("거리행렬의 행·열이 실제 표본출발점·후보의 개수와 일치하지 않습니다.")
        if np.isnan(distances).any() or np.any(distances < 0):
            raise ValueError("거리행렬에 음수 또는 잘못된 값이 있습니다.")
        social_keys = (("older_rate_pct", "elderly_pct"),
                       ("registered_disability_rate_pct", "disabled_pct"),
                       ("recipient_rate_pct", "welfare_pct"))
        missing_metrics = {}
        social_columns = []
        available_social = []
        for keys in social_keys:
            values = [_metric(d, *keys) for d in demands]
            if any(v is None for v in values):
                if not regional_mode:
                    raise ValueError(f"{keys[0]}: 유효한 관측값이 없습니다.")
                missing_metrics[keys[0]] = "일부 또는 전체 표본의 해당 공간단위 관측값 미확보; 사회가중치에서 제외"
                continue
            column = np.array([_finite(v, keys[0]) for v in values], dtype=float)
            if np.any(column < 0) or np.any(column > 100):
                raise ValueError("사회통계 비율의 관측 범위가 잘못되었습니다.")
            available_social.append(keys[0])
            social_columns.append(_minmax(column))
        county_date = None
        county_codes = []
        local_social = [_linked_social(d) for d in demands] if neighborhood_scope else []
        local_price = [_linked_price(c) for c in candidates] if neighborhood_scope else []
        local_columns, local_date = _neighborhood_social_columns(local_social)
        if local_columns:
            available_social = list(local_columns)
            social_columns = list(local_columns.values())
            for metric in local_columns:
                missing_metrics.pop(metric, None)
        if regional_mode and not social_columns:
            # Regional context can compare counties, without inserting county
            # observations into dong metrics or mixing two levels of geography.
            county_columns = {}
            for metric in ('older_rate_pct', 'registered_disability_rate_pct'):
                observed = _county_social_column(demands, metric)
                if observed is not None:
                    county_columns[metric] = observed
                else:
                    missing_metrics[metric] = '모든 표본에 동일 시점·출처의 시군구 관측이 확보되지 않아 제외'
            if county_columns:
                county_date = max(observed[1] for observed in county_columns.values())
                for metric, (column, date, codes) in county_columns.items():
                    if date != county_date:
                        missing_metrics[metric] = '다른 시점의 시군구 관측을 합산하지 않아 제외'
                        continue
                    county_codes = sorted(set(county_codes) | set(codes))
                    available_social.append(metric)
                    social_columns.append(_minmax(column))
                    missing_metrics.pop(metric, None)
        base_weight = np.array([_finite(d.get("weight", 1), "표본 가중치") for d in demands])
        if np.any(base_weight < 0) or base_weight.sum() <= 0:
            raise ValueError("표본 가중치는 음수가 아니며 합이 양수여야 합니다.")
        social_requested = {key: _finite(payload.get(f"{key}_demand_weight", 1.0), f"{key} 수요 가중치")
                            for key in SOCIAL_DEMAND_METRICS}
        if any(not 0 <= weight <= 1 for weight in social_requested.values()):
            raise ValueError("고령·장애·수급 수요 가중치는 각각 0~1 범위여야 합니다.")
        multiplier = _finite(payload.get("priority_demand_multiplier", PRIORITY_MULTIPLIER), "우선 표본 가중 배수")
        if not 1 <= multiplier <= 5:
            raise ValueError("우선 표본 가중 배수는 1~5 범위여야 합니다.")
        observed_columns = dict(zip(available_social, social_columns))
        applied_social = {key: social_requested[key] for key, metric in SOCIAL_DEMAND_METRICS.items()
                          if metric in observed_columns and social_requested[key] > 0}
        applied_total = sum(applied_social.values())
        social_effective = {key: applied_social[key] / applied_total if key in applied_social else 0.0
                            for key in SOCIAL_DEMAND_METRICS}
        social_adjustment = np.ones_like(base_weight)
        if applied_social:
            columns = np.column_stack([observed_columns[SOCIAL_DEMAND_METRICS[key]] for key in applied_social])
            # Retain the original arithmetic for equal weights, including the report defaults.
            if len(set(applied_social.values())) == 1:
                social_adjustment += columns.mean(axis=1)
            else:
                social_adjustment += np.average(columns, axis=1, weights=[social_effective[key] for key in applied_social])
        qualifying_origins = np.zeros(len(demands), dtype=bool)
        priority_origins, priority_basis = qualifying_origins, None
        if neighborhood_scope:
            qualifying_origins, priority_origins, priority_basis = _neighborhood_priority(
                local_social, [_linked_price(d) for d in demands], base_weight, multiplier)
            social_adjustment[priority_origins] *= multiplier
        demand_weights = base_weight * social_adjustment
        excluded = {}
        raw_gaps = [_metric(d, "station_gap_pct", "access_gap_pct") for d in demands]
        if any(v is None for v in raw_gaps):
            if not regional_mode:
                raise ValueError("역 접근공백률: 유효한 관측값이 없습니다.")
            excluded["access_gap"] = "해당 지역의 역500m 면적공백 관측값 미확보"
            gaps = np.zeros(len(demands))  # Internal inactive array; not an observed zero.
        else:
            gaps = np.array([_finite(v, "역 접근공백률") for v in raw_gaps])
            if np.any(gaps < 0) or np.any(gaps > 100):
                raise ValueError("역 접근공백률은 0~100 범위여야 합니다.")
        gap_weights = demand_weights * gaps / 100
        if "access_gap" not in excluded and gap_weights.sum() <= 0:
            excluded["access_gap"] = "관측된 접근공백 가중치 합이 0이어서 비율을 정의할 수 없음"
        raw_slopes = [_metric(c, "slope_deg") for c in candidates]
        if any(v is None for v in raw_slopes):
            if not regional_mode:
                raise ValueError("후보지 지형경사: 유효한 관측값이 없습니다.")
            excluded["slope"] = "일부 또는 전체 후보의 실제 지형경사 미확보"
            slope_quality = np.zeros(len(candidates))
        else:
            slopes = np.array([_finite(v, "후보지 지형경사") for v in raw_slopes])
            if np.any(slopes < 0) or np.any(slopes >= 90):
                raise ValueError("후보지 지형경사의 관측 범위를 확인해야 합니다.")
            slope_quality = 1 - _minmax(slopes)
        prices = np.full(len(candidates), np.nan)
        price_n = np.zeros(len(candidates), dtype=int)
        price_n_known = np.zeros(len(candidates), dtype=bool)
        for j, candidate in enumerate(candidates):
            raw_price = _metric(candidate, "price_per_m2_manwon", "price_per_m2")
            raw_n = _metric(candidate, "price_n_transactions", "n_transactions", "price_sample_n")
            if raw_n is not None:
                price_n[j] = max(0, int(_finite(raw_n, "가격 표본수")))
                price_n_known[j] = True
            if raw_price is not None:
                value = _finite(raw_price, "지역 실거래 단위가격")
                if value > 0:
                    prices[j] = value
        price_weight_basis = {'source_granularity': 'unavailable'}
        legal_prices = _neighborhood_prices(local_price)
        if legal_prices is not None:
            prices, price_n, price_weight_basis = legal_prices
            price_n_known[:] = True
        elif np.isfinite(prices).all() and price_n_known.all():
            price_weight_basis = {'source_granularity': 'legal_dong'}
        elif regional_mode and not np.isfinite(prices).any():
            county_prices = _county_prices(candidates)
            if county_prices is not None:
                prices, price_n, price_weight_basis = county_prices
                price_n_known[:] = True
        price_reliable = np.isfinite(prices) & (price_n >= 30)
        price_quality = np.zeros(len(candidates))
        # Missing observations must not look like measured, average-price sites.
        # Exclude this entire criterion to keep all candidates on the same basis.
        if not np.isfinite(prices).all() or not price_n_known.all():
            excluded["price"] = "일부 또는 전체 후보의 지역 가격 미확보; 후보 간 동일 기준 비교를 위해 가격 기준 제외"
        else:
            price_quality[:] = 0.5  # Observed but n<30: existing small-sample guard.
        if price_reliable.any():
            price_quality[price_reliable] = 1 - _minmax(prices[price_reliable])
        price_weight_basis['distinguishes_candidates'] = 'price' not in excluded and bool(np.ptp(price_quality) > 1e-12)
        if neighborhood_scope:
            price_weight_basis['legal_dong_observed_candidate_count'] = sum(bool(row) for row in local_price)
            price_weight_basis['total_candidate_count'] = len(candidates)
        vehicle_values = []
        for candidate in candidates:
            value = _metric(candidate, "vehicle_access_score")
            if value is not None:
                number = _finite(value, "차량 접근 적합도")
                if not 0 <= number <= 1:
                    raise ValueError("차량 접근 적합도는 0~1이어야 합니다.")
                vehicle_values.append(number)
            else:
                raw_distance = _metric(candidate, "vehicle_access_m")
                if raw_distance is None:
                    if not regional_mode:
                        raise ValueError("차량도로 거리: 유효한 관측값이 없습니다.")
                    excluded["vehicle"] = "일부 또는 전체 후보의 차량도로 연결 관측값 미확보"
                    vehicle_values.append(0.0)
                    continue
                distance = _finite(raw_distance, "차량도로 거리")
                if distance < 0:
                    raise ValueError("차량도로 거리는 음수가 될 수 없습니다.")
                vehicle_values.append(max(0.0, 1 - distance / 300))
        vehicle_quality = np.asarray(vehicle_values, dtype=float)
        radius = _finite(payload.get("radius_m", 500), "네트워크 보행반경")
        if not 50 <= radius <= 3000:
            raise ValueError("네트워크 보행반경은 50~3000m 범위여야 합니다.")
        supplied = payload.get("weights") or {}
        if not isinstance(supplied, dict) or set(supplied).difference(DEFAULT_WEIGHTS):
            raise ValueError("지원하는 가중치는 demand, access_gap, slope, price, vehicle입니다.")
        weights = {k: _finite(supplied.get(k, v), f"{k} 가중치") for k, v in DEFAULT_WEIGHTS.items()}
        if min(weights.values()) < 0 or sum(weights.values()) <= 0:
            raise ValueError("평가 가중치는 음수가 아니며 합이 양수여야 합니다.")
        requested_weights = weights.copy()
        weights = {k: 0.0 if k in excluded else v for k, v in weights.items()}
        total_weight = sum(weights.values())
        if total_weight <= 0:
            raise NoObservedCriteriaError("가중치를 준 모든 기준의 실제자료가 미확보입니다. 확보된 기준에 양의 가중치를 지정하세요.")
        weights = {k: v / total_weight for k, v in weights.items()}
        demand_mode = ("neighborhood_weighted" if local_columns and applied_social
                       else "county_weighted" if county_date is not None and applied_social
                       else "neighborhood_priority" if priority_origins.any()
                       else "social_weighted" if applied_social
                       else "unweighted_fallback" if np.allclose(base_weight, 1.0)
                       else "observed_base_sample_weights")
        demand_weight_basis = {
            'source_granularity': ('administrative_dong' if len(local_columns) > 1
                                   else 'administrative_dong_age' if local_columns
                                   else 'county' if county_date is not None
                                   else 'administrative_dong') if applied_social else 'sample',
            'reference_date': (local_date or county_date) if applied_social else None,
            'county_region_codes': county_codes if applied_social else [],
            'distinguishes_origins': bool(np.ptp(social_adjustment) > 1e-12),
            'social_weights': {
                'requested': social_requested, 'effective': social_effective,
                'excluded': {key: missing_metrics.get(metric, '동일 공간단위의 비교 가능한 관측값 없음')
                             for key, metric in SOCIAL_DEMAND_METRICS.items() if metric not in observed_columns},
            },
        }
        if priority_basis is not None:
            priority_basis["used_in_objective"] = bool(priority_origins.any() and (weights["demand"] or weights["access_gap"]))
            demand_weight_basis["priority"] = priority_basis
        availability = {key: {"available": key not in excluded,
                              "used": key not in excluded and weights[key] > 0,
                              "requested_weight": requested_weights[key],
                              "effective_weight": weights[key],
                              "reason": excluded.get(key),
                              "label": ("동네 우선 표본출발점 도달률" if key == "demand" and priority_origins.any()
                                        else "시군구 지표 가중 표본출발점 도달률" if key == "demand" and demand_mode == "county_weighted"
                                        else "표본도달률" if key == "demand" and not applied_social else SCORE_LABELS[key])}
                        for key in DEFAULT_WEIGHTS}
        if price_weight_basis['source_granularity'] == 'county':
            availability['price']['label'] = '시군구 아파트 단위가격 상대점수'
        prepared = {"raw": context, "candidates": candidates, "demands": demands,
                "distances": distances, "demand_weights": demand_weights,
                "gap_weights": gap_weights, "slope_quality": slope_quality,
                "price_quality": price_quality, "price_reliable": price_reliable,
                "price_n": price_n, "price_n_known": price_n_known, "vehicle_quality": vehicle_quality,
                "price_weight_basis": price_weight_basis,
                "radius": radius, "weights": weights, "mobility": mobility,
                "regional_mode": regional_mode, "excluded_criteria": excluded,
                "requested_weights": requested_weights,
                "criterion_availability": availability, "demand_mode": demand_mode,
                "demand_weight_basis": demand_weight_basis,
                "priority_origins": priority_origins,
                "qualifying_origins": qualifying_origins,
                "available_social_metrics": available_social, "missing_social_metrics": missing_metrics}
        if payload.get("prefer_outside_station_500m", False):
            bootstrap = self.gis.bootstrap()
            for candidate, measured in zip(candidates, candidate_station_buffer(bootstrap, candidates)):
                candidate["station_buffer_500m"] = {
                    "status": measured["station_buffer_status"],
                    "distance_m": measured["station_buffer_distance_m"],
                    "nearest_station_name": measured["station_buffer_nearest_name"],
                }
            prepared["prefer_outside_station_500m"] = True
            prepared["station_buffer_reference"] = bootstrap.get("station_buffer_reference", {})
            set_station_buffer_reach(prepared, np.any(distances <= radius, axis=0), "current_condition")
        return prepared

    @staticmethod
    def _evaluate(indices: tuple[int, ...], c: dict) -> dict:
        nearest = np.min(c["distances"][:, indices], axis=1)
        covered = nearest <= c["radius"]
        weights = c["demand_weights"]
        gap = c["gap_weights"]
        components = {
            "demand": float(np.sum(weights[covered]) / np.sum(weights)),
            "access_gap": float(np.sum(gap[covered]) / np.sum(gap)) if gap.sum() > 0 else 0.0,
            "slope": float(np.mean(c["slope_quality"][list(indices)])),
            "price": float(np.mean(c["price_quality"][list(indices)])),
            "vehicle": float(np.mean(c["vehicle_quality"][list(indices)])),
        }
        score = float(sum(c["weights"][k] * v for k, v in components.items()))
        positive_covered = covered & (weights > 0)
        mean_distance = (float(np.average(nearest[positive_covered], weights=weights[positive_covered]))
                         if positive_covered.any() else math.inf)
        return {"score": score, "components": components, "covered": covered,
                "nearest": nearest, "covered_n": int(covered.sum()),
                "mean_distance_m": mean_distance}

    @staticmethod
    def _fitness_key(indices: tuple[int, ...], result: dict) -> tuple:
        return (result["score"], result["covered_n"], -result["mean_distance_m"],
                tuple(-j for j in indices))

    @staticmethod
    def _compare_sets(current: tuple[int, ...], alternative: tuple[int, ...],
                      c: dict, evaluate, scope: str) -> dict:
        """A fixed-cardinality counterfactual with an additive score explanation."""
        if len(current) != len(alternative):
            raise ValueError("반사실 비교는 같은 거점 수를 유지해야 합니다.")
        a, b = evaluate(current), evaluate(alternative)
        details = []
        for criterion in DEFAULT_WEIGHTS:
            current_value = float(a["components"][criterion])
            alternative_value = float(b["components"][criterion])
            weight = float(c["weights"][criterion])
            details.append({
                "criterion": criterion, "label": SCORE_LABELS[criterion], "weight": weight,
                "active": criterion not in c["excluded_criteria"],
                "exclusion_reason": c["excluded_criteria"].get(criterion),
                "current_normalized_score": current_value,
                "alternative_normalized_score": alternative_value,
                "current_contribution_points": 100 * weight * current_value,
                "alternative_contribution_points": 100 * weight * alternative_value,
                "delta_points": 100 * weight * (current_value - alternative_value),
            })
        meaningful = sorted(details, key=lambda x: -abs(x["delta_points"]))
        current_ids = [str(c["candidates"][j]["id"]) for j in current]
        alternate_ids = [str(c["candidates"][j]["id"]) for j in alternative]
        difference = 100 * (a["score"] - b["score"])
        tied = abs(difference) <= 1e-8
        station_current = station_buffer_preference(c, current)
        station_alternative = station_buffer_preference(c, alternative)
        station_advantage = (station_current["selected_eligible_count"] - station_alternative["selected_eligible_count"]
                             if station_current else 0)
        return {
            "scope": scope, "hub_count": len(current),
            "current_ids": current_ids, "alternative_ids": alternate_ids,
            "removed_ids": [x for x in current_ids if x not in alternate_ids],
            "added_ids": [x for x in alternate_ids if x not in current_ids],
            "current_objective_score": 100 * a["score"],
            "alternative_objective_score": 100 * b["score"],
            "objective_delta": difference, "delta_direction": "현재 조합 − 대안 조합",
            "criterion_deltas": details,
            "criterion_contribution_deltas": {x["criterion"]: x["delta_points"] for x in details},
            "key_drivers": [x for x in meaningful if abs(x["delta_points"]) > 1e-8][:3],
            "current_covered_sample_count": a["covered_n"],
            "alternative_covered_sample_count": b["covered_n"],
            "covered_sample_count_delta": a["covered_n"] - b["covered_n"],
            "current_mean_covered_distance_m": a["mean_distance_m"],
            "alternative_mean_covered_distance_m": b["mean_distance_m"],
            "weighted_score_tied": tied,
            **({"station_buffer_current_eligible_count": station_current["selected_eligible_count"],
                "station_buffer_alternative_eligible_count": station_alternative["selected_eligible_count"]}
               if station_current else {}),
            "explanation": (
                f"도달 가능한 역 500m 밖 거점 수를 먼저 비교했습니다. 현재 조합이 {station_advantage}곳 더 많습니다."
                if station_advantage > 0 else
                "가중점수가 동점입니다. 도달 표본수·도달 표본 평균거리·후보순서로 순위를 구분했습니다."
                if tied else f"동일한 거점 수에서 현재 조합의 가중점수가 대안보다 {abs(difference):.3f}점 {'높습니다' if difference > 0 else '낮습니다'}."
            ),
        }

    def _candidate_evidence(self, j: int, c: dict, individual: dict,
                            region_lookup: dict) -> dict:
        candidate = c["candidates"][j]
        row = copy.deepcopy(candidate)
        distances = c["distances"][:, j]
        reachable = np.isfinite(distances)
        n_total, n_covered = len(c["demands"]), individual["covered_n"]
        mean_all = float(np.mean(distances[reachable])) if reachable.any() else None
        coverage_pct = 100 * n_covered / n_total
        region = region_lookup.get(str(candidate.get("adm_cd", "")), {})

        def observed(*keys):
            value = _metric(candidate, *keys)
            if value is None:
                for key in keys:
                    if key in region:
                        value = region[key]
                        break
            if value is None:
                return None
            return _finite(value, keys[0])

        station_distance = observed("station_distance_m")
        slope = observed("slope_deg")
        local_social, local_price = _linked_social(candidate), _linked_price(candidate)
        price = local_price.get("price_per_m2_manwon") if local_price else observed("price_per_m2_manwon", "price_per_m2")
        older = local_social.get("elderly_pct") if local_social else observed("older_rate_pct", "elderly_pct")
        disability = (local_social.get("disability_pct") if local_social
                      else observed("registered_disability_rate_pct", "disabled_pct"))
        welfare = observed("recipient_rate_pct", "welfare_pct")
        gap = observed("station_gap_pct", "access_gap_pct", "station500_gap_pct")
        population = observed("registered_population", "registered_korean_population")
        vehicle_m = observed("vehicle_access_m")
        nearest_station = candidate.get("nearest_station_name") or _metric(candidate, "nearest_station_name")
        vehicle_constant = bool(np.ptp(c["vehicle_quality"]) <= 1e-12)
        price_ok = bool(c["price_reliable"][j])
        county_price = c['price_weight_basis']['source_granularity'] == 'county'
        n_price = (local_price["price_n_transactions"] if local_price
                   else int(c["price_n"][j]) if not county_price and c["price_n_known"][j] else None)
        normalized = {key: float(value) for key, value in individual["components"].items()}
        contributions = {key: 100 * c["weights"][key] * value for key, value in normalized.items()}
        single_score = 100 * individual["score"]
        raw_metrics = copy.deepcopy(candidate.get("metrics") or {})
        facts = {
            "total_sample_count": n_total, "covered_sample_count": n_covered,
            "coverage_pct": coverage_pct,
            "social_weighted_coverage_pct": 100 * normalized["demand"],
            "social_weighting_metrics": c["available_social_metrics"],
            "access_gap_weighted_coverage_pct": 100 * normalized["access_gap"],
            "reachable_sample_count": int(reachable.sum()),
            "unreachable_sample_count": int((~reachable).sum()),
            "outside_radius_sample_count": int((reachable & (distances > c["radius"])).sum()),
            "mean_network_distance_m": mean_all,
            "mean_covered_network_distance_m": individual["mean_distance_m"],
            "station_distance_m": station_distance, "nearest_station_name": nearest_station,
            "slope_deg": slope, "older_rate_pct": older,
            "registered_disability_rate_pct": disability, "recipient_rate_pct": welfare,
            "station_gap_pct": gap, "registered_korean_population": population,
            "price_per_m2_manwon": price, "price_n_transactions": n_price,
            "price_evaluation_granularity": c['price_weight_basis']['source_granularity'],
            "price_reliable": price_ok, "vehicle_access_m": vehicle_m,
            "vehicle_access_score": (float(c["vehicle_quality"][j])
                                     if "vehicle" not in c["excluded_criteria"] else observed("vehicle_access_score")),
        }

        def number(value, digits=1):
            return f"{value:,.{digits}f}" if value is not None and math.isfinite(value) else "미확인"

        coverage_text = (f"{c['radius']:.0f}m 보행망 반경에서 표본 {n_covered}/{n_total}개"
                         f"({coverage_pct:.1f}%) 연결; 나머지 {n_total - n_covered}개는 반경 밖 또는 미도달.")
        station_text = (f"기본 보행망 최근접역 {nearest_station or '미확인'} {number(station_distance, 0)}m; "
                        f"행정동 역500m 직선버퍼 공백 {number(gap)}%.")
        price_text = (f"법정동 아파트 단위가격 {number(price)}만원/㎡, n={n_price if n_price is not None else '미확인'}"
                      if price is not None else "법정동 아파트 가격 관측값 없음")
        if county_price:
            indicator = candidate['regional_context']['indicators']['price_per_m2_manwon']
            evaluation = (f"평가에는 시군구 아파트 단위가격 {number(indicator['value'])}만원/㎡ "
                          f"(거래 {indicator['n_transactions']}건) 적용")
            price_text = f"{price_text}. {evaluation}" if local_price else evaluation
        if "price" in c["excluded_criteria"]:
            price_text += "; 가격 기준 제외·가중치 재정규화"
        elif not price_ok:
            price_text += "; 가격평가 중립값 0.5 적용"
        terrain_text = f"후보 지형경사 {number(slope)}도; {price_text}."
        tradeoffs = [
            {"criterion": "sample_coverage", "label": "표본 이용권역과 남는 공백",
             "observation": coverage_text,
             "raw_values": {key: facts[key] for key in ["covered_sample_count", "total_sample_count", "coverage_pct",
                                                       "mean_network_distance_m", "mean_covered_network_distance_m"]},
             "advantage": f"{c['criterion_availability']['demand']['label']} {100 * normalized['demand']:.1f}%",
             "limitation": "실제 거주자 수·개인 통행수요가 아닌 주거도로 표본의 비교입니다."},
            {"criterion": "station_access", "label": "기존 역 접근성과 공간적 공백",
             "observation": station_text,
             "raw_values": {"nearest_station_name": nearest_station, "station_distance_m": station_distance,
                            "station_gap_pct": gap, "older_rate_pct": older,
                            "registered_disability_rate_pct": disability, "recipient_rate_pct": welfare},
             "advantage": (f"기존 역공백 가중 표본도달률 {100 * normalized['access_gap']:.1f}%"
                           if "access_gap" not in c["excluded_criteria"] else "역공백 평가 제외: 관측값 미확보 또는 비율 정의 불가"),
             "limitation": "최근접역 거리는 기본 보행망 기준이며, 면적 공백률은 인구 비율과 다릅니다."},
            {"criterion": "site_terrain_price", "label": "거점 지형과 지역가격의 상충",
             "observation": terrain_text,
             "raw_values": {"slope_deg": slope, "price_per_m2_manwon": price,
                            "price_n_transactions": n_price, "price_reliable": price_ok,
                            "vehicle_access_m": vehicle_m},
             "advantage": ((f"저경사 적합도 {100 * normalized['slope']:.1f}/100" if "slope" not in c["excluded_criteria"] else "경사 평가 제외")
                           + ", " + (f"가격참고 적합도 {100 * normalized['price']:.1f}/100" if "price" not in c["excluded_criteria"] else "가격 평가 제외")),
             "limitation": "DEM 지형경사와 지역 아파트 가격이며 개별 부지의 설계경사·매입비·임대료가 아닙니다."},
        ]
        row.update(
            single_score=single_score, score=single_score,
            score_basis="단독 후보의 동일 목적함수 점수. 선정 조합점수 objective_score와 별개.",
            raw_metrics=raw_metrics, metrics={**raw_metrics, **facts},
            **{key: facts[key] for key in ["covered_sample_count", "coverage_pct", "mean_network_distance_m",
                                          "mean_covered_network_distance_m", "reachable_sample_count"]},
            component_scores={key: 100 * value if key not in c["excluded_criteria"] else None
                              for key, value in normalized.items()},
            normalized_scores={key: value if key not in c["excluded_criteria"] else None
                               for key, value in normalized.items()}, weighted_contributions=contributions,
            contribution_details=[{"criterion": key, "label": SCORE_LABELS[key],
                                   "active": key not in c["excluded_criteria"],
                                   "exclusion_reason": c["excluded_criteria"].get(key),
                                   "normalized_score": normalized[key] if key not in c["excluded_criteria"] else None,
                                   "weight": c["weights"][key],
                                   "points": contributions[key]} for key in DEFAULT_WEIGHTS],
            reasons=[coverage_text, station_text, terrain_text], tradeoffs=tradeoffs,
            price_reliable=price_ok,
            pass_conditions={"vehicle_access": {
                "passed": bool(vehicle_m is not None and vehicle_m <= 0.1 and c["vehicle_quality"][j] >= 0.999),
                "label": "후보의 차량도로 노드 연결", "vehicle_access_m": vehicle_m,
                "discriminative": not vehicle_constant,
                "weighted_contribution_points": contributions["vehicle"],
                "limitation": "정차·회차 공간과 승하차 안전은 현장 확인이 필요합니다.",
            }},
            mean_network_distance_scope="유한한 실제 네트워크 거리인 전체 표본의 단순평균; 반경 밖 포함",
        )
        return row

    def optimize(self, payload: dict | None = None) -> dict:
        payload = copy.deepcopy(payload or {})
        if not isinstance(payload, dict):
            raise ValueError("입지탐색 조건은 객체여야 합니다.")
        c = self._prepare_context(payload)
        m = len(c["candidates"])
        k = _integer(payload.get("hub_count", 2), "거점 수", 1, min(MAX_HUB_COUNT, m))
        algorithm = payload.get("algorithm", "genetic")
        if algorithm not in {"genetic", "exact"}:
            raise ValueError("algorithm은 genetic 또는 exact여야 합니다.")
        seed = _integer(payload.get("seed", 42), "시드", 0, 2**32 - 1)
        population_size = _integer(payload.get("population", 60), "세대당 조합 수", 4, 300)
        generations = _integer(payload.get("generations", 60), "세대 수", 1, 300)
        combinations = math.comb(m, k)
        # Keep scalar ranks only. Full arrays are needed for the handful of
        # selected/counterfactual sets, not for every exact-search combination.
        cache: dict[tuple[int, ...], tuple] = {}
        station_eligible = c.get("station_buffer_eligible")
        objective_index = int(station_eligible is not None)

        def evaluate(indices: tuple[int, ...]) -> dict:
            return self._evaluate(indices, c)

        def metrics(indices: tuple[int, ...]) -> tuple:
            values = self._fitness_key(indices, evaluate(indices))[:3]
            return (int(station_eligible[list(indices)].sum()), *values) if station_eligible is not None else values

        def key(indices: tuple[int, ...]) -> tuple:
            if indices not in cache:
                cache[indices] = metrics(indices)
            return (*cache[indices], tuple(-j for j in indices))

        history = []
        rng = np.random.default_rng(seed)
        actual_algorithm = "greedy_swap" if combinations > EXACT_COMBINATION_LIMIT else algorithm
        validation: dict = {"combinations_total": combinations, "verified": False,
                            "algorithm": actual_algorithm, "requested_algorithm": algorithm}
        if actual_algorithm == "greedy_swap":
            best, checked = greedy_swap_site_sets(tuple(range(m)), k,
                                                   lambda batch: [metrics(columns) for columns in batch], 256)
            cache.update(checked)
            history.append({"generation": 0, "best": 100 * checked[best][objective_index],
                            "mean": 100 * math.fsum(value[objective_index] for value in checked.values()) / len(checked)})
            validation.update(combinations_checked=len(checked), ga_found_optimum=None, refined_by_exact=False)
        elif algorithm == "exact":
            best = max(itertools.combinations(range(m), k), key=key)
            history.append({"generation": 0, "best": 100 * evaluate(best)["score"],
                            "mean": 100 * math.fsum(value[objective_index] for value in cache.values()) / combinations})
            validation.update(verified=True, combinations_checked=combinations, ga_found_optimum=None,
                              refined_by_exact=False)
        else:
            wanted = min(population_size, combinations)
            population: set[tuple[int, ...]] = set()
            if wanted == combinations:
                population = set(itertools.combinations(range(m), k))
            else:
                # Initialization, crossover and mutation all operate on actual candidate IDs.
                while len(population) < wanted:
                    population.add(tuple(sorted(int(j) for j in rng.choice(m, size=k, replace=False))))
            for generation in range(generations + 1):
                ranked = sorted(population, key=key, reverse=True)
                best = ranked[0]
                history.append({"generation": generation, "best": 100 * cache[best][objective_index],
                                "mean": 100 * float(np.mean([cache[s][objective_index] for s in ranked]))})
                if generation == generations or wanted == combinations:
                    break
                elite_n = max(1, min(wanted, int(math.ceil(wanted * 0.10))))
                next_population = set(ranked[:elite_n])

                def tournament() -> tuple[int, ...]:
                    sampled = rng.choice(len(ranked), size=min(3, len(ranked)), replace=False)
                    return max((ranked[int(j)] for j in sampled), key=key)

                attempts = 0
                while len(next_population) < wanted:
                    attempts += 1
                    if attempts > wanted * 20:
                        child = tuple(sorted(int(j) for j in rng.choice(m, size=k, replace=False)))
                    else:
                        pool = sorted(set(tournament()) | set(tournament()))
                        child = tuple(sorted(int(j) for j in rng.choice(pool, size=k, replace=False)))
                        if rng.random() < 0.30:
                            available = [j for j in range(m) if j not in child]
                            if available:
                                genes = list(child)
                                genes[int(rng.integers(k))] = int(rng.choice(available))
                                child = tuple(sorted(genes))
                    next_population.add(child)
                population = next_population
            ga_best = best
            validation["ga_best_score"] = 100 * evaluate(ga_best)["score"]
            exact_best = max(itertools.combinations(range(m), k), key=key)
            found = (cache[ga_best][:objective_index] == cache[exact_best][:objective_index]
                     and abs(cache[ga_best][objective_index] - cache[exact_best][objective_index]) <= 1e-10)
            validation.update(verified=True, combinations_checked=combinations,
                              exact_best_score=100 * cache[exact_best][objective_index],
                              ga_found_optimum=found, refined_by_exact=not found)
            best = exact_best
        result = evaluate(best)
        selected_ids = [str(c["candidates"][j]["id"]) for j in best]
        # A national candidate must never acquire Dongjak values because an
        # unrelated classification code happens to match a local row.
        region_lookup = {}
        if not c["regional_mode"]:
            regions = self._load_regions()
            region_lookup = {str(row["adm_cd"]): row for row in regions.drop(columns="geometry").to_dict("records")}
        by_index = [self._candidate_evidence(j, c, evaluate((j,)), region_lookup) for j in range(m)]
        single_order = sorted(range(m), key=lambda j: key((j,)), reverse=True)
        for rank, j in enumerate(single_order, 1):
            by_index[j].update(rank=rank, single_rank=rank, selected=j in best)
        all_candidates = [by_index[j] for j in single_order]
        selected = [by_index[j] for j in best]
        top_single_comparison = (self._compare_sets(
            (single_order[0],), (single_order[1],), c, evaluate,
            "단독 후보 1위·2위 비교; 거점 수 1개로 고정") if m > 1 else None)
        same_size_sets = [s for s in cache if len(s) == k and s != best]
        runner_up = max(same_size_sets, key=key) if same_size_sets else None
        combination_comparison = (self._compare_sets(
            best, runner_up, c, evaluate,
            "전수검사한 동일 거점 수 조합 1위·2위" if validation["verified"]
            else "탐색한 동일 거점 수 조합 1위·2위") if runner_up is not None else None)
        for j in best:
            rest = tuple(index for index in best if index != j)
            other_covered = (np.min(c["distances"][:, rest], axis=1) <= c["radius"]
                             if rest else np.zeros(len(c["demands"]), dtype=bool))
            unique = evaluate((j,))["covered"] & ~other_covered
            by_index[j]["combination_role"] = {
                "unique_covered_sample_count": int(unique.sum()),
                "unique_covered_sample_ids": [str(c["demands"][i]["id"]) for i in np.flatnonzero(unique)],
                "explanation": f"다른 선정 거점과 겹치지 않는 {int(unique.sum())}개 표본출발점을 추가로 연결합니다.",
            }
            swaps = [tuple(sorted((*rest, other))) for other in range(m) if other not in best]
            replacement = max(swaps, key=key) if swaps else None
            by_index[j]["replacement_comparison"] = (self._compare_sets(
                best, replacement, c, evaluate,
                f"{by_index[j]['name']}만 다른 후보로 대체; 나머지 선정 거점 고정")
                if replacement is not None else None)
        # A high single-site rank need not enter the best multi-site set. Explain
        # that apparent contradiction by fixing inclusion of each omitted site
        # and finding the best remaining partners among the evaluated sets.
        evaluated_sets = [s for s in cache if len(s) == k]
        for j in range(m):
            if j in best:
                by_index[j]["inclusion_penalty_points"] = 0.0
                continue
            forced = [s for s in evaluated_sets if j in s]
            if forced:
                forced_best = max(forced, key=key)
                comparison = self._compare_sets(
                    best, forced_best, c, evaluate,
                    "이 후보를 반드시 포함한 최선 조합과 비교; 전체 거점 수는 동일"
                    if validation["verified"] else "이 후보를 포함한 탐색된 조합과 비교; 전체 거점 수는 동일")
                by_index[j]["inclusion_comparison"] = comparison
                by_index[j]["inclusion_penalty_points"] = comparison["objective_delta"]
        # Equal single-site coverage does not imply equal multi-site coverage:
        # two equally sized sets can overlap differently. Only intrinsic site
        # quality constants can be identified from single candidates here.
        constant_criteria = [criterion for criterion in ("slope", "price", "vehicle")
                             if criterion not in c["excluded_criteria"]
                             and np.ptp([evaluate((j,))["components"][criterion] for j in range(m)]) <= 1e-12]
        constant_details = [{"criterion": criterion, "label": SCORE_LABELS[criterion],
                             "weight": c["weights"][criterion],
                             "constant_normalized_value": evaluate((0,))["components"][criterion],
                             "constant_contribution_points": 100 * c["weights"][criterion] * evaluate((0,))["components"][criterion],
                             "interpretation": "모든 단독 후보에서 값이 같아 단독 후보 순위를 구분하지 않습니다."}
                            for criterion in constant_criteria]
        coverage_features, connection_features = [], []
        active = (c["raw"].get("active_mobility") == c["mobility"]
                  or c["raw"].get("active_condition") == "ice")
        route_sets = (c["raw"].get("wheelchair_candidate_routes", {})
                      if c["mobility"] == "wheelchair" and not active
                      else c["raw"].get("candidate_routes", {}))
        selected_distances = c["distances"][:, best]
        for i, demand in enumerate(c["demands"]):
            local = int(np.argmin(selected_distances[i]))
            candidate_index = best[local]
            distance = float(selected_distances[i, local])
            covered = bool(result["covered"][i])
            lon, lat = _finite(demand.get("lon"), "출발점 경도"), _finite(demand.get("lat"), "출발점 위도")
            props = {"id": str(demand["id"]), "name": demand.get("name", demand.get("adm_name", str(demand["id"]))),
                     "covered": covered, "nearest_candidate_id": str(c["candidates"][candidate_index]["id"]),
                     "network_distance_m": distance if math.isfinite(distance) else None,
                     "sample_weight": float(c["demand_weights"][i]), "population": None,
                     "basis": "실제 주거도로 표본출발점; 개별 거주자 수가 아님"}
            if c["demand_weight_basis"].get("priority"):
                props["priority_weighted"] = bool(c["priority_origins"][i])
                props["priority_qualifying"] = bool(c["qualifying_origins"][i])
            coverage_features.append({"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
                                      "properties": props})
            if covered:
                route = route_sets.get(props["nearest_candidate_id"], {}).get(str(demand["id"]))
                if route:
                    geometry = route.get("geometry") if route.get("type") == "Feature" else route
                    if geometry and geometry.get("type") in {"LineString", "MultiLineString"}:
                        connection_features.append({"type": "Feature", "geometry": geometry,
                                                    "properties": props})
        assumptions = list(c["raw"].get("assumptions") or []) + [
            "후보는 실제 도로 노드 기반의 현장조사 후보이며 유휴공간·소유권·임대 가능성이 확인된 건물이 아닙니다.",
            "도달률은 실제 주거도로 표본출발점의 시나리오 도달률이며 주민 수나 이동약자 수의 도달률이 아닙니다.",
            "사회 가중치는 모든 표본에서 비교 가능한 관측지표를 정규화하고, 설정 비중을 적용한 평균에 1을 더합니다. 적용할 지표가 없으면 기본 표본가중치를 사용합니다.",
            "수급률과 등록장애율은 독립 인구가 아니므로 인원을 합산하지 않습니다.",
            "거점까지 최소 네트워크 거리로 출발점마다 한 번만 편익을 산정하여 중복 권역을 중복 계산하지 않습니다.",
            "주택가격은 지역 아파트 실거래 단위가격으로 개별 유휴공간의 임대료·매입비가 아닙니다.",
            "가격·표본수 미확보 후보가 있으면 가격 기준을 전체 비교에서 제외하고 가중치를 재정규화합니다. 실제 관측가격의 n<30만 0.5 보호규칙을 적용하며, 30건은 탐색용 설정으로 대표성 보증이 아닙니다.",
            "면적 기반 역 500m 직선버퍼 공백은 실보행 거리나 인구 비율과 구분합니다.",
            "경사·가격의 적합도는 현재 후보집합 내부의 최소·최대값 정규화에 따른 상대 비교입니다.",
        ]
        assumptions.extend(f"제외 기준 {key}: {reason}." for key, reason in c["excluded_criteria"].items())
        if c["regional_mode"]:
            assumptions.append("동작구의 포장 통계를 이 지역의 후보·표본에 대입하지 않습니다. 시군구 집계가 제공되면 해당 집계단위의 참고지표이며 동별·개인별 분포가 아닙니다.")
        if c['demand_mode'] == 'county_weighted':
            assumptions.append('같은 연도와 출처의 시군구 지표로 기본 사회가중치를 계산합니다.')
        priority = c["demand_weight_basis"].get("priority")
        if priority and priority["used_in_objective"]:
            assumptions.append(f'관측된 행정동 사회지표가 높고 관측된 법정동 가격이 낮은 구역의 출발점에는 표본 가중치를 {priority["multiplier"]:g}배 적용합니다. 행정동에 고령자료만 있는 곳의 사회지표는 고령 비율입니다.')
        if c['price_weight_basis']['source_granularity'] == 'county':
            assumptions.append('동일 기간·출처의 시군구 아파트 단위가격으로 비교합니다. 같은 시군구의 후보에는 같은 가격 점수를 적용합니다.')
        if payload.get("condition", "normal") != "normal":
            assumptions.append("입지탐색은 보행거리·관측 지형·사회통계 기준입니다. 폭염·결빙의 인체 영향 또는 기후별 거리 변화를 예측한 결과가 아닙니다.")
        if not connection_features:
            assumptions.append("요청 이동조건에 맞는 실제 연결 경로 형상이 제공되지 않아 연결선을 만들지 않았습니다.")
        if np.ptp(c["vehicle_quality"]) <= 1e-12:
            assumptions.append("이번 후보들의 차량 접근 적합도가 동일하여 차량 기준은 후보 간 순위를 구분하지 않습니다.")
        station_preference = station_buffer_preference(c, best)
        if station_preference:
            assumptions.append("표본에 도달할 수 있고 역 대표좌표에서 직선거리 500m 밖임이 확인된 거점 수를 먼저 최대화합니다. 그 수가 같은 조합끼리 기존 평가점수를 비교합니다.")
        scope = "현재 후보집합과 지정 목적함수 안의 전수검사 최적 조합" if validation["verified"] else "유전알고리즘 입지 탐색 결과(전역최적 미검증)"
        return _native({
            "selected": selected, "candidates": all_candidates, "selected_ids": selected_ids,
            "coverage": {"type": "FeatureCollection", "features": coverage_features},
            "connections": {"type": "FeatureCollection", "features": connection_features},
            "objective_score": round(100 * result["score"], 6),
            "objective_score_basis": "선정된 전체 거점 조합의 점수; 후보 단독 single_score와 별개",
            "component_scores": {a: round(100 * b, 6) if a not in c["excluded_criteria"] else None
                                 for a, b in result["components"].items()},
            "weighted_contributions": {a: 100 * c["weights"][a] * b for a, b in result["components"].items()},
            "top_single_comparison": top_single_comparison,
            "combination_comparison": combination_comparison,
            "weights": c["weights"], "effective_weights": c["weights"],
            "requested_weights": c["requested_weights"],
            "criterion_availability": c["criterion_availability"], "demand_mode": c["demand_mode"],
            "demand_weight_basis": c["demand_weight_basis"],
            **({"station_buffer_preference": station_preference} if station_preference else {}),
            "price_weight_basis": c["price_weight_basis"],
            "excluded_criteria": c["excluded_criteria"],
            "available_social_metrics": c["available_social_metrics"],
            "missing_social_metrics": c["missing_social_metrics"],
            "history": history, "validation": validation,
            "coverage_metrics": {"covered_sample_points": result["covered_n"],
                                 "total_sample_points": len(c["demands"]),
                                 "sample_coverage_pct": round(100 * result["covered_n"] / len(c["demands"]), 4),
                                 "social_weighted_sample_coverage_pct": round(100 * result["components"]["demand"], 4),
                                 "mean_covered_network_distance_m": result["mean_distance_m"],
                                 **({"covered_priority_origin_count": int((result["covered"] & c["priority_origins"]).sum()),
                                     "covered_qualifying_origin_count": int((result["covered"] & c["qualifying_origins"]).sum())}
                                    if priority else {})},
            "summary": f"{m}개 실제 도로 후보 중 {k}개를 선정했습니다. {len(c['demands'])}개 표본출발점 중 {result['covered_n']}개가 네트워크 보행반경 {c['radius']:.0f}m 안에 있습니다.",
            "method": {"algorithm": actual_algorithm, "scope": scope, "seed": seed,
                       "population": population_size, "generations_requested": generations,
                       "generations_executed": history[-1]["generation"],
                       "formula": "조합점수=100×Σ(정규화 가중치×기준값). 도달 기준은 각 출발점에서 선정 후보까지 최소 네트워크거리≤반경.",
                       "criteria": SCORE_LABELS,
                       "active_criteria": [key for key in DEFAULT_WEIGHTS if c["criterion_availability"][key]["used"]],
                       "criterion_availability": c["criterion_availability"],
                       "effective_weights": c["weights"], "demand_mode": c["demand_mode"],
                       "demand_weight_basis": c["demand_weight_basis"],
                       "price_weight_basis": c["price_weight_basis"],
                       "excluded_criteria": c["excluded_criteria"],
                       "available_social_metrics": c["available_social_metrics"],
                       "missing_social_metrics": c["missing_social_metrics"],
                       "missing_data_rule": "누락 관측값은 0·0.5로 대입하지 않음. 해당 기준의 가중치를 0으로 제외한 뒤 남은 요청 가중치의 합으로 재정규화. 일부 후보만 누락해도 그 기준을 전체 비교에서 제외하여 점수 기준을 통일.",
                       "demand_weighting_mode": ("local_priority_weighted" if c["priority_origins"].any()
                                                 else "observed_social_indicators" if any(c["demand_weight_basis"]["social_weights"]["effective"].values())
                                                 else "base_sample_weights_only"),
                       "score_scopes": {"candidate_single_score": "한 후보만 설치한 경우의 동일 목적함수 점수",
                                        "combination_objective_score": "선정한 k개 후보의 중복 없는 표본 도달편익과 평균 부지 적합도의 점수",
                                        "rank": ("역 500m 밖에서 표본에 도달하는 후보를 우선한 뒤 단독점수로 비교"
                                                 if station_preference else "단독점수·도달 표본수·도달 표본 평균거리·후보순서에 따른 순위")},
                       "candidate_selection_explanation": "단독순위와 조합선정은 다를 수 있습니다. 미선정 후보는 해당 후보를 반드시 포함한 동일 거점 수 조합과 비교합니다.",
                       "non_discriminating_criteria": constant_criteria,
                       "non_discriminating_details": constant_details,
                       "vehicle_role": "후보 차량도로 연결은 통과조건으로 표시. 값이 모두 같으면 순위 변별력이 없으며 기본 가중치는 0입니다.",
                       "evidence_definitions": {"covered_sample_count": "반경 안의 유한 네트워크 거리 표본 수",
                                                "coverage_pct": "covered_sample_count / 전체 표본 수 × 100",
                                                "mean_network_distance_m": "유한 네트워크 거리의 전체 표본 단순평균(반경 밖 포함)",
                                                "mean_covered_network_distance_m": "반경 내 양의 가중치를 가진 표본의 사회가중 평균거리",
                                                "weighted_contributions": "각 기준 정규화값×사용자 가중치×100; 합은 해당 점수와 일치",
                                                "station_distance_m": "기본 보행망의 최근접역 거리; 기후·휠체어 제한별 재계산 값이 아님"},
                       "criteria_formulas": {
                           "social_weight": "q_i=기본표본가중치×[1+Σ(사회지표 적용비중×정규화 관측값)]"
                                            + (f"; 고사회지표·저가격 조건 충족 시 {priority['multiplier']:g}배"
                                               if priority and priority['multiplier'] > 1 else ""),
                           "covered": "c_i=1[min_j∈선정후보(network_distance_ij)≤radius_m]",
                           "demand": "Σ(q_i×c_i)/Σq_i",
                           "access_gap": "Σ(q_i×역500m면적공백률_i×c_i)/Σ(q_i×역500m면적공백률_i)",
                           "slope": "선정 후보의 mean[1−norm(후보 지형경사)]",
                           "price": "모든 후보 가격·표본수 확보시 mean[1−norm(지역 단위가격)]; 실제가격 n<30은 0.5, 미확보는 기준 제외",
                           "vehicle": "선정 후보의 mean[GIS 차량접근적합도]; 미제공시 max(0,1−차량도로거리/300m)",
                       },
                       "tie_break": "가중점수 → 도달 표본수 → 도달 표본의 가중평균거리 → 후보순서",
                       "normalization": "고령·장애·수급 및 후보 경사·가격은 관측집합 내 min-max. 일정한 값은 0.5. 차량 입력 적합도는 0~1.",
                       "price_rule": "가격·표본수 미확보 후보가 있으면 가격 기준 제외·가중치 재정규화. 모두 관측됐을 때 n≥30만 상대 정규화하고 관측가격 n<30은 0.5 보호값.",
                       "algorithm_operations": (
                           "후보를 한 곳씩 추가한 뒤 한 자리 교체를 최대 8회 반복"
                           if actual_algorithm == "greedy_swap" else
                           "중복 없는 후보 조합 전체 비교" if actual_algorithm == "exact" else
                           "3개체 토너먼트 선택, 합집합 교차, 30% 돌연변이, 상위 10% 보존 후 전수 확인"),
                       "optimality": "50,000개 이하 조합은 전수검사하고, 그보다 큰 조합은 평가한 후보 중 최선의 결과를 제시합니다."},
            "assumptions": list(dict.fromkeys(assumptions)), "sources": c["raw"].get("sources", []),
            "network_stats": c["raw"].get("network_stats", {}),
        })

    def recommend(self, payload: dict | None = None) -> dict:
        """Secondary route comparison; this is a public rule, not a learned model."""
        payload = copy.deepcopy(payload or {})
        bootstrap = self.gis.bootstrap()
        hubs = bootstrap.get("hubs") or []
        requested = payload.get("candidate_hub_ids") or payload.get("hub_ids")
        if requested:
            requested = {str(x) for x in requested}
            hubs = [h for h in hubs if str(h["id"]) in requested]
            unknown = requested.difference(str(h["id"]) for h in hubs)
            if unknown:
                raise ValueError("알 수 없는 후보 ID: " + ", ".join(sorted(unknown)))
        route_id = payload.get("recommend_route", "integrated")
        if route_id not in {"integrated", "hub_drt"}:
            raise ValueError("추천 비교경로는 integrated 또는 hub_drt여야 합니다.")
        recommendations = []
        for hub in hubs:
            query = copy.deepcopy(payload)
            query["hub_ids"] = [str(hub["id"])]
            analysis = self.gis.analyze(query)
            routes = analysis.get("routes") or []
            if isinstance(routes, dict):
                routes = [dict(v, id=k) for k, v in routes.items()]
            by_id = {r["id"]: r for r in routes}
            selected = by_id.get(route_id, {})
            baseline = by_id.get("baseline", {})
            metrics = selected.get("metrics") or {}
            baseline_metrics = baseline.get("metrics") or {}
            reachable = bool(selected.get("reachable"))
            if reachable:
                outdoor = _finite(metrics.get("outdoor_min"), "실외노출시간")
                total = _finite(metrics.get("total_min"), "전체이동시간")
                if min(outdoor, total) < 0:
                    raise ValueError("GIS 분석의 이동시간이 음수입니다.")
                reason = f"실외노출 {outdoor:.1f}분, 전체이동 {total:.1f}분인 GIS 경로입니다."
            else:
                outdoor = total = math.inf
                reason = "입력한 이동 조건에서 이 거점을 경유하는 도달 가능 경로를 찾지 못했습니다."
            savings = None
            delta = None
            if reachable and baseline.get("reachable"):
                savings = _finite(baseline_metrics.get("outdoor_min"), "기준 실외시간") - outdoor
                delta = total - _finite(baseline_metrics.get("total_min"), "기준 총시간")
            recommendations.append({"hub_id": str(hub["id"]), "name": hub["name"],
                                    "reachable": reachable, "route_id": route_id,
                                    "score": None, "rank": None, "reason": reason,
                                    "metrics": {**metrics, "outdoor_savings_min": savings,
                                                "total_change_min": delta, "baseline": baseline_metrics},
                                    "warnings": selected.get("warnings", []),
                                    "_sort": (not reachable, outdoor, total, str(hub["id"]))})
        recommendations.sort(key=lambda x: x["_sort"])
        rank = 0
        for row in recommendations:
            row.pop("_sort")
            if row["reachable"]:
                rank += 1
                row["rank"] = row["score"] = rank
        return _native({"recommendations": recommendations,
                        "method": "도달 가능 → 실외노출시간 짧음 → 전체이동시간 짧음 순서의 실제 GIS 경로 비교.",
                        "score_definition": "score는 1부터 시작하는 비교순위입니다. 0~100 예측점수가 아니며 낮을수록 우선입니다.",
                        "scope": f"{route_id} 경로, 현재 출발·목적지 및 이동·기후 설정에 한정한 비교.",
                        "limitations": ["거점 경유가 기준 경로보다 유리하다고 전제하지 않습니다. 기준 대비 시간 차이를 함께 확인하세요.",
                                        "지역유형 KMeans와 별개인 공개 순서규칙입니다.",
                                        "후보 공간의 실제 공실 여부·운영시간·사용권은 현장조사가 필요합니다."]})
