
"""Local research prototype for climate-resilient hub site selection."""
from __future__ import annotations

import copy
import json
import logging
import math
import threading
import time
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Path as ApiPath
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ConfigDict, model_validator

ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger("climategis")
_engine: Any = None
_ai: Any = None
_engine_lock = threading.RLock()
_startup_error: str | None = None
_started_at = time.time()
_area_service: Any = None
_planning_service: Any = None
_journey_service: Any = None


def planning():
    global _planning_service
    with _engine_lock:
        if _planning_service is None:
            from planning_service import PlanningService
            _planning_service = PlanningService()
        return _planning_service


def journeys():
    global _journey_service
    with _engine_lock:
        if _journey_service is None:
            from journey_service import JourneyService
            _journey_service = JourneyService()
        return _journey_service


def areas():
    global _area_service
    with _engine_lock:
        if _area_service is None:
            from area_service import AreaService
            _area_service = AreaService(ROOT, engines)
        return _area_service


def clean_json(value: Any) -> Any:
    """Keep missing metrics null; never manufacture zero-valued successful results."""
    if isinstance(value, dict):
        return {str(k): clean_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(v) for v in value]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if hasattr(value, "item"):
        return clean_json(value.item())
    if isinstance(value, Path):
        return str(value)
    return value


def engines() -> tuple[Any, Any]:
    global _engine, _ai, _startup_error
    with _engine_lock:
        if _engine is None:
            try:
                from gis_engine import GISEngine
                from ai_engine import AIEngine
                _engine = GISEngine(ROOT / "data")
                _ai = AIEngine(_engine)
                _startup_error = None
            except Exception as exc:
                _engine = None
                _ai = None
                _startup_error = str(exc)
                LOGGER.exception("Engine initialization failed")
                raise HTTPException(503, "공간자료를 준비하지 못했습니다. 실행 로그와 data 폴더를 확인하세요.") from exc
        return _engine, _ai


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        engines()
    except HTTPException:
        pass
    yield


app = FastAPI(
    title="GIS 입지 분석",
    version="4.4.0",
    description="공개 공간자료를 이용한 전국 기후대응 거점 입지 분석 도구",
    lifespan=lifespan,
    docs_url="/api/docs",
    redoc_url=None,
)
app.add_middleware(GZipMiddleware, minimum_size=1200)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


class Weights(BaseModel):
    model_config = ConfigDict(extra="forbid")
    demand: float = Field(.40, ge=0, le=1)
    access_gap: float = Field(.30, ge=0, le=1)
    slope: float = Field(.20, ge=0, le=1)
    price: float = Field(.10, ge=0, le=1)
    vehicle: float = Field(.0, ge=0, le=1)

    @model_validator(mode="after")
    def validate_sum(self):
        if sum(self.model_dump().values()) <= 0:
            raise ValueError("가중치를 한 항목 이상 설정하세요.")
        return self


class ClimateConditions(BaseModel):
    condition: Literal['normal', 'heat', 'ice'] = 'normal'
    mobility: Literal['standard', 'slow', 'wheelchair'] = 'standard'
    heat_speed_factor: float = Field(.8, gt=0, le=1)
    ice_speed_factor: float = Field(1, gt=0, le=1)
    slow_speed_factor: float = Field(.6, gt=0, le=1)
    wheelchair_speed_mps: float = Field(.85, gt=0, le=2)
    wheelchair_max_slope_deg: float | None = Field(None, gt=0, lt=90)
    ice_restriction: Literal['none', 'steep', 'north_facing_steep'] = 'north_facing_steep'
    ice_slope_threshold_deg: float = Field(10, gt=0, lt=90)
    ice_north_halfwidth_deg: float = Field(45, ge=0, le=180)
    ice_missing_aspect_policy: Literal['retain', 'exclude'] = 'retain'
    max_abs_grade: float | None = Field(None, gt=0)


