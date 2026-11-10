"""Bounded, cached acquisition of actual Korean local GIS from OSM.

The requested rectangle is a study extent, not an administrative boundary. Social
and housing observations are deliberately absent until a separately verified
statistics service attaches observations at their original spatial granularity.
"""
from __future__ import annotations

from pathlib import Path
from datetime import datetime, timezone
import base64
import hashlib
import io
import json
import math
import pickle
import threading
import time
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import networkx as nx
import numpy as np
import requests
from PIL import Image
from pyproj import Transformer
from scipy.spatial import cKDTree
from shapely import area as geometry_area, box as geometry_box, intersection as geometry_intersection
from shapely.geometry import Point, Polygon, LineString, box, mapping, shape
from shapely.ops import transform as geometry_transform, unary_union

from gis_engine import GISEngine
from gis_layers import enrich_analysis_layers
from neighborhood_layers import enrich_neighborhood_map, link_neighborhood_points
from urban_support_data import dem_gradients, sample_terrain_aspect


VERSION = "national-actual-osm-v2"
ADMIN_VERSION = "exact-admin-join-v4"
ADMIN_FILENAME = "HangJeongDong_ver20261001.geojson"
ADMIN_ARCHIVE = "HangJeongDong_ver20261001.zip"
OVERVIEW_VERSION = "district-terrain-v1"
OVERVIEW_MAX_CELLS = 12_000
OVERVIEW_MAX_TILES = 16
CRS = 5179
TO_XY = Transformer.from_crs(4326, CRS, always_xy=True)
TO_LL = Transformer.from_crs(CRS, 4326, always_xy=True)
WALK_TYPES = {"residential", "living_street", "service", "unclassified", "tertiary",
              "secondary", "primary", "road", "footway", "path", "steps", "pedestrian",
              "track", "cycleway", "tertiary_link", "secondary_link", "primary_link"}
DRIVE_TYPES = WALK_TYPES - {"footway", "path", "steps", "pedestrian", "cycleway", "track"}
LANDMARK_TYPES = {"hospital", "clinic", "university", "college", "school", "library",
                  "community_centre", "townhall", "police", "fire_station"}
HTTP_LOCK = threading.Lock()
LAST_REQUEST = 0.0


def fc(features=()):
    return {"type": "FeatureCollection", "features": list(features)}


def feat(geometry, properties):
    return {"type": "Feature", "geometry": geometry, "properties": properties}


def write_json(path, obj):
    Path(path).write_text(json.dumps(obj, ensure_ascii=False, allow_nan=False,
                                    separators=(",", ":")), encoding="utf8")


def clip_overview_features(features, mask):
    clipped = []
    for item in features:
        geometry = shape(item["geometry"]).intersection(mask)
        if geometry.geom_type == "GeometryCollection":
            geometry = unary_union([part for part in geometry.geoms if part.area])
        if not geometry.is_empty and geometry.area:
            clipped.append(feat(mapping(geometry), item["properties"].copy()))
    return clipped


def terrain_cells(extent, slope=None, transform=None, *, grid_size_m=100):
    """Partition the whole extent, accounting separately for unobserved cells."""
    minx, miny, maxx, maxy = extent.bounds
    if transform and (transform.b or transform.d or transform.a <= 0 or transform.e >= 0):
        raise ValueError("The terrain grid requires a north-up raster.")
    observed, missing = [], []
    weighted_area = 0.
    total_cells = 0
    for x in range(math.floor(minx / grid_size_m) * grid_size_m, math.ceil(maxx / grid_size_m) * grid_size_m, grid_size_m):
        for y in range(math.floor(miny / grid_size_m) * grid_size_m, math.ceil(maxy / grid_size_m) * grid_size_m, grid_size_m):
            cell = box(x, y, x+grid_size_m, y+grid_size_m).intersection(extent)
            if cell.is_empty or cell.area == 0:
                continue
            total_cells += 1
            value, fraction, count = None, 0., 0
            if slope is not None:
                left, bottom, right, top = cell.bounds
                pixel_area = abs(transform.a*transform.e)
                left_col, right_col = (left-transform.c)/transform.a, (right-transform.c)/transform.a
                top_row, bottom_row = (top-transform.f)/transform.e, (bottom-transform.f)/transform.e
                col0, row0 = math.floor(left_col), math.floor(top_row)
                col1, row1 = math.ceil(right_col), math.ceil(bottom_row)
                r0, c0 = max(0, row0), max(0, col0)
                r1, c1 = min(slope.shape[0], row1), min(slope.shape[1], col1)
                if r1 > r0 and c1 > c0:
                    cols, rows = np.arange(c0, c1), np.arange(r0, r1)
                    widths = np.minimum(cols+1, right_col) - np.maximum(cols, left_col)
                    heights = np.minimum(rows+1, bottom_row) - np.maximum(rows, top_row)
                    weights = np.outer(heights, widths)
                    if not math.isclose(cell.area, (right-left)*(top-bottom), abs_tol=1e-6):
                        px, py = np.meshgrid(transform.c + cols*transform.a, transform.f + rows*transform.e)
                        pixels = geometry_box(px, py+transform.e, px+transform.a, py)
                        weights = geometry_area(geometry_intersection(pixels, cell))/pixel_area
                    samples = slope[r0:r1, c0:c1]
                    valid = (weights > 0) & np.isfinite(samples)
                    count = int(valid.sum())
                    if count:
                        value = round(float(np.average(samples[valid], weights=weights[valid])), 2)
                        fraction = min(1., float(weights[valid].sum())*pixel_area/cell.area)
                        if math.isclose(fraction, 1., abs_tol=1e-10):
                            fraction = 1.
            weighted_area += fraction * cell.area
            properties = {
                "slope_deg": value, "cell_m": grid_size_m, "source": "Terrain Tiles DEM",
                "valid_samples": count, "sample_coverage_pct": round(100*fraction, 2),
                "terrain_status": "observed" if fraction == 1 else "partial" if count else "missing",
            }
            feature = feat(mapping(geometry_transform(TO_LL.transform, cell)), properties)
            if count:
                observed.append(feature)
            if fraction < 1:
                missing.append(feature)
    missing_count = total_cells - len(observed)
    coverage = {
        "status": "complete" if not missing else "partial" if observed else "unavailable",
        "total_grid_cells": total_cells, "observed_grid_cells": len(observed),
        "partial_grid_cells": len(missing)-missing_count, "missing_grid_cells": missing_count,
        "coverage_pct": round(100*weighted_area/extent.area, 2),
        "raster_resolution_m": [abs(transform.a), abs(transform.e)] if transform else None,
        "grid_size_m": grid_size_m, "distance_crs": "EPSG:5179",
        "method": "수집경계 안에서 유효 원자료 셀과 겹치는 면적을 집계한 자료 수집률",
    }
    return fc(observed), fc(missing), coverage


def _download(url, path, *, min_interval=1.1, timeout=70, lock_timeout=-1):
    """Single-user public-data requests, with persistent raw cache and no proxy."""
    global LAST_REQUEST
    path = Path(path)
    if path.exists() and path.stat().st_size:
        return path.read_bytes(), True
    if not HTTP_LOCK.acquire(timeout=lock_timeout):
        raise TimeoutError("Public data request lock is busy.")
    try:
        time.sleep(max(0, LAST_REQUEST + min_interval - time.monotonic()))
        response = requests.get(url, timeout=timeout, headers={
            "User-Agent": "ResilienceGISResearch/1.0 (local educational GIS; OSM ODbL attribution)",
            "Accept": "application/xml,image/png,*/*"})
        LAST_REQUEST = time.monotonic()
        if response.status_code in (429, 509):
            raise RuntimeError("공개 지도 서버가 요청을 제한했습니다. 캐시를 유지하고 나중에 다시 시도하세요.")
        response.raise_for_status()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(response.content)
        tmp.replace(path)
        return response.content, False
    finally:
        HTTP_LOCK.release()


class NationalGISEngine(GISEngine):
    def __init__(self, data_dir):
        super().__init__(data_dir)
        self.transform = TO_XY
        self.admin_frame = None

    def analyze(self, payload):
        if not self._destinations:
            return {"routes": [], "recommended_hub_id": None,
                    "blocked_edges": fc(), "network_stats": self._bootstrap["network_stats"],
                    "assumptions": self._bootstrap["assumptions"],
                    "warnings": ["확보 범위에서 보행망으로 연결되는 실제 역·생활시설을 찾지 못했습니다."]}
        result = super().analyze(payload)
        if not self._bootstrap["availability"].get("terrain"):
            result["assumptions"].append("이 지역의 표고가 누락되어 경사 보정·결빙 경사 차단은 적용할 수 없습니다.")
        return result


