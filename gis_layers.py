"""Derived analytical display layers, preserving observation spatial units."""
import json
from functools import lru_cache
from math import isfinite
from pathlib import Path

import numpy as np
import pandas as pd
from pyproj import Transformer
from shapely.geometry import shape, mapping, Point, box
from shapely.ops import transform, unary_union

STATION_BUFFER_M = 500
SEOUL_STATION_CATALOG = Path(__file__).with_name("data") / "station_buffer_seoul_tdata.json"
SEOUL_STATION_SOURCE = "https://t-data.seoul.go.kr/dataprovide/trafficdataviewfile.do?data_id=36"


@lru_cache(maxsize=1)
def _seoul_station_catalog():
    if not SEOUL_STATION_CATALOG.is_file():
        return {}
    return json.loads(SEOUL_STATION_CATALOG.read_text(encoding="utf-8"))


def _layer_features(layers, name):
    return (layers.get(name) or {}).get("features", [])


def _projected_polygon(layers, name, to_xy):
    polygons = [
        transform(to_xy.transform, shape(feature["geometry"]))
        for feature in _layer_features(layers, name)
        if (feature.get("geometry") or {}).get("type") in {"Polygon", "MultiPolygon"}
    ]
    return unary_union(polygons) if polygons else None


def _station_study_extent(bootstrap, to_xy):
    layers = bootstrap.get("layers", {})
    national = str(bootstrap.get("area_id", "")).startswith("area_")
    extent = _projected_polygon(layers, "collection_extent" if national else "district", to_xy)
    if extent is None and national:
        center = bootstrap.get("center")
        radius = bootstrap.get("radius_m")
        if center and radius:
            x, y = to_xy.transform(center[1], center[0])
            extent = box(x - radius, y - radius, x + radius, y + radius)
    return extent


def _enrich_station_buffer_points(bootstrap, to_xy, to_ll):
    layers = bootstrap["layers"]
    national = str(bootstrap.get("area_id", "")).startswith("area_")
    extent = _station_study_extent(bootstrap, to_xy)
    if extent is None or extent.is_empty:
        return
    station_catalog = _seoul_station_catalog()
    official_default = not national and any(
        source.get("url") == SEOUL_STATION_SOURCE for source in bootstrap.get("sources", [])
    )
    # The default network layer omits official stations without a nearby walk
    # node. Those stations still count for the independent straight-distance test.
    points = [] if official_default and station_catalog else list(_layer_features(layers, "stations"))
    seen = {
        tuple(feature["geometry"]["coordinates"])
        for feature in points if (feature.get("geometry") or {}).get("type") == "Point"
    }
    official_count = 0
    for lon, lat, name in station_catalog.get("stations", []):
        point = Point(*to_xy.transform(lon, lat))
        if (lon, lat) in seen or extent.distance(point) > STATION_BUFFER_M:
            continue
        points.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
            "properties": {"name": name, "source": "서울 T Data 역사마스터"},
        })
        seen.add((lon, lat))
        official_count += 1
    layers["station_buffer_points"] = {"type": "FeatureCollection", "features": points}

    if official_default and station_catalog:
        coverage = extent.buffer(STATION_BUFFER_M)
        scope = "동작구 경계와 주변 500m · 서울 T Data 수도권 광역·도시철도"
    elif national and bootstrap.get("data_status", {}).get("stations") in {"loaded", "not_observed"}:
        coverage = extent
        scope = "OpenStreetMap 철도역 수집 범위"
    else:
        coverage = None
        scope = None
    if coverage is not None:
        layers["station_buffer_coverage"] = {
            "type": "FeatureCollection",
            "features": [{
                "type": "Feature", "geometry": mapping(transform(to_ll.transform, coverage)),
                "properties": {"scope": scope},
            }],
        }
    bootstrap["station_buffer_reference"] = {
        "radius_m": STATION_BUFFER_M,
        "distance_crs": "EPSG:5179" if national else "EPSG:5186",
        "coverage_scope": scope,
        **({"catalog_source": station_catalog["source"], "catalog_count": official_count}
           if official_count else {}),
    }


def candidate_station_buffer(bootstrap, candidates):
    """Classify observed station proximity and preserve incomplete edge coverage."""
    layers = bootstrap.get("layers", {})
    national = str(bootstrap.get("area_id", "")).startswith("area_")
    to_xy = Transformer.from_crs(4326, 5179 if national else 5186, always_xy=True)
    points_layer = "station_buffer_points" if "station_buffer_points" in layers else "stations"
    stations = [
        (transform(to_xy.transform, shape(feature["geometry"])), feature.get("properties", {}).get("name"))
        for feature in _layer_features(layers, points_layer)
        if (feature.get("geometry") or {}).get("type") == "Point"
    ]
    coverage = _projected_polygon(layers, "station_buffer_coverage", to_xy)
    if coverage is None and national and bootstrap.get("data_status", {}).get("stations") in {
        "loaded", "not_observed"
    }:
        coverage = _station_study_extent(bootstrap, to_xy)

    result = []
    for candidate in candidates:
        lon, lat = candidate.get("lon"), candidate.get("lat")
        status, distance, name = "unknown", None, None
        if lon is not None and lat is not None and isfinite(lon) and isfinite(lat):
            point = Point(*to_xy.transform(lon, lat))
            if stations:
                distance, name = min(
                    ((point.distance(station), station_name) for station, station_name in stations),
                    key=lambda item: item[0],
                )
            if distance is not None and distance <= STATION_BUFFER_M:
                status = "inside"
            elif coverage is not None and coverage.covers(point) and point.distance(coverage.boundary) >= STATION_BUFFER_M:
                status = "outside"
        result.append({
            "station_buffer_status": status,
            "station_buffer_distance_m": distance,
            "station_buffer_nearest_name": name,
        })
    return result