class OptimizeRequest(ClimateConditions):
    model_config = ConfigDict(extra="ignore")
    hub_count: int = Field(1, ge=1, le=10)
    radius_m: float = Field(500, ge=100, le=1500)
    weights: Weights = Field(default_factory=Weights)
    algorithm: Literal["genetic", "exact"] = "genetic"
    seed: int = Field(42, ge=0, le=2_147_483_647)
    population: int = Field(60, ge=12, le=160)
    generations: int = Field(60, ge=1, le=150)
    area_id: str = Field('dongjak', min_length=1, max_length=100, pattern=r'^[A-Za-z0-9_.-]+$')
    selection_strategy: Literal['scenario', 'robust'] = 'scenario'
    travel_mode: Literal['distance', 'time'] = 'distance'
    threshold_min: float = Field(10, ge=1, le=60)
    transit_mode: Literal['rail', 'combined'] = 'rail'
    transit_walk_min: float = Field(5, ge=1, le=30)
    prefer_outside_station_500m: bool = False
    older_demand_weight: float = Field(1, ge=0, le=1)
    disability_demand_weight: float = Field(1, ge=0, le=1)
    welfare_demand_weight: float = Field(1, ge=0, le=1)
    priority_demand_multiplier: float = Field(2, ge=1, le=5)

    @model_validator(mode='after')
    def robust_uses_time(self):
        if self.selection_strategy == 'robust':
            self.travel_mode = 'time'
        return self


class VerificationRequest(OptimizeRequest):
    reference_candidate_ids: list[str] | None = Field(None, max_length=10)


AreaID = Annotated[str, Field(min_length=1, max_length=100, pattern=r'^[A-Za-z0-9_.-]+$')]
JourneyPointID = Annotated[str, Field(min_length=1, max_length=160)]


class JourneyRequest(ClimateConditions):
    model_config = ConfigDict(extra="forbid")
    area_id: AreaID = 'dongjak'
    origin_id: JourneyPointID
    destination_id: JourneyPointID
    hub_ids: list[JourneyPointID] = Field(default_factory=list, max_length=10)
    drt_wait_min: float = Field(8, ge=0, le=90)
    hub_drt_wait_min: float = Field(8, ge=0, le=90)
    hub_open: bool = True
    drt_speed_kmh: float = Field(18, ge=5, le=60)
    journey_transit_mode: Literal['combined', 'bus', 'rail', 'mixed'] = 'combined'
    bus_wait_policy: Literal['published_headway', 'fixed'] = 'published_headway'
    bus_headway_period: Literal['weekday_offpeak', 'weekday_peak', 'holiday'] = 'weekday_offpeak'
    transit_wait_min: float = Field(7, ge=0, le=90)
    rail_wait_min: float = Field(5, ge=0, le=90)
    regional_bus_speed_kmh: float = Field(18, ge=5, le=60)


class AreaLoadRequest(BaseModel):
    lat: float = Field(..., ge=32.5, le=39.0)
    lon: float = Field(..., ge=124.0, le=132.1)
    radius_m: float = Field(1200, ge=500, le=2000)
    region_name: str | None = Field(None, max_length=180)
    region_code: str | None = Field(None, max_length=40)


class Origin(BaseModel):
    lon: float = Field(..., ge=126, le=128)
    lat: float = Field(..., ge=37, le=38)


class RouteSettings(BaseModel):
    wait_min: float = Field(8, ge=0, le=60)
    hub_open: bool = True
    ice_slope_deg: float = Field(10, ge=0, le=35)


class RouteRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    origin: Origin
    destination_id: str = Field(..., min_length=1, max_length=120)
    condition: Literal["normal", "heat", "ice"] = "normal"
    mobility: Literal["standard", "slow", "wheelchair"] = "standard"
    hub_ids: list[str] = Field(default_factory=list, max_length=40)
    settings: RouteSettings = Field(default_factory=RouteSettings)