class NationalGISManager:
    def __init__(self, data_dir: Path, default_engine=None, *, fallback_cache_dir=None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.default_engine = default_engine
        self.cache_dirs = [self.data_dir]
        if fallback_cache_dir is not None and Path(fallback_cache_dir).resolve() != self.data_dir.resolve():
            self.cache_dirs.append(Path(fallback_cache_dir))
        self._engines = {}
        self._lock = threading.RLock()
        self._overview_lock = threading.Lock()

    def _cache_folder(self, area_id):
        for directory in self.cache_dirs:
            folder = directory / area_id
            if all((folder / name).is_file() for name in ("bootstrap.json", "candidate_context.json", "graphs.pkl")):
                return folder
        return None

    def get_engine(self, area_id):
        if area_id in {"dongjak", "default", None} and self.default_engine is not None:
            return self.default_engine
        if not isinstance(area_id, str) or not area_id.startswith("area_") or not all(
                c in "0123456789abcdef" for c in area_id[5:]) or len(area_id) != 17:
            raise ValueError("유효하지 않은 분석지역 ID입니다.")
        with self._lock:
            if area_id not in self._engines:
                folder = self._cache_folder(area_id)
                if folder is None:
                    raise ValueError("아직 준비되지 않은 분석지역입니다.")
                # Keep one regional graph on the public container's memory budget.
                self._engines.clear()
                engine = NationalGISEngine(folder)
                bootstrap = engine.bootstrap()
                lat, lon = bootstrap["center"]
                radius = bootstrap["radius_m"]
                extent = self._set_extent(bootstrap, lat, lon, radius)
                self._enrich_administration(engine, extent)
                theme_extent = shape(bootstrap["layers"]["analysis_boundary"]["features"][0]["geometry"])
                map_thematic = enrich_neighborhood_map(
                    bootstrap["layers"], theme_extent, engine.admin_frame,
                    self.data_dir.parent / "national_stats")
                if map_thematic:
                    bootstrap["map_thematic"] = map_thematic
                    link_neighborhood_points(
                        bootstrap["layers"], engine._context["candidates"], engine._context["demand_points"],
                        bootstrap["candidates"], bootstrap["hubs"], bootstrap.get("demand_points", []))
                self._enrich_support(engine, extent)
                enrich_analysis_layers(bootstrap)
                self._engines[area_id] = engine
            return self._engines[area_id]

    @staticmethod
    def _area_key(lat, lon, radius_m, region_code):
        lat, lon, radius_m = float(lat), float(lon), float(radius_m)
        if not math.isfinite(lat + lon + radius_m) or not (32 <= lat <= 39.5 and 124 <= lon <= 132):
            raise ValueError("대한민국 주변의 유효한 위도·경도가 필요합니다.")
        if not 300 <= radius_m <= 2000:
            raise ValueError("분석 반경은 300~2,000m 범위여야 합니다.")
        radius_m = int(round(radius_m))
        request = {"lat": round(lat, 6), "lon": round(lon, 6), "radius_m": radius_m,
                   "region_code": str(region_code or ""), "version": VERSION}
        return "area_" + hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:12]

    def cached_region_id(self, lat, lon, radius_m=1200, region_code=None):
        area_id = self._area_key(lat, lon, radius_m, region_code)
        return area_id if self._cache_folder(area_id) is not None else None

    def prepare_region(self, lat, lon, radius_m=1200, region_name=None,
                       region_code=None, name=None, **kwargs):
        area_id = self._area_key(lat, lon, radius_m, region_code)
        lat, lon, radius_m = float(lat), float(lon), int(round(float(radius_m)))
        folder = self.data_dir / area_id
        with self._lock:
            cached = self._cache_folder(area_id) is not None
            if not cached:
                self._engines.clear()
                folder.mkdir(parents=True, exist_ok=True)
                self._prepare(folder, area_id, lat, lon, radius_m,
                              str(region_name or name or "선택지역"), region_code)
            engine = self.get_engine(area_id)
            bootstrap = engine.bootstrap()
        return {"area_id": area_id, "status": "ready", "cache_hit": cached,
                "area_name": bootstrap["area_name"], "bootstrap": bootstrap,
                "availability": bootstrap["availability"], "data_status": bootstrap["data_status"]}

    @staticmethod
    def _set_extent(bootstrap, lat, lon, radius):
        """Keep the projected data envelope, analysis radius and boundaries separate."""
        cx, cy = TO_XY.transform(lon, lat)
        extent = box(cx-radius, cy-radius, cx+radius, cy+radius)
        layers = bootstrap["layers"]
        layers["collection_extent"] = fc([feat(mapping(geometry_transform(TO_LL.transform, extent)), {
            "name": "도로·지형 수집범위", "kind": "collection_extent_not_administrative_boundary",
            "distance_crs": "EPSG:5179", "radius_m": radius,
        })])
        circle = geometry_transform(TO_LL.transform, Point(cx, cy).buffer(radius, quad_segs=64))
        layers["analysis_boundary"] = fc([feat(mapping(circle), {
            "name": "분석 반경", "kind": "analysis_radius_not_administrative_boundary",
            "distance_crs": "EPSG:5179", "radius_m": radius,
        })])
        bootstrap["collection_bounds"] = bootstrap["bounds"]
        return extent

    def _read_admin(self, extent):
        import geopandas as gpd

        archive = next((directory / "admin" / ADMIN_ARCHIVE for directory in self.cache_dirs
                        if (directory / "admin" / ADMIN_ARCHIVE).is_file()), None)
        if archive:
            west, south, east, north = extent.bounds
            with ZipFile(archive) as bundle:
                manifest = json.loads(bundle.read("index.json"))
                features = []
                for code, (xmin, ymin, xmax, ymax) in manifest["bounds"].items():
                    if xmin <= east and xmax >= west and ymin <= north and ymax >= south:
                        features.extend(json.loads(bundle.read(f"{code}.geojson"))["features"])
            if not features:
                raise ValueError("수집범위와 겹치는 행정동이 없습니다.")
            return gpd.GeoDataFrame.from_features(features, crs=manifest["crs"])

        path = next((directory / "admin" / ADMIN_FILENAME for directory in self.cache_dirs
                     if (directory / "admin" / ADMIN_FILENAME).is_file()), None)
        if path is None:
            raise FileNotFoundError("전국 행정동 경계 원자료 미확보")
        return gpd.read_file(path).to_crs(4326)

    def _enrich_administration(self, engine, extent):
        """Use exact polygon containment; county statistics remain county context."""
        bootstrap,context=engine._bootstrap,engine._context
        layers = bootstrap["layers"]
        for key in ("district", "dongs"):
            layers[key] = fc(feature for feature in layers.get(key, fc())["features"]
                             if feature["properties"].get("kind") == "administrative_boundary")
        try:
            extent_ll=geometry_transform(TO_LL.transform,extent)
            admin=self._read_admin(extent_ll)
            indices=admin.sindex.query(extent_ll,predicate="intersects")
            selected=admin.iloc[sorted(set(int(i) for i in indices))]
            counties = {str(v) for v in selected["sgg"]}
            admin = admin[admin["sgg"].astype(str).isin(counties)]
            engine.admin_frame = admin
            county_rows = {code: admin[admin["sgg"].astype(str) == code] for code in counties}
            regional={};lookup=None
            try:
                from national_stats import lookup_region_stats
                lookup=lookup_region_stats
            except ImportError:pass
            for county_code in sorted(counties):
                row = county_rows[county_code].iloc[0]
                fullname = str(row["adm_nm"]).rsplit(" ", 1)[0]
                # adm_cd2 uses the Ministry of the Interior system; sgg uses SGIS codes.
                mois_code = str(row["adm_cd2"])[:5]
                regional[county_code] = lookup(fullname, region_code=mois_code) if lookup else None
            for collection in [context["candidates"],context["demand_points"],bootstrap["candidates"],bootstrap["hubs"],bootstrap.get("demand_points",[])]:
                for p in collection:
                    point=Point(p["lon"],p["lat"])
                    hits=admin.sindex.query(point,predicate="intersects")
                    hits=[int(i) for i in hits if admin.iloc[int(i)].geometry.covers(point)]
                    if not hits:
                        p.update(adm_cd=None,adm_cd2=None,adm_name=None,adm_full_name=None,county_name=None,county_code=None,
                                 administrative_assignment="unmatched_boundary_no_inference",regional_context=None,
                                 administrative_note="실제 OSM 지점이 행정경계와 미매칭. 해안선·자료시점 차이 가능; 인접 구로 임의배정하지 않음.")
                        continue
                    row=admin.iloc[hits[0]];fullname=str(row["adm_nm"]);county=str(row["sgg"])
                    p.update(adm_name=fullname.rsplit(" ",1)[-1],adm_full_name=fullname,adm_cd=str(row["adm_cd"]),
                             adm_cd2=str(row["adm_cd2"]),county_name=fullname.rsplit(" ",1)[0],county_code=county,
                             administrative_assignment="exact_polygon_covers",
                             regional_context=regional.get(county),statistical_granularity="시군구 맥락자료; 동별 관측값 아님")
            district_features=[]
            for county in sorted(counties):
                rows=county_rows[county]
                geom=rows.geometry.union_all()
                district_features.append(feat(mapping(geom),dict(name=str(rows.iloc[0]["adm_nm"]).rsplit(" ",1)[0],county_code=county,kind="administrative_boundary",boundary_verified=True,boundary_year="2026-10-01",source="SGIS 기반 admdongkor 재가공",regional_context=regional.get(county))))
            bootstrap["layers"]["district"]=fc(district_features)
            dong_features=[]
            for _,row in selected.iterrows():
                full=str(row["adm_nm"])
                dong_features.append(feat(mapping(row.geometry),dict(name=full.rsplit(" ",1)[-1],adm_name=full.rsplit(" ",1)[-1],adm_full_name=full,
                    adm_cd=str(row["adm_cd"]),adm_cd2=str(row["adm_cd2"]),county_code=str(row["sgg"]),
                    elderly_pct=None,disability_pct=None,welfare_pct=None,boundary_year="2026-10-01",kind="administrative_boundary",boundary_verified=True)))
            bootstrap["layers"]["dongs"]=fc(dong_features)
            bootstrap["availability"]["administrative_boundary"]=bool(district_features)
            bootstrap["data_status"]["administrative_boundary"]="loaded_actual_administrative_polygons" if district_features else "no_matching_administrative_polygons"
            bootstrap["regional_statistics"]=list(x for x in regional.values() if x is not None)
            context["regional_statistics"]=bootstrap["regional_statistics"]
            observed_stats = any(item.get("status") == "observed" for item in bootstrap["regional_statistics"])
            bootstrap["availability"]["regional_statistics"]=observed_stats
            bootstrap["data_status"]["social"]="county_context_only" if observed_stats else "not_loaded"
            prices = []
            for district in district_features:
                properties = district["properties"]
                stats = properties["regional_context"] or {}
                price = stats.get("indicators", {}).get("price_per_m2_manwon", {})
                if price.get("value") is None:
                    continue
                part = shape(district["geometry"]).intersection(extent_ll)
                if part.is_empty or part.geom_type not in {"Polygon", "MultiPolygon"}:
                    continue
                prices.append(feat(mapping(part), {
                    "name": properties["name"], "county_code": properties["county_code"],
                    "price_per_m2_manwon": price["value"],
                    "price_n_transactions": stats["metrics"].get("price_n_transactions"),
                    "price_granularity": price.get("granularity"),
                    "price_reference_date": price.get("reference_date"),
                    "price_reference_period": price.get("reference_period"),
                    "price_source": price.get("source"), "context_only": True,
                }))
            layers["prices"] = fc(prices)
            bootstrap["availability"]["prices"] = bool(prices)
            bootstrap["data_status"]["prices"] = "county_context_only" if prices else "not_loaded"
            source=dict(name="전국 행정동 경계",publisher="SGIS 기반 vuski/admdongkor 재가공",url="https://github.com/vuski/admdongkor/tree/master/ver20261001",year="2026-10-01",detail="행정동·구 공간 포함관계; 지적 경계가 아님",license="CC BY 4.0 (repository)")
            observed_sources = [source]
            for item in bootstrap["regional_statistics"]:
                for indicator in item.get("indicators", {}).values():
                    reference = indicator.get("source")
                    if not reference:
                        continue
                    observed_sources.append({
                        **reference, "name": reference.get("name") or reference.get("title"),
                        "publisher": reference.get("publisher") or reference.get("provider"),
                        "year": indicator.get("reference_date"), "granularity": indicator.get("granularity"),
                    })
            for collection in (bootstrap["sources"], context["sources"]):
                for reference in observed_sources:
                    if not any(item.get("url") == reference.get("url") for item in collection):
                        collection.append(reference)
            bootstrap["assumptions"][0]="분석망은 선택 좌표 주변 사각 수집범위이며, 원형 분석반경·실제 행정경계는 별도 레이어로 구분한다."
            context["assumptions"][0]=bootstrap["assumptions"][0]
            bootstrap["administration_enriched_version"]=ADMIN_VERSION
            layers.pop("analysis",None)
        except Exception as exc:
            # Keep previously verified polygons if the optional national source is absent.
            has_boundary = bool(layers["district"]["features"])
            bootstrap["availability"]["administrative_boundary"] = has_boundary
            bootstrap["data_status"]["administrative_boundary"] = "cached_verified" if has_boundary else "unavailable"
            bootstrap["assumptions"].append(f"행정경계 원자료 연결 실패: {type(exc).__name__}")

    @staticmethod
    def _osm_bus_stops(folder, extent):
        compact = folder / "regional_bus_stops.geojson"
        if compact.is_file():
            try:
                cache = json.loads(compact.read_text(encoding="utf8"))
                if (cache.get("area_id") == folder.name and cache.get("type") == "FeatureCollection"
                        and isinstance(cache.get("features"), list)):
                    features = {}
                    for feature in cache["features"]:
                        geometry = feature["geometry"]
                        properties = feature["properties"]
                        osm_id = str(properties.get("osm_node_id") or "")
                        if (geometry["type"] != "Point" or properties.get("source") != "OpenStreetMap contributors"
                                or properties.get("kind") != "bus_stop" or not osm_id.isdigit()):
                            continue
                        lon, lat = map(float, geometry["coordinates"])
                        if math.isfinite(lon + lat) and extent.covers(Point(*TO_XY.transform(lon, lat))):
                            features[osm_id] = feat(mapping(Point(lon, lat)), {
                                "id": f"osm_bus_stop_{osm_id}", "name": properties.get("name") or "버스정류소",
                                "osm_node_id": osm_id, "kind": "bus_stop", "lon": lon, "lat": lat,
                                "source": "OpenStreetMap contributors", "service_operation_verified": False,
                            })
                    return fc(features.values()), {**cache["source_xml"], "source_cache": compact.name}
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        files = sorted((folder / "raw").glob("*.osm"))
        stops = {}
        parsed = 0
        for path in files:
            try:
                root = ET.parse(path).getroot()
            except (ET.ParseError, OSError):
                continue
            if root.tag != "osm":
                continue
            parsed += 1
            for node in root.iterfind("node"):
                tags = {tag.attrib["k"]: tag.attrib["v"] for tag in node.findall("tag")}
                if not (tags.get("highway") == "bus_stop" or
                        (tags.get("public_transport") == "platform" and tags.get("bus") == "yes")):
                    continue
                lon, lat = float(node.attrib["lon"]), float(node.attrib["lat"])
                if not extent.covers(Point(*TO_XY.transform(lon, lat))):
                    continue
                osm_id = node.attrib["id"]
                stops[osm_id] = feat(mapping(Point(lon, lat)), {
                    "id": f"osm_bus_stop_{osm_id}", "name": tags.get("name") or "버스정류소",
                    "osm_node_id": osm_id, "kind": "bus_stop", "lon": lon, "lat": lat,
                    "source": "OpenStreetMap contributors", "service_operation_verified": False,
                })
        return fc(stops.values()), {"cached_xml_parts": len(files), "parsed_xml_parts": parsed}

    def _enrich_support(self, engine, extent):
        import rasterio

        bootstrap = engine.bootstrap()
        layers = bootstrap["layers"]
        folder = engine.data_dir
        dem_path = folder / "terrain_dem_30m_epsg5179.tif"
        slope_path = folder / "terrain_slope_30m_epsg5179.tif"
        aspect, aspect_metadata = fc(), {"available": False, "reason": "source_DEM_not_cached"}
        bus, bus_metadata = self._osm_bus_stops(folder, extent)
        if dem_path.is_file():
            try:
                aspect, aspect_metadata = sample_terrain_aspect(engine.walk, dem_path)
            except (OSError, ValueError, rasterio.errors.RasterioError) as exc:
                aspect_metadata = {"available": False, "reason": type(exc).__name__}
        if not bootstrap.get("terrain_coverage"):
            terrain, missing, coverage = None, None, None
            if slope_path.is_file():
                try:
                    with rasterio.open(slope_path) as raster:
                        if raster.crs is not None and raster.crs.to_epsg() == CRS:
                            slope = raster.read(1, masked=True).astype(float).filled(np.nan)
                            terrain, missing, coverage = terrain_cells(extent, slope, raster.transform)
                except (OSError, ValueError, rasterio.errors.RasterioError):
                    pass
            if coverage is None:
                # Existing portable builds may retain verified vector cells without the rasters.
                terrain = layers.get("terrain", fc())
                if terrain["features"]:
                    from shapely.ops import unary_union

                    valid = [geometry_transform(TO_XY.transform, shape(item["geometry"]))
                             for item in terrain["features"] if item["properties"].get("slope_deg") is not None]
                    gap = extent.difference(unary_union(valid))
                    observed_area = extent.area - gap.area
                    coverage = {
                        "status": "retained_grid_only", "observed_grid_cells": len(valid),
                        "coverage_pct": round(100*observed_area/extent.area, 2),
                        "grid_size_m": 100, "raster_resolution_m": None,
                        "method": "저장된 경사 격자의 수집경계 내 면적 비율. 원 DEM은 캐시 미확보.",
                    }
                    missing = fc([feat(mapping(geometry_transform(TO_LL.transform, gap)), {
                        "slope_deg": None, "cell_m": 100, "terrain_status": "missing",
                    })]) if not gap.is_empty and gap.area > 1 else fc()
                else:
                    terrain, missing, coverage = terrain_cells(extent)
            layers["terrain"], layers["terrain_missing"] = terrain, missing
            bootstrap["terrain_coverage"] = coverage
        bootstrap["availability"]["terrain"] = bool(layers["terrain"]["features"])
        bootstrap["data_status"]["terrain"] = bootstrap["terrain_coverage"]["status"]
        layers.update(bus_stops=bus, heat_shelters=fc(), cold_shelters=fc(), terrain_aspect=aspect)
        sources = []
        if bus["features"]:
            sources.append({
                "name": "버스정류소 위치 (OSM)", "publisher": "OpenStreetMap contributors",
                "url": "https://www.openstreetmap.org/copyright", "license": "ODbL",
                "method": "현 수집영역 OSM 노드 highway=bus_stop 또는 public_transport=platform 및 bus=yes",
            })
        if aspect_metadata["available"]:
            sources.append({
                "name": "사면방향", "publisher": "Mapzen Terrain Tiles",
                "url": "https://registry.opendata.aws/terrain-tiles/",
                "method": aspect_metadata["method"],
            })
        availability = {}
        for key in ("bus_stops", "heat_shelters", "cold_shelters", "terrain_aspect"):
            count = len(layers[key]["features"])
            availability[key] = {
                "available": bool(count), "count": count, "complete": False,
                "scope": "selected_collection_extent" if count else "not_acquired_for_requested_area",
            }
            bootstrap["data_status"][key] = "loaded" if count else "not_acquired"
        bootstrap["regional_support"] = {
            "area_id": bootstrap["area_id"], "availability": availability, "sources": sources,
            "metadata": {
                "requested_area_id": bootstrap["area_id"], "missing_is_not_zero": True,
                "scope": "선택 수집영역",
                "bus_stops": bus_metadata, "terrain_aspect": aspect_metadata,
                "limitations": ["OSM의 버스정류소 관측은 노선·운행·승하차 가능을 확인하지 않음.",
                                "해당 지역 쉼터 자료 미확보. 동작구 시설 자료와 분리.",
                                "DEM 사면방향은 결빙 관측값과 구분."],
            },
        }

    def _fetch_osm(self, folder, bounds):
        west, south, east, north = bounds
        # Keep normal Map API boxes approximately <=1.1 km on each side.
        width = max(1, math.ceil((east-west) * 111320 * math.cos(math.radians((south+north)/2)) / 1100))
        height = max(1, math.ceil((north-south) * 111320 / 1100))
        xs, ys = np.linspace(west, east, width+1), np.linspace(south, north, height+1)
        paths, records = [], []

        def fetch(bb, depth=0):
            signature = ",".join(f"{v:.7f}" for v in bb)
            key = hashlib.sha256(signature.encode()).hexdigest()[:16]
            path = folder / "raw" / f"osm_{key}.osm"
            url = "https://api.openstreetmap.org/api/0.6/map?bbox=" + signature
            try:
                data, hit = _download(url, path)
                if not data.lstrip().startswith(b"<?xml") and b"<osm" not in data[:250]:
                    raise RuntimeError("OSM 서버가 지도 XML 대신 다른 내용을 반환했습니다.")
                paths.append(path)
                records.append({"url": url, "file": str(path.name), "bytes": len(data), "cache_hit": hit})
            except requests.HTTPError as exc:
                response = exc.response
                if response is not None and response.status_code == 400 and depth < 3:
                    w,s,e,n = bb; mx,my = (w+e)/2,(s+n)/2
                    for sub in [(w,s,mx,my),(mx,s,e,my),(w,my,mx,n),(mx,my,e,n)]:
                        fetch(sub, depth+1)
                else:
                    raise RuntimeError("실제 OSM 지도 자료를 받지 못했습니다. 타 지역 자료로 대체하지 않았습니다.") from exc

        for i in range(width):
            for j in range(height):
                fetch((float(xs[i]),float(ys[j]),float(xs[i+1]),float(ys[j+1])))
        write_json(folder / "osm_acquisition.json", records)
        return paths

    def _terrain_mosaic(self, extent, *, deadline=None, max_tiles=None, min_zoom=12):
        """Collect only the Terrain Tiles overlapping an extent and its halo."""
        from rasterio.transform import from_bounds
        def tile(lon,lat):
            return int((lon+180)/360*total), int((1-math.asinh(math.tan(math.radians(lat)))/math.pi)/2*total)
        # A source halo keeps the resampling and slope neighborhood valid at the data edge.
        padded = geometry_transform(TO_LL.transform, box(*extent.buffer(120).bounds)).bounds
        for zoom in range(12, min_zoom-1, -1):
            total = 2**zoom
            left, top = tile(padded[0], padded[3])
            right, bottom = tile(padded[2], padded[1])
            tile_count = (right-left+1)*(bottom-top+1)
            if max_tiles is None or tile_count <= max_tiles:
                break
        if max_tiles is not None and tile_count > max_tiles:
            return None, None, None, {"requested_tiles": tile_count, "status": "extent_limit"}
        mosaic=np.full(((bottom-top+1)*256,(right-left+1)*256),np.nan,dtype="float32")
        failed_tiles = []
        for x in range(left,right+1):
            for y in range(top,bottom+1):
                relative = Path("terrain_tiles")/str(zoom)/str(x)/f"{y}.png"
                path = next((directory/relative for directory in self.cache_dirs if (directory/relative).is_file()),
                            self.data_dir/relative)
                try:
                    options = {"min_interval": .25, "timeout": 20}
                    if deadline is not None and not path.is_file():
                        remaining = deadline - time.monotonic()
                        if remaining <= .3:
                            raise TimeoutError("Overview terrain download budget exhausted.")
                        options.update(timeout=min(2, remaining/2), lock_timeout=0)
                    raw,_=_download(f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{zoom}/{x}/{y}.png",path,**options)
                    with Image.open(io.BytesIO(raw)) as image:
                        rgb=np.asarray(image.convert("RGB"),dtype=np.float32)
                    if rgb.shape != (256, 256, 3):
                        raise ValueError("Unexpected Terrain Tiles dimensions.")
                except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
                    failed_tiles.append({"z": zoom, "x": x, "y": y, "error": type(exc).__name__})
                    continue
                mosaic[(y-top)*256:(y-top+1)*256,(x-left)*256:(x-left+1)*256]=rgb[:,:,0]*256+rgb[:,:,1]+rgb[:,:,2]/256-32768
        acquisition = {"requested_tiles": tile_count, "failed_tiles": failed_tiles, "source_tile_zoom": zoom,
                       "source_halo_m": 120}
        if not np.isfinite(mosaic).any():
            return None, None, None, acquisition
        half=20037508.342789244;tile_width=half*2/total
        src_bounds=(-half+left*tile_width,half-(bottom+1)*tile_width,-half+(right+1)*tile_width,half-top*tile_width)
        src_transform=from_bounds(*src_bounds,mosaic.shape[1],mosaic.shape[0])
        return mosaic, src_transform, src_bounds, acquisition

    @staticmethod
    def _terrain_dem(mosaic, src_transform, src_bounds, *, resolution=30):
        from rasterio.warp import calculate_default_transform, reproject, Resampling
        transform,width,height=calculate_default_transform(3857,CRS,mosaic.shape[1],mosaic.shape[0],*src_bounds,resolution=resolution)
        dem=np.full((height,width),np.nan,dtype="float32")
        reproject(mosaic,dem,src_transform=src_transform,src_crs=3857,dst_transform=transform,dst_crs=CRS,
                  src_nodata=np.nan,dst_nodata=np.nan,resampling=Resampling.bilinear)
        slope, _ = dem_gradients(dem, abs(transform.a), abs(transform.e))
        return dem, slope, transform

    def _district_terrain(self, county_code, extent, *, download_seconds=12):
        """Return a county display grid separately from its local planning graph."""
        if not county_code or not str(county_code).isdigit():
            return None
        cache_name = Path("overview") / f"{county_code}.json"
        for directory in self.cache_dirs:
            try:
                payload = json.loads((directory/cache_name).read_text(encoding="utf8"))
                if payload["version"] == OVERVIEW_VERSION and payload["boundary_version"] == ADMIN_FILENAME:
                    return payload
            except (OSError, KeyError, ValueError):
                pass

        if not self._overview_lock.acquire(blocking=False):
            return None
        try:
            deadline = None if download_seconds is None else time.monotonic()+download_seconds
            mosaic, source_transform, source_bounds, acquisition = self._terrain_mosaic(
                extent, deadline=deadline, max_tiles=OVERVIEW_MAX_TILES, min_zoom=8)
            if mosaic is None:
                return None
            resolution = 30 * 2**(12-acquisition["source_tile_zoom"])
            left, bottom, right, top = extent.bounds
            grid_m = next(size for size in (100, 200, 400, 800, 1600, 3200, 6400)
                          if size >= resolution*3 and
                          (math.ceil(right/size)-math.floor(left/size))
                          * (math.ceil(top/size)-math.floor(bottom/size)) <= OVERVIEW_MAX_CELLS)
            _, slope, transform = self._terrain_dem(mosaic, source_transform, source_bounds,
                                                    resolution=resolution)
            terrain, missing, coverage = terrain_cells(extent, slope, transform, grid_size_m=grid_m)
            coverage.update(acquisition, scope="district")
            payload = {"version": OVERVIEW_VERSION, "boundary_version": ADMIN_FILENAME,
                       "county_code": county_code, "terrain": terrain, "terrain_missing": missing,
                       "terrain_coverage": coverage}
            if coverage["status"] == "complete":
                path = self.data_dir/cache_name
                path.parent.mkdir(parents=True, exist_ok=True)
                temporary = path.with_suffix(".tmp")
                write_json(temporary, payload)
                temporary.replace(path)
            return payload
        finally:
            self._overview_lock.release()

    def district_overview(self, area_id):
        """Cartography of the primary county, or its observed local collection."""
        engine = self.get_engine(area_id)
        data = engine.bootstrap()
        layers = data["layers"]
        districts = layers.get("district", fc())["features"]
        if engine is self.default_engine:
            return {"name": data.get("area_name", "동작구"), "bounds": data["bounds"], "scope": "district",
                    "terrain_grid_m": 100, "terrain_coverage": data.get("terrain_coverage"),
                    "layers": {key: layers.get(key, fc()) for key in
                               ("district", "dongs", "prices", "terrain", "terrain_missing", "analysis")}}

        extent_ll = shape(layers["collection_extent"]["features"][0]["geometry"])
        lat, lon = data["center"]
        center = Point(lon, lat)
        shapes = [(feature, shape(feature["geometry"])) for feature in districts]
        primary = max(shapes, key=lambda item: (
            item[1].covers(center), item[1].intersection(extent_ll).area), default=None)
        payload = None
        if primary:
            county, district = primary
            county_code = county["properties"].get("county_code")
            extent = geometry_transform(TO_XY.transform, district)
            payload = self._district_terrain(county_code, extent)
        admin = engine.admin_frame
        if primary and admin is not None:
            scope = "district"
            mask = district
            dongs = []
            for row in admin[admin["sgg"].astype(str) == str(county_code)].itertuples(index=False):
                name = str(row.adm_nm)
                dongs.append(feat(mapping(row.geometry), {"name": name.rsplit(" ", 1)[-1], "adm_full_name": name,
                             "adm_cd": str(row.adm_cd), "adm_cd2": str(row.adm_cd2), "county_code": str(county_code),
                             "kind": "administrative_boundary", "boundary_verified": True}))
            name = county["properties"]["name"]
            prices = [feat(county["geometry"], item["properties"])
                      for item in layers.get("prices", fc())["features"]
                      if str(item["properties"].get("county_code")) == str(county_code)]
            district_features = [county]
            if payload is None:
                local_mask = district.intersection(extent_ll)
                terrain = clip_overview_features(layers.get("terrain", fc())["features"], local_mask)
                missing = clip_overview_features(layers.get("terrain_missing", fc())["features"], local_mask)
                gap = district.difference(local_mask)
                if gap.area:
                    missing.append(feat(mapping(gap), {"terrain_status": "missing", "scope": "outside_collection"}))
                # Area coverage uses the observed local grid and its reported sample fractions.
                observed_area = sum(geometry_transform(TO_XY.transform, shape(item["geometry"])).area
                                    * item["properties"].get("sample_coverage_pct", 100)/100
                                    for item in terrain)
                coverage = {**data.get("terrain_coverage", {}), "scope": "district",
                            "status": "partial" if terrain else "unavailable",
                            "observed_grid_cells": len(terrain), "total_grid_cells": None,
                            "coverage_pct": min(100, round(100*observed_area/extent.area, 2))}
                payload = {"terrain": fc(terrain), "terrain_missing": fc(missing), "terrain_coverage": coverage}
        else:
            scope = "collection"
            county_mask = unary_union([geometry for _, geometry in shapes]).intersection(extent_ll)
            mask = extent_ll if county_mask.is_empty or county_mask.area == 0 else county_mask
            name = data.get("area_name", "선택지역")
            district_features = clip_overview_features(districts, mask)
            dongs = clip_overview_features(layers.get("dongs", fc())["features"], mask)
            prices = clip_overview_features(layers.get("prices", fc())["features"], mask)
            terrain = clip_overview_features(layers.get("terrain", fc())["features"], mask)
            missing = clip_overview_features(layers.get("terrain_missing", fc())["features"], mask)
            observed_fraction = sum(shape(item["geometry"]).area
                                    * item["properties"].get("sample_coverage_pct", 100)/100
                                    for item in terrain) / mask.area
            coverage = {**data.get("terrain_coverage", {}), "scope": "collection",
                        "observed_grid_cells": len(terrain), "coverage_pct": min(100, round(observed_fraction*100, 2)),
                        "missing_grid_cells": sum(item["properties"].get("terrain_status") == "missing"
                                                  for item in missing),
                        "partial_grid_cells": sum(item["properties"].get("terrain_status") == "partial"
                                                  for item in missing)}
            coverage["total_grid_cells"] = len(terrain) + coverage["missing_grid_cells"]
            payload = {"terrain": fc(terrain), "terrain_missing": fc(missing), "terrain_coverage": coverage}

        for feature in dongs:
            label = shape(feature["geometry"]).representative_point()
            feature["properties"].update(label_lon=label.x, label_lat=label.y)
        west, south, east, north = mask.bounds
        display_layers = {"district": fc(district_features), "dongs": fc(dongs), "prices": fc(prices),
                          "terrain": payload["terrain"], "terrain_missing": payload["terrain_missing"]}
        map_thematic = enrich_neighborhood_map(
            display_layers, mask, admin, self.data_dir.parent / "national_stats")
        return {"name": name, "bounds": [[south, west], [north, east]], "scope": scope,
                "terrain_grid_m": payload["terrain_coverage"].get("grid_size_m", 100),
                "terrain_coverage": payload["terrain_coverage"],
                "layers": display_layers,
                **({"map_thematic": map_thematic} if map_thematic else {})}

    def _terrain(self, folder, bounds, extent):
        """Actual Terrain Tiles DEM; never substitute an unrelated local raster."""
        import rasterio
        west,south,east,north = bounds
        mosaic, src_transform, src_bounds, acquisition = self._terrain_mosaic(extent)
        if mosaic is None:
            terrain, missing, coverage = terrain_cells(extent)
            coverage.update(acquisition)
            return None, None, None, terrain, missing, coverage, None
        dem, slope, transform = self._terrain_dem(mosaic, src_transform, src_bounds)
        height, width = dem.shape
        for filename,arr in [("terrain_dem_30m_epsg5179.tif",dem),("terrain_slope_30m_epsg5179.tif",slope)]:
            with rasterio.open(folder/filename,"w",driver="GTiff",width=width,height=height,count=1,
                               dtype="float32",crs=f"EPSG:{CRS}",transform=transform,nodata=np.nan,compress="deflate") as out:
                out.write(arr,1)
        terrain, missing, coverage = terrain_cells(extent, slope, transform)
        coverage.update(acquisition)
        # A geographically correct imageOverlay raster in Web Mercator.
        merc=Transformer.from_crs(4326,3857,always_xy=True)
        wx,sy=merc.transform(west,south);ex,ny=merc.transform(east,north)
        c0,r0=~src_transform*(wx,ny);c1,r1=~src_transform*(ex,sy)
        c0,r0=max(0,int(math.floor(c0))),max(0,int(math.floor(r0)))
        c1,r1=min(mosaic.shape[1],int(math.ceil(c1))),min(mosaic.shape[0],int(math.ceil(r1)))
        crop=mosaic[r0:r1,c0:c1];dy,dx=np.gradient(crop,abs(src_transform.e),src_transform.a)
        sl=np.arctan(np.hypot(dx,dy));aspect=np.arctan2(-dx,dy)
        illumination=np.sin(math.radians(45))*np.cos(sl)+np.cos(math.radians(45))*np.sin(sl)*np.cos(math.radians(315)-aspect)
        gray=np.nan_to_num(np.clip(illumination*210+30,0,255)).astype("uint8")
        alpha=np.where(np.isfinite(illumination),120,0).astype("uint8")
        rgba=np.dstack([gray,gray,gray,alpha])
        image=Image.fromarray(rgba);image.save(folder/"hillshade.png")
        from_merc=Transformer.from_crs(3857,4326,always_xy=True)
        iw,inorth=from_merc.transform(*(src_transform*(c0,r0)))
        ie,isouth=from_merc.transform(*(src_transform*(c1,r1)))
        data_url="data:image/png;base64,"+base64.b64encode((folder/"hillshade.png").read_bytes()).decode()
        return dem,slope,transform,terrain,missing,coverage,{"url":data_url,"image_url":data_url,"bounds":[[isouth,iw],[inorth,ie]],"opacity":.4}

    def _prepare(self, folder, area_id, lat, lon, radius, name, region_code):
        started=time.monotonic();cx,cy=TO_XY.transform(lon,lat)
        extent=box(cx-radius,cy-radius,cx+radius,cy+radius)
        ll_extent=geometry_transform(TO_LL.transform,extent)
        bounds=list(ll_extent.bounds)
        paths=self._fetch_osm(folder,bounds)
        nodes={};ways={}
        for path in paths:
            for element in ET.parse(path).getroot():
                tags={tag.attrib["k"]:tag.attrib["v"] for tag in element.findall("tag")}
                if element.tag=="node":
                    xlon,ylat=float(element.attrib["lon"]),float(element.attrib["lat"])
                    x,y=TO_XY.transform(xlon,ylat)
                    nodes[int(element.attrib["id"])]=dict(lon=xlon,lat=ylat,x=x,y=y,tags=tags,elevation_m=None,terrain_slope_deg=None)
                elif element.tag=="way":
                    ways[int(element.attrib["id"])]=dict(refs=[int(n.attrib["ref"]) for n in element.findall("nd")],tags=tags)
        terrain_layer=fc();terrain_missing=fc();coverage=None;hillshade=None;terrain_error=None
        try:
            dem,slope,tr,terrain_layer,terrain_missing,coverage,hillshade=self._terrain(folder,bounds,extent)
            if dem is not None:
                inverse=~tr
                for n in nodes.values():
                    col,row=inverse*(n["x"],n["y"]);row,col=math.floor(row),math.floor(col)
                    if 0<=row<dem.shape[0] and 0<=col<dem.shape[1]:
                        z,s=float(dem[row,col]),float(slope[row,col])
                        if math.isfinite(z):n["elevation_m"]=z
                        if math.isfinite(s):n["terrain_slope_deg"]=s
        except Exception as exc:
            terrain_error=f"표고자료 미확보: {type(exc).__name__}: {exc}"
        W=nx.Graph();V=nx.DiGraph();road_features=[]
        for wid,way in ways.items():
            tags=way["tags"];highway=tags.get("highway")
            if highway not in WALK_TYPES:continue
            access=tags.get("access","")
            walk_ok=tags.get("foot")!="no" and (access not in {"no","private"} or tags.get("foot") in {"yes","designated","permissive"})
            drive_ok=highway in DRIVE_TYPES and tags.get("motor_vehicle",tags.get("vehicle","")) not in {"no","private"} and access not in {"no","private"}
            if not (walk_ok or drive_ok):continue
            refs=way["refs"]
            for u,v in zip(refs[:-1],refs[1:]):
                if u not in nodes or v not in nodes:continue
                a,b=nodes[u],nodes[v]
                if not extent.covers(Point(a["x"],a["y"])) or not extent.covers(Point(b["x"],b["y"])):continue
                length=math.hypot(a["x"]-b["x"],a["y"]-b["y"])
                if length<.05:continue
                grade=math.degrees(math.atan2(abs(b["elevation_m"]-a["elevation_m"]),length)) if a["elevation_m"] is not None and b["elevation_m"] is not None else None
                attrs=dict(length_m=length,stairs=highway=="steps",slope_deg=grade,highway=highway,name=tags.get("name",""),osm_way_id=wid,shade=None,barrier=tags.get("barrier"))
                if walk_ok:
                    for nid in (u,v):
                        if nid not in W:W.add_node(nid,**{k:v for k,v in nodes[nid].items() if k!="tags"})
                    if not W.has_edge(u,v) or W[u][v]["length_m"]>length:W.add_edge(u,v,**attrs)
                if drive_ok:
                    for nid in (u,v):
                        if nid not in V:V.add_node(nid,**{k:v for k,v in nodes[nid].items() if k!="tags"})
                    one=tags.get("oneway") in {"yes","1","true"} or tags.get("junction")=="roundabout"
                    if tags.get("oneway")=="-1":V.add_edge(v,u,**attrs)
                    else:
                        V.add_edge(u,v,**attrs)
                        if not one:V.add_edge(v,u,**attrs)
        if len(W)<15 or W.number_of_edges()<10:
            raise RuntimeError("선택 범위에 충분한 실제 보행망이 없습니다. 반경이나 지점을 변경하세요. 가상 도로는 생성하지 않았습니다.")
        W=W.subgraph(max(nx.connected_components(W),key=len)).copy()
        V=V.subgraph(set(W)&set(V)).copy()
        if len(V):V=V.subgraph(max(nx.strongly_connected_components(V),key=len)).copy()
        # GISEngine requires a vehicle tree; explicitly fail if no real drivable network exists.
        if len(V)<3:
            raise RuntimeError("확보 범위에 연결된 차량도로망이 부족합니다. 반경이나 지점을 변경하세요.")
        wids=list(W);tree=cKDTree([(W.nodes[n]["x"],W.nodes[n]["y"]) for n in wids])
        def nearest(xlon,ylat):
            distance,index=tree.query(TO_XY.transform(xlon,ylat));return wids[int(index)],float(distance)
        def spread(pool,count,spacing=130):
            if not pool:return []
            first=min(pool,key=lambda nid:(W.nodes[nid]["x"]-cx)**2+(W.nodes[nid]["y"]-cy)**2)
            selected=[first];remaining=set(pool)-{first}
            while remaining and len(selected)<count:
                best=max(remaining,key=lambda nid:min((W.nodes[nid]["x"]-W.nodes[s]["x"])**2+(W.nodes[nid]["y"]-W.nodes[s]["y"])**2 for s in selected))
                distance=min(math.hypot(W.nodes[best]["x"]-W.nodes[s]["x"],W.nodes[best]["y"]-W.nodes[s]["y"]) for s in selected)
                if distance<spacing:break
                selected.append(best);remaining.remove(best)
            return selected
        # No invented thematic observations: null means not measured for this region.
        def metrics(nid):
            return dict(older_rate_pct=None,registered_disability_rate_pct=None,recipient_rate_pct=None,
                        elderly_pct=None,disabled_pct=None,welfare_pct=None,station_gap_pct=None,
                        price_per_m2_manwon=None,price_per_m2=None,price_n_transactions=None,
                        slope_deg=round(W.nodes[nid]["terrain_slope_deg"],2) if W.nodes[nid]["terrain_slope_deg"] is not None else None,
                        vehicle_access_m=0. if nid in V else None,vehicle_access_score=1. if nid in V else None)
        buildings=[];landmarks=[];station_objects=[]
        def add_poi(osm_id,tags,geometry,center):
            if not extent.covers(Point(*TO_XY.transform(center.x,center.y))):return
            poi_name=tags.get("name","")
            rail_modes = {"train", "subway", "light_rail", "monorail", "tram"}
            is_station = tags.get("railway") in {"station", "halt"} or (
                tags.get("public_transport") == "station"
                and (tags.get("station") in rail_modes or any(tags.get(mode) == "yes" for mode in rail_modes)))
            if is_station and poi_name:
                nid,snap=nearest(center.x,center.y)
                station_objects.append(dict(id=f"station_{osm_id}",name=poi_name,lon=center.x,lat=center.y,node_id=nid,snap_m=round(snap,1),type="station",osm_id=osm_id))
            kind="park" if tags.get("leisure")=="park" else tags.get("amenity")
            if poi_name and (kind=="park" or kind in LANDMARK_TYPES):
                landmarks.append(feat(mapping(geometry),dict(name=poi_name,kind=kind,osm_id=osm_id,source="OpenStreetMap")))
        for nid,n in nodes.items():
            if n["tags"]:add_poi(f"node/{nid}",n["tags"],Point(n["lon"],n["lat"]),Point(n["lon"],n["lat"]))
        for wid,way in ways.items():
            refs=way["refs"]
            if len(refs)<4 or refs[0]!=refs[-1] or any(n not in nodes for n in refs):continue
            poly=Polygon([(nodes[n]["lon"],nodes[n]["lat"]) for n in refs])
            if not poly.is_valid or poly.is_empty:continue
            tags=way["tags"]
            if tags.get("building") not in {None,"no"} and extent.covers(geometry_transform(TO_XY.transform,poly)):
                buildings.append(feat(mapping(poly),{k:v for k,v in dict(osm_id=f"way/{wid}",building=tags.get("building"),name=tags.get("name"),house_number=tags.get("addr:housenumber"),levels=tags.get("building:levels"),source="OpenStreetMap").items() if v is not None}))
            add_poi(f"way/{wid}",tags,poly,poly.representative_point())
        # Same-name station nodes/polygons are de-duplicated only when geographically adjacent.
        stations=[]
        for s in station_objects:
            if not any(x["name"]==s["name"] and math.hypot(*np.subtract(TO_XY.transform(x["lon"],x["lat"]),TO_XY.transform(s["lon"],s["lat"])))<200 for x in stations):stations.append(s)
        connected_stations=[s for s in stations if s["snap_m"]<=300]
        station_nodes=sorted({s["node_id"] for s in connected_stations})
        station_names={n:" · ".join(sorted({s["name"] for s in connected_stations if s["node_id"]==n})) for n in station_nodes}
        station_d,station_paths=nx.multi_source_dijkstra(W,station_nodes,weight="length_m") if station_nodes else ({},{})
        candidates=[]
        inside_radius=lambda n:math.hypot(W.nodes[n]["x"]-cx,W.nodes[n]["y"]-cy)<=radius
        pool=[n for n in V if W.degree(n)>=2 and inside_radius(n)]
        if len(pool)<3:
            raise RuntimeError("선택 반경 안에서 실제 차량도로에 연결된 후보 지점을3개 이상 확보하지 못했습니다. 반경이나 지점을 변경하세요.")
        for i,nid in enumerate(spread(pool,28)):
            n=W.nodes[nid];m=metrics(nid)
            m.update(station_distance_m=round(station_d[nid],1) if nid in station_d else None,
                     nearest_station_name=station_names.get(station_paths[nid][0]) if nid in station_paths else None)
            street=next((a["name"] for _,_,a in V.edges(nid,data=True) if a.get("name")),"")
            candidates.append(dict(id=f"hub_{i+1:02d}",name=f"{name} 조사후보 {i+1:02d}",lon=n["lon"],lat=n["lat"],node_id=nid,
                                   adm_cd=None,adm_name=None,legal_name=None,nearest_station_name=m["nearest_station_name"],metrics=m,
                                   street_name=street,street_name_status="OSM 인접 도로명" if street else "인접 도로명 미등록",
                                   kind="survey_candidate",status="공실 미확인·유휴공간 조사 후보지"))
        residential=[n for n in W if W.degree(n)>=2 and inside_radius(n) and any(a.get("highway") in {"residential","living_street","service"} for _,_,a in W.edges(n,data=True))]
        demand=[]
        for i,nid in enumerate(spread(residential or [n for n in W if inside_radius(n)],24)):
            n=W.nodes[nid];m=metrics(nid)
            demand.append(dict(id=f"demand_{i+1:02d}",name=f"출발표본 {i+1:02d}",lon=n["lon"],lat=n["lat"],node_id=nid,
                               adm_cd=None,adm_name=None,population=None,weight=1.,sampling_weight=1.,metrics=m,
                               older_rate_pct=None,registered_disability_rate_pct=None,recipient_rate_pct=None,station_gap_pct=None))
        if len(demand)<2:
            raise RuntimeError("선택 반경 안의 실제 출발 도로 표본이 부족합니다. 반경이나 지점을 변경하세요.")
        WW=nx.subgraph_view(W,filter_edge=lambda u,v:not W[u][v]["stairs"])
        matrix=[];wmatrix=[];routes={c["id"]:{} for c in candidates};wroutes={c["id"]:{} for c in candidates}
        def path_feature(path,props):
            coords=[[W.nodes[n]["lon"],W.nodes[n]["lat"]] for n in path]
            if len(coords)==1:coords.append(coords[0].copy())
            return feat({"type":"LineString","coordinates":coords},{"mode":"walk",**props})
        for d in demand:
            lengths,paths=nx.single_source_dijkstra(W,d["node_id"],weight="length_m")
            wl,wp=nx.single_source_dijkstra(WW,d["node_id"],weight="length_m")
            matrix.append([round(lengths[c["node_id"]],1) if c["node_id"] in lengths else None for c in candidates])
            wmatrix.append([round(wl[c["node_id"]],1) if c["node_id"] in wl else None for c in candidates])
            for c in candidates:
                n=c["node_id"];props=dict(candidate_id=c["id"],demand_id=d["id"])
                if n in paths:routes[c["id"]][d["id"]]=path_feature(paths[n],{**props,"length_m":round(lengths[n],1)})
                if n in wp:wroutes[c["id"]][d["id"]]=path_feature(wp[n],{**props,"length_m":round(wl[n],1),"mobility":"wheelchair"})
        roadlabels=[];by_name={}
        for u,v,a in W.edges(data=True):
            coords=[[W.nodes[u]["lon"],W.nodes[u]["lat"]],[W.nodes[v]["lon"],W.nodes[v]["lat"]]]
            road_features.append(feat({"type":"LineString","coordinates":coords},{**a,"length_m":round(a["length_m"],1),"walk_allowed":True,"drive_allowed":V.has_edge(u,v) or V.has_edge(v,u),"source":"OpenStreetMap"}))
            if a["name"]:by_name.setdefault(a["name"],[]).append((u,v,a))
        priority={"primary":0,"secondary":1,"tertiary":2,"residential":3}
        for roadname,edges in sorted(by_name.items(),key=lambda item:min(priority.get(e[2]["highway"],9) for e in item[1])):
            u,v,a=max(edges,key=lambda e:e[2]["length_m"])
            if sum(e[2]["length_m"] for e in edges)<120:continue
            a1,b1=W.nodes[u],W.nodes[v];px,py=(a1["x"]+b1["x"])/2,(a1["y"]+b1["y"])/2
            ll=TO_LL.transform(px,py);angle=math.degrees(math.atan2(b1["y"]-a1["y"],b1["x"]-a1["x"]))
            if angle>90:angle-=180
            if angle< -90:angle+=180
            roadlabels.append(feat({"type":"Point","coordinates":list(ll)},dict(name=roadname,highway=a["highway"],label_priority=priority.get(a["highway"],9),angle_deg=round(angle,1),length_m=round(sum(e[2]["length_m"] for e in edges),1))))
            if len(roadlabels)>=35:break
        destinations=[]
        for s in connected_stations[:5]:
            n=W.nodes[s["node_id"]]
            destinations.append({**s,"id":"destination_"+s["id"],"name":s["name"]+"역 접근 예시","lon":n["lon"],"lat":n["lat"],"facility_lon":s["lon"],"facility_lat":s["lat"],"access_note":"OSM 역 대표좌표의 인근 도로점; 출입구·엘리베이터 미검증"})
        for l in landmarks:
            if l["properties"]["kind"] not in {"hospital","library","community_centre","townhall"}:continue
            from shapely.geometry import shape
            p=shape(l["geometry"]).representative_point();nid,snap=nearest(p.x,p.y)
            if snap>250:continue
            n=W.nodes[nid];destinations.append(dict(id=f"destination_{len(destinations)}",name=l["properties"]["name"]+" 접근 예시",lon=n["lon"],lat=n["lat"],node_id=nid,type=l["properties"]["kind"],snap_m=round(snap,1),facility_lon=p.x,facility_lat=p.y,access_note="OSM 시설 대표점 인근 실제 도로점; 출입구 현장검증 아님"))
            if len(destinations)>=10:break
        assumptions=[
            "지도 영역은 선택 좌표에서 동서·남북 각각 지정 반경만큼의 조사 사각 범위다. 행정구역 경계가 아니다.",
            "도로·건물·시설은 해당 범위에서 직접 받은 실제 OSM 자료다. OSM에 미등록된 시설·통행 제약이 있을 수 있다.",
            "후보는 실제 차량도로에 연결된 조사 지점이다. 건물 공실·소유권·정차공간은 확인하지 않았다.",
            "출발 표본은 주거도로 노드에서 공간적으로 분산한 시나리오 표본이다. 실제 인구를 배분하지 않았으며 도달률은 표본 기준이다.",
            "이 지역 사회통계·주택가격은 별도 검증 자료를 연결하기 전에는 결측이다. 동작구 지표를 복사하지 않는다.",
            "역까지의 거리는 실제 보행망의 최단거리다. 역 대표좌표 스냅은 출입구·승강기·승차시간을 뜻하지 않는다.",
            "약30m DEM의 지형경사와 도로 끝점 표고차는 실제 보도 경사·턱·결빙 관측값이 아니다.",
            "기후·보행속도·DRT 대기시간은 시연 가정이며 운영 성과나 건강영향을 입증하지 않는다."]
        if terrain_error:assumptions.append(terrain_error)
        prepared_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        sources=[dict(name="실제 도로·보행로·건물·시설",publisher="OpenStreetMap contributors",url="https://www.openstreetmap.org/copyright",method="공식 Map API 영역 분할·원본 XML 영속 캐시",license="ODbL")]
        if hillshade:sources.append(dict(name="실제 표고·지형경사",publisher="Mapzen Terrain Tiles / USGS",url="https://registry.opendata.aws/terrain-tiles/",method="Terrarium z12 DEM → EPSG:5179 30m 격자"))
        network_stats=dict(walk_nodes=len(W),walk_edges=W.number_of_edges(),drive_nodes=len(V),drive_edges=V.number_of_edges(),candidate_count=len(candidates),demand_count=len(demand),area=name,distance_crs="EPSG:5179",graph_direction="보행 양방향, 차량 OSM 일방통행 반영")
        layers=dict(district=fc(),dongs=fc(),prices=fc(),terrain=terrain_layer,terrain_missing=terrain_missing,
                    roads=fc(road_features),stations=fc([feat({"type":"Point","coordinates":[s["lon"],s["lat"]]},s) for s in stations]),buildings=fc(buildings),landmarks=fc(landmarks),roadlabels=fc(roadlabels))
        from shapely.geometry import shape
        layers["landmarklabels"]=fc([feat(mapping(shape(l["geometry"]).representative_point()),{**l["properties"],"label_priority":1 if l["properties"]["kind"]=="hospital" else 3}) for l in landmarks])
        availability=dict(roads=True,buildings=bool(buildings),stations=bool(stations),terrain=bool(terrain_layer["features"]),social=False,prices=False,administrative_boundary=False)
        data_status=dict(roads="loaded",buildings="loaded" if buildings else "not_observed",stations="loaded" if stations else "not_observed",terrain="loaded" if hillshade else "unavailable",social="not_loaded",prices="not_loaded",administrative_boundary="study_extent_only")
        origins=[{k:v for k,v in d.items() if k in {"id","name","lon","lat","node_id"}} for d in demand[:3]]
        bootstrap=dict(area_id=area_id,area_name=name,region_name=name,region_code=region_code,layers=layers,hubs=candidates,candidates=candidates,
                       demand_points=demand,origins=origins,destinations=destinations,projectcenter=[lat,lon],center=[lat,lon],bounds=[[bounds[1],bounds[0]],[bounds[3],bounds[2]]],
                       graph_coverage_bbox=bounds,radius_m=radius,sources=sources,assumptions=assumptions,network_stats=network_stats,availability=availability,data_status=data_status,
                       prepared_at=prepared_at)
        self._set_extent(bootstrap, lat, lon, radius)
        if hillshade:bootstrap["hillshade"]=hillshade
        if coverage:bootstrap["terrain_coverage"]=coverage
        context=dict(area_id=area_id,candidates=candidates,demand_points=demand,distance_matrix_m=matrix,wheelchair_distance_matrix_m=wmatrix,
                     candidate_routes=routes,wheelchair_candidate_routes=wroutes,assumptions=assumptions,sources=sources,network_stats=network_stats,
                     availability=availability,metric_availability=dict(social=False,price=False,slope=bool(terrain_layer["features"]),station=bool(connected_stations),vehicle=True),
                     scope="실제 도로 노드의 시나리오 표본; 실제 수혜인구 또는 공실 건물의 위치가 아님")
        for layer_name,layer in layers.items():write_json(folder/f"{layer_name}.geojson",layer)
        write_json(folder/"candidate_context.json",context)
        with open(folder/"graphs.pkl","wb") as out:pickle.dump(dict(walk=W,drive=V),out,pickle.HIGHEST_PROTOCOL)
        write_json(folder/"GIS_metadata.json",dict(version=VERSION,area_id=area_id,region_name=name,region_code=region_code,center=[lat,lon],radius_m=radius,
                   extent_kind="projected_square_not_administrative_boundary",analysis_crs="EPSG:5179",output_crs="EPSG:4326",network_stats=network_stats,
                   raw_osm_parts=len(paths),raw_osm_nodes=len(nodes),raw_osm_ways=len(ways),buildings=len(buildings),landmarks=len(landmarks),stations=len(stations),
                   layer_counts={k:len(v["features"]) for k,v in layers.items()},availability=availability,data_status=data_status,sources=sources,limitations=assumptions,
                   prepared_at=prepared_at,preparation_seconds=round(time.monotonic()-started,2),terrain_error=terrain_error,terrain_coverage=coverage))
        # Completion marker is written last, so incomplete acquisition is never presented as ready.
        write_json(folder/"bootstrap.json",bootstrap)