def enrich_analysis_layers(bootstrap):
    layers=bootstrap.setdefault("layers",{})
    empty={"type":"FeatureCollection","features":[]}
    for dong in layers.get("dongs",empty)["features"]:
        point=shape(dong["geometry"]).representative_point()
        dong.setdefault("properties",{}).update(label_lon=point.x,label_lat=point.y)
    if "analysis" not in layers:
        dongs=layers.get("dongs",empty)["features"]
        prices=layers.get("prices",empty)["features"]
        keys=["elderly_pct","disability_pct","welfare_pct"]
        valid=[d for d in dongs if all(d.get("properties",{}).get(k) is not None for k in keys)]
        # All administrative observations must be present; do not normalize only a convenient subset.
        if valid and len(valid)==len(dongs) and prices:
            frame=pd.DataFrame([{k:d["properties"][k] for k in keys} for d in dongs])
            ranks=frame.rank(pct=True,method="average").mean(axis=1).to_numpy()
            low,high=np.quantile(ranks,[1/3,2/3])
            intersections=[]
            for i,d in enumerate(dongs):
                dp=d["properties"];dg=shape(d["geometry"])
                social_class=0 if ranks[i]<=low else (1 if ranks[i]<=high else 2)
                for price in prices:
                    pp=price["properties"];pg=shape(price["geometry"])
                    if not dg.intersects(pg):continue
                    part=dg.intersection(pg)
                    if part.is_empty or part.geom_type not in {"Polygon","MultiPolygon"}:continue
                    value=pp.get("price_per_m2_manwon")
                    price_class=None if value is None else (0 if value<1400 else (1 if value<1800 else 2))
                    props={**dp,**pp,"adm_name":dp.get("name"),"adm_cd":dp.get("adm_cd"),
                           "legal_name":pp.get("legal_name",pp.get("name")),"social_index":round(float(ranks[i]),6),
                           "social_class":social_class,"price_class":price_class,
                           "observation_note":"행정동 사회지표와 법정동 가격의 표시용 교차면; 교차구역별 재추정 아님"}
                    intersections.append({"type":"Feature","geometry":mapping(part),"properties":props})
            layers["analysis"]={"type":"FeatureCollection","features":intersections}
            bootstrap["bivariate_method"]={"social_fields":keys,"social_year":2024,"price_year":2025,
              "social_method":"동작구 15동 3지표의 동등가중 백분위평균; 1/3·2/3분위 분류",
              "social_cutpoints":[float(low),float(high)],"price_breaks_manwon_per_m2":[1400,1800],
              "interpretation":"탐색적 비교도; 검증된 취약성 지수 또는 주민소득 아님"}
        else:
            layers["analysis"]={"type":"FeatureCollection","features":[]}
    # Rebuild display buffers even for an older persisted bootstrap. The complete
    # metric circles remain separately available; clipping never changes scoring.
    national=bootstrap.get("area_id","").startswith("area_")
    crs=5179 if national else 5186
    toxy=Transformer.from_crs(4326,crs,always_xy=True)
    toll=Transformer.from_crs(crs,4326,always_xy=True)
    _enrich_station_buffer_points(bootstrap, toxy, toll)
    clip_features=layers.get("analysis_boundary" if national else "district",empty)["features"]
    clip_geometries=[transform(toxy.transform,shape(f["geometry"])) for f in clip_features
                     if f.get("geometry",{}).get("type") in {"Polygon","MultiPolygon"}]
    clip_mask=unary_union(clip_geometries) if clip_geometries else None
    clip_name="analysis_radius" if national else "district_boundary"
    if clip_mask is None and national and bootstrap.get("radius_m"):
        center=bootstrap.get("projectcenter",bootstrap.get("center"))
        if center:
            clip_mask=Point(*toxy.transform(center[1],center[0])).buffer(float(bootstrap["radius_m"]),resolution=64)
    buffers=[];full_buffers=[]
    for station in layers.get("station_buffer_points", layers.get("stations", empty))["features"]:
        if station.get("geometry",{}).get("type")!="Point":continue
        circle=transform(toxy.transform,shape(station["geometry"])).buffer(STATION_BUFFER_M,resolution=48)
        props={"name":station.get("properties",{}).get("name","역"),"radius_m":STATION_BUFFER_M,
               "kind":"euclidean_proximity","distance_crs":f"EPSG:{crs}",
               "note":"역 대표좌표 500m 직선거리; 보행 도달권 아님"}
        full_buffers.append({"type":"Feature","geometry":mapping(transform(toll.transform,circle)),
                             "properties":{**props,"display_clipped":False}})
        display=circle.intersection(clip_mask) if clip_mask is not None else circle
        if display.is_empty or display.geom_type not in {"Polygon","MultiPolygon"}:continue
        buffers.append({"type":"Feature","geometry":mapping(transform(toll.transform,display)),
                        "properties":{**props,"display_clipped":clip_mask is not None,
                                      "display_clip_to":clip_name if clip_mask is not None else None,
                                      "full_circle_layer":"station_buffers_full"}})
    layers["station_buffers"]={"type":"FeatureCollection","features":buffers}
    layers["station_buffers_full"]={"type":"FeatureCollection","features":full_buffers}
    bootstrap["station_buffer_display_version"]="metric500m_clipped_v1"
    return bootstrap