@app.get("/", include_in_schema=False)
def index():
    path = ROOT / "static" / "control.html"
    if not path.exists():
        raise HTTPException(503, "화면 파일을 준비 중입니다.")
    return FileResponse(path, headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    path = ROOT / "static" / "favicon.svg"
    if path.exists():
        return FileResponse(path, media_type="image/svg+xml")
    return Response(status_code=204)


@app.get("/preview", include_in_schema=False)
def preview():
    return FileResponse(ROOT / "static" / "control.html", headers={"Cache-Control": "no-cache"})


@app.get('/national-preview', include_in_schema=False)
def national_preview():
    return FileResponse(ROOT / 'static' / 'control.html', headers={'Cache-Control':'no-cache'})


@app.get("/api/health")
def health():
    return {
        "status": "ok" if _engine is not None and _ai is not None else "initializing",
        "version": app.version,
        "uptime_seconds": round(time.time() - _started_at, 1),
        "app_id": "climategis-studio",
        "ui_profile": "public",
        "photo_feature": False,
        "external_ai_key_required": False,
        "features": ['directed_slope_time', 'climate_scenarios', 'bus_shelter_layers', 'weight_sensitivity',
                     'robust_fixed_sites', 'end_to_end_journeys', 'multimodal_transit', 'bus_operating_data', 'multi_hub_selection', 'regional_observed_layers'],
        "engine_error": _startup_error,
    }


@app.get("/api/bootstrap")
def bootstrap(area_id: str = 'dongjak'):
    try:
        gis, _ = areas().engines(area_id)
    except (KeyError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(404, '지역 없음') from exc
    result = clean_json(gis.bootstrap())
    result.setdefault("project", {})
    if area_id == 'dongjak':
        result["project"].update({
        "name": "동작구 · 상도–흑석 생활권",
        "title": "기후적응 거점 입지 분석",
        "scope": "공공도로와 생활권 지표를 바탕으로 한 유휴공간 조사 후보지 탐색",
        "vacancy_verified": False,
        })
    result['area_id'] = area_id
    result.setdefault("capabilities", {}).update({
        "optimization": True,
        "genetic_algorithm": True,
        "exact_comparison": True,
        "robust_fixed_sites": True,
        "max_hub_count": 10,
        "regional_clustering": True,
        "field_photo": False,
        "offline_map": True,
    })
    return result


@lru_cache(maxsize=8)
def optimize_cached(serialized: str) -> dict:
    request = json.loads(serialized)
    try:
        gis, ai = areas().engines(request.get('area_id'))
    except (KeyError, FileNotFoundError) as exc:
        raise ValueError('지역 없음') from exc
    legacy = (request.get('travel_mode', 'distance') == 'distance'
              and request.get('selection_strategy', 'scenario') == 'scenario'
              and request.get('condition', 'normal') == 'normal'
              and request.get('mobility', 'standard') == 'standard'
              and request.get('transit_mode', 'rail') == 'rail')
    result = ai.optimize(request) if legacy else planning().optimize(gis, ai, request)
    from analysis_snapshot import analysis_snapshot
    result["analysis_snapshot"] = analysis_snapshot(gis, request, result, app.version)
    return clean_json(result)


@app.get('/api/support/{area_id}')
def support_layers(area_id: str):
    try:
        gis, _ = areas().engines(area_id)
        return clean_json(planning().support(gis, area_id))
    except (KeyError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(404, '지역 없음') from exc


@app.post('/api/planning/compare')
def compare_planning(request: OptimizeRequest):
    return _planning_comparison(request)


@app.post('/api/planning/verify')
def verify_planning(request: VerificationRequest):
    return _planning_comparison(request, verification_only=True)


def _planning_comparison(request: OptimizeRequest, *, verification_only=False):
    try:
        gis, ai = areas().engines(request.area_id)
        return clean_json(planning().compare(gis, ai, request.model_dump(), verification_only=verification_only))
    except (KeyError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception('Planning comparison failed')
        raise HTTPException(500, '조건 비교 중 오류가 발생했습니다.') from exc


@app.get('/api/journeys/{area_id}/options')
def journey_options(area_id: Annotated[str, ApiPath(min_length=1, max_length=100, pattern=r'^[A-Za-z0-9_.-]+$')]):
    try:
        gis, _ = areas().engines(area_id)
        return clean_json(journeys().options(gis, area_id))
    except (KeyError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(404, '지역 없음') from exc


@app.post('/api/journeys/compare')
def compare_journeys(request: JourneyRequest):
    try:
        gis, _ = areas().engines(request.area_id)
        return clean_json(journeys().compare(gis, request.model_dump()))
    except FileNotFoundError as exc:
        raise HTTPException(404, '지역 없음') from exc
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception('Journey comparison failed')
        raise HTTPException(500, '선택한 여정을 계산하지 못했습니다.') from exc


@app.get('/api/regions/search')
def region_search(q: str):
    try:
        return {'results': areas().searcher.search(q)}
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        LOGGER.exception('Region search failed')
        raise HTTPException(502, '지역 검색 연결 실패') from exc


@app.post('/api/areas/load')
def area_load(request: AreaLoadRequest):
    try:
        return areas().submit(request.model_dump())
    except ValueError as exc:
        raise HTTPException(429, str(exc)) from exc


@app.get('/api/jobs/{job_id}')
def area_job(job_id: str):
    try:
        return clean_json(areas().job(job_id))
    except KeyError as exc:
        raise HTTPException(404, '작업 없음') from exc


@app.get('/api/areas/{area_id}/overview')
def area_overview(area_id: str):
    try:
        return JSONResponse(areas().manager().district_overview(area_id))
    except (KeyError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(404, '지역 없음') from exc


@app.get('/api/areas/{area_id}')
def area_bundle(area_id: str):
    try:
        return JSONResponse(clean_json(areas().bundle(area_id)))
    except (KeyError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(404, '지역 없음') from exc


@app.post("/api/optimize")
def optimize(request: OptimizeRequest):
    payload = request.model_dump()
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    try:
        return copy.deepcopy(optimize_cached(encoded))
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        LOGGER.exception("Optimization failed")
        raise HTTPException(500, "후보지 탐색 중 오류가 발생했습니다. 조건을 확인하고 다시 실행하세요.") from exc


@app.get("/api/ai/clusters")
def clusters(area_id: str = 'dongjak'):
    _, ai = areas().engines(area_id)
    try:
        return clean_json(ai.clusters({'area_id': area_id}))
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        LOGGER.exception("Clustering failed")
        raise HTTPException(500, "지역 유형을 계산하지 못했습니다.") from exc


@app.post("/api/analyze")
def analyze(request: RouteRequest):
    gis, _ = engines()
    try:
        return clean_json(gis.analyze(request.model_dump()))
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    except Exception as exc:
        LOGGER.exception("Route analysis failed")
        raise HTTPException(500, "선택한 조건의 경로를 계산하지 못했습니다.") from exc


@app.post("/api/ai/recommend")
def recommend(request: RouteRequest):
    _, ai = engines()
    try:
        return clean_json(ai.recommend(request.model_dump()))
    except (KeyError, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc


@app.post("/api/export/geojson")
def export_geojson(request: OptimizeRequest):
    result = optimize(request)
    features = []
    for rank, item in enumerate(result.get("selected", []), 1):
        lon, lat = item.get("lon"), item.get("lat")
        if lon is None or lat is None:
            continue
        properties = {k: v for k, v in item.items() if k not in {"geometry", "connections"}}
        properties["rank"] = rank
        properties["vacancy_status"] = "공실 미확인 · 유휴공간 조사 후보지"
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": properties,
        })
    fc = {
        "type": "FeatureCollection",
        "name": "유휴공간 조사 후보지",
        "features": features,
        "selection_conditions": request.model_dump(),
        "method": result.get("method"),
        "validation": result.get('validation'),
        "summary": result.get("summary"),
        "sources": result.get('sources', areas().engines(request.area_id)[0].bootstrap().get("sources", [])),
        "coverage_metrics": result.get('coverage_metrics'),
        "station_buffer_preference": result.get('station_buffer_preference'),
        "analysis_snapshot": result.get("analysis_snapshot"),
        "assumptions": result.get('assumptions', []),
        "data_quality": result.get('data_quality', {}),
    }
    if 'robust' in result:
        fc['robust'] = result['robust']
    return JSONResponse(
        clean_json(fc),
        headers={"Content-Disposition": 'attachment; filename="hub-candidates.geojson"'},
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8096, log_level="info")

