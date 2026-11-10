"""Verified local support layers; no API keys, invented facilities or forecasts.

Normal application calls only read packaged JSON. The optional preparation CLI
converts the explicitly downloaded public source files and original DEM into
auditable cache files. Source schedules and access restrictions remain intact.
"""
from __future__ import annotations

import argparse
import copy
import csv
from datetime import datetime, timezone, timedelta
from functools import lru_cache
import hashlib
import io
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parent
SUPPORT_DIR = ROOT / "data" / "support"
LAYER_FILES = {
    "bus_stops": "dongjak_bus_stops.json",
    "heat_shelters": "dongjak_heat_shelters.json",
    "cold_shelters": "dongjak_cold_shelters.json",
    "terrain_aspect": "dongjak_terrain_aspect_nodes.json",
}


def _fc(features=()):
    return {"type": "FeatureCollection", "features": list(features)}


def _save(path, value):
    Path(path).write_text(json.dumps(value, ensure_ascii=False, allow_nan=False,
                                    separators=(",", ":")), encoding="utf-8")


@lru_cache(maxsize=4)
def _read_cache(folder_string):
    folder=Path(folder_string)
    metadata_path=folder/"support_metadata.json"
    metadata=json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.is_file() else {}
    layers={key:json.loads((folder/name).read_text(encoding="utf-8")) if (folder/name).is_file() else _fc()
            for key,name in LAYER_FILES.items()}
    return layers,metadata


def get_support_layers(area_id="dongjak", bootstrap=None, *, data_dir=None):
    """Return support observations matched to the requested region.

    ``complete`` concerns field/operational completeness, which is unverified.
    ``source_snapshot_complete`` in metadata instead records a full download.
    Missing or unsupported regions return empty collections, not observed zero.
    """
    bootstrap=bootstrap or {}
    requested=str(area_id or bootstrap.get("area_id") or "dongjak")
    supported=requested=="dongjak" and bootstrap.get("area_id", "dongjak")=="dongjak"
    if not supported:
        regional = bootstrap.get("regional_support") if bootstrap.get("area_id") == requested else None
        if regional and regional.get("area_id") == requested:
            layers = bootstrap.get("layers", {})
            return {
                "layers": {key: copy.deepcopy(layers.get(key, _fc())) for key in LAYER_FILES},
                "availability": copy.deepcopy(regional["availability"]),
                "metadata": copy.deepcopy(regional["metadata"]),
                "sources": copy.deepcopy(regional["sources"]),
            }
        return {
            "layers":{key:_fc() for key in LAYER_FILES},
            "availability":{key:{"available":False,"count":0,"complete":False,"scope":"not_acquired_for_requested_area"} for key in LAYER_FILES},
            "metadata":{"requested_area_id":requested,"scope":"Dongjak-only public source cache",
                        "status":"not_acquired","missing_is_not_zero":True,
                        "limitations":["요청 지역의 버스·쉼터·사면방향을 확보하지 않았으며 동작구 값을 복사하지 않음."]},
            "sources":[],
        }
    folder=Path(data_dir) if data_dir is not None else SUPPORT_DIR
    if folder.name!="support" and (folder/"support").is_dir():folder=folder/"support"
    layers,metadata=_read_cache(str(folder.resolve()))
    availability={}
    for key,layer in layers.items():
        count=len(layer.get("features",[]))
        availability[key]={"available":count>0,"count":count,"complete":False,
                           "scope":"Dongjak boundary plus500m" if key=="bus_stops" else
                                   "observed Dongjak walking-network nodes" if key=="terrain_aspect" else "Dongjak boundary"}
    return {"layers":copy.deepcopy(layers),"availability":availability,
            "metadata":copy.deepcopy(metadata),"sources":copy.deepcopy(metadata.get("sources",[]))}


def _xlsx_records(path):
    """Read the source's simple first worksheet without adding an Excel dependency."""
    ns={"s":"http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as archive:
        strings=[]
        if "xl/sharedStrings.xml" in archive.namelist():
            strings=["".join(node.itertext()) for node in ET.fromstring(archive.read("xl/sharedStrings.xml")).findall("s:si",ns)]
        rows=[]
        for row in ET.fromstring(archive.read("xl/worksheets/sheet1.xml")).findall(".//s:row",ns):
            values={}
            for cell in row.findall("s:c",ns):
                item=cell.find("s:v",ns);inline=cell.find("s:is",ns)
                value=item.text if item is not None else "".join(inline.itertext()) if inline is not None else ""
                if cell.get("t")=="s" and value:value=strings[int(value)]
                values["".join(c for c in cell.get("r","") if c.isalpha())]=value
            rows.append(values)
        headers=rows.pop(0)
        return [{name:row.get(column,"") for column,name in headers.items()} for row in rows]


def _point_feature(lon, lat, properties):
    return {"type":"Feature","geometry":{"type":"Point","coordinates":[float(lon),float(lat)]},
            "properties":{**properties,"lon":float(lon),"lat":float(lat)}}


def dem_gradients(elevation, dx, dy):
    """Return slope and downslope bearing from a north-up projected DEM."""
    import numpy as np

    south, east = np.gradient(elevation, dy, dx)
    slope = np.degrees(np.arctan(np.hypot(east, south)))
    bearing = (np.degrees(np.arctan2(-east, south)) + 360) % 360
    valid = np.isfinite(elevation)
    padded = np.pad(valid, 1, constant_values=False)
    neighborhood = np.logical_and.reduce([
        padded[row:row+valid.shape[0], col:col+valid.shape[1]]
        for row in range(3) for col in range(3)
    ])
    slope[~neighborhood] = np.nan
    bearing[~neighborhood | (slope < 2)] = np.nan
    return slope, bearing


def sample_terrain_aspect(walking, dem_path):
    """Sample the original DEM at actual walking nodes, without extrapolation."""
    import numpy as np
    import rasterio
    from pyproj import Transformer

    features = []
    valid_slopes = 0
    with rasterio.open(dem_path) as src:
        if src.crs is None or not src.crs.is_projected or src.crs.linear_units != "metre":
            raise ValueError("A projected metric DEM is required.")
        if src.transform.a <= 0 or src.transform.e >= 0 or src.transform.b or src.transform.d:
            raise ValueError("A north-up DEM is required.")
        resolution = [abs(src.transform.a), abs(src.transform.e)]
        elevation = src.read(1, masked=True).astype(float).filled(np.nan)
        slope, bearing = dem_gradients(elevation, *resolution)
        project = Transformer.from_crs(4326, src.crs, always_xy=True)
        for node_id, node in walking.nodes(data=True):
            lon, lat = node["lon"], node["lat"]
            row, col = src.index(*project.transform(lon, lat))
            if not (0 <= row < src.height and 0 <= col < src.width):
                continue
            valid_slopes += int(np.isfinite(slope[row, col]))
            if np.isfinite(bearing[row, col]):
                aspect = round(float(bearing[row, col]), 4) % 360
                features.append(_point_feature(lon, lat, {
                    "id": f"terrain_node_{node_id}", "node_id": int(node_id),
                    "slope_deg": round(float(slope[row, col]), 4), "aspect_deg": aspect,
                    "terrain_aspect_deg": aspect, "source_resolution_m": resolution[0],
                    "metric_type": "terrain_orientation_proxy_not_weather_observation",
                }))
        metadata = {
            "available": bool(features), "node_count": len(walking),
            "valid_slope_nodes": valid_slopes, "valid_aspect_nodes": len(features),
            "null_aspect_nodes": len(walking)-len(features),
            "source_crs": src.crs.to_string(), "source_resolution_m": resolution,
            "source_DEM_filename": Path(dem_path).name,
            "method": "30m DEM 중심차분 하향 사면 방위각. 0° 북, 90° 동, 180° 남, 270° 서",
            "flat_slope_threshold_deg": 2,
            "mask_handling": "3×3 주변 유효 셀 필요. 범위 밖·결측·평탄 지점 방향 없음.",
        }
    return _fc(features), metadata


def prepare_support_cache(raw_dir, dem_path=None):
    """Convert keyless official downloads; never create replacement locations."""
    import numpy as np
    from pyproj import Transformer
    from shapely.geometry import Point,shape
    from shapely.ops import transform,unary_union
    from collections import Counter

    raw_dir=Path(raw_dir);SUPPORT_DIR.mkdir(parents=True,exist_ok=True)
    bootstrap=json.loads((ROOT/"data/bootstrap.json").read_text(encoding="utf-8"))
    toxy=Transformer.from_crs(4326,5186,always_xy=True)
    district_ll=unary_union([shape(f["geometry"]) for f in bootstrap["layers"]["district"]["features"]])
    district_xy=transform(toxy.transform,district_ll);near_xy=district_xy.buffer(500)
    retrieved=datetime.now(timezone(timedelta(hours=9))).isoformat()
    files={name:raw_dir/name for name in ["bus.xlsx","heat.csv","cold.csv"]}
    provenance={name:{"bytes":path.stat().st_size,"sha256":hashlib.sha256(path.read_bytes()).hexdigest()}
                for name,path in files.items()}
    bus_rows=_xlsx_records(files["bus.xlsx"])
    heat_rows=list(csv.DictReader(io.StringIO(files["heat.csv"].read_bytes().decode("cp949"))))
    cold_rows=list(csv.DictReader(io.StringIO(files["cold.csv"].read_bytes().decode("cp949"))))
    bus=[];seen=set();bus_invalid=0;river_excluded=0;bus_duplicates=0
    for row in bus_rows:
        if row.get("정류소타입")=="한강선착장":river_excluded+=1;continue
        try:lon,lat=float(row["X좌표"]),float(row["Y좌표"])
        except (KeyError,ValueError,TypeError):bus_invalid+=1;continue
        if not (math.isfinite(lon+lat) and 124<lon<132 and 32<lat<40):bus_invalid+=1;continue
        if not near_xy.covers(Point(*toxy.transform(lon,lat))):continue
        node=str(row["NODE_ID"]).strip()
        if node in seen:bus_duplicates+=1;continue
        seen.add(node);ars=str(row.get("ARS_ID","")).strip()
        if ars.isdigit():ars=ars.zfill(5)
        bus.append(_point_feature(lon,lat,dict(id="bus_"+node,name=row.get("정류소명",""),kind="bus_stop",
            node_id_official=node,ars_id=ars,stop_type=row.get("정류소타입"),inside_dongjak=district_ll.covers(Point(lon,lat)),
            source_id="OA-15067",source_reference_date="2026-09-02",retrieved_at=retrieved,
            coordinate_crs="EPSG:4326",service_operation_verified=False,
            source_note="공식 정류소 대표좌표; 운행노선·시간표·저상버스·승하차 접근조건은 별도 확인")))

    def shelters(rows,kind):
        points=[];stats={"source_rows":len(rows),"explicit_dongjak_rows":0,"missing_coordinates":0,
                         "coordinates_outside_dongjak":0,"inside_geometry_but_other_address":0,"duplicate_ids":0}
        seen_ids=set()
        for row in rows:
            address=row.get("도로명주소","") or row.get("지번주소","")
            declared="동작구" in address or row.get("위치코드","").startswith("11590")
            if declared:stats["explicit_dongjak_rows"]+=1
            try:lon,lat=float(row["경도"]),float(row["위도"])
            except (KeyError,ValueError,TypeError):
                if declared:stats["missing_coordinates"]+=1
                continue
            if not math.isfinite(lon+lat):
                if declared:stats["missing_coordinates"]+=1
                continue
            inside=district_ll.covers(Point(lon,lat))
            if not declared:
                if inside:stats["inside_geometry_but_other_address"]+=1
                continue
            if not inside:stats["coordinates_outside_dongjak"]+=1;continue
            category1=row.get("시설구분1","");category2=row.get("시설구분2","")
            access_raw=row.get("이용구분") or None
            restricted=access_raw=="특정인" or "특정계층" in category1 or "회원" in category2
            access_scope="restricted" if restricted else "general_public" if access_raw=="누구나" else "not_specified"
            source_record=row.get("순번") or hashlib.sha256(json.dumps(row,ensure_ascii=False,sort_keys=True).encode()).hexdigest()[:16]
            source_id="OA-21065" if kind=="heat_shelter" else "OA-21066"
            record_id=("heat_" if kind=="heat_shelter" else "cold_")+source_record
            if record_id in seen_ids:stats["duplicate_ids"]+=1;continue
            seen_ids.add(record_id)
            operation={"basic":{"days":row.get("기본운영_요일") or None,
                                 "start":row.get("기본운영_시작시간") or None,"end":row.get("기본운영_종료시간") or None},
                       "extended":{"enabled_source":row.get("연장운영_운영여부") or None,
                                   "days":row.get("연장운영_요일") or None,"start":row.get("연장운영_시작시간") or None,"end":row.get("연장운영_종료시간") or None},
                       "additional":{"enabled_source":row.get("추가운영_운영여부") or None,
                                     "days":row.get("추가운영_요일") or None,"start":row.get("추가운영_시작시간") or None,"end":row.get("추가운영_종료시간") or None}}
            basic=operation["basic"]
            hours=(f"{basic['days']} {basic['start']}–{basic['end']}" if all(basic.values()) else None)
            notes=row.get("비고") or None
            points.append(_point_feature(lon,lat,dict(id=record_id,name=row.get("쉼터명칭", ""),kind=kind,
                address=address,inside_dongjak=True,facility_class_1=category1,facility_class_2=category2,
                access_scope=access_scope,access_scope_raw=access_raw,public_access_confirmed=True if access_scope=="general_public" else False if restricted else None,
                operation=operation,operation_days=basic["days"],open_time=basic["start"],close_time=basic["end"],hours=hours,
                operation_note=notes,source_use_status=row.get("사용여부") or None,use_status=row.get("사용여부") or None,
                operation_start_date=None,operation_end_date=None,operating_now=None,
                season_type="summer_heat" if kind=="heat_shelter" else "winter_cold",
                reference_year=int(row["시설년도"]) if row.get("시설년도","").isdigit() else None,
                source_id=source_id,source_record_id=source_record,retrieved_at=retrieved,registration_only=True,
                current_vacancy_verified=False,hub_use_right_verified=False,capacity=None,
                source_note="지정 쉼터 목록이며 현재 개방·일반인 이용·거점 전환 사용권을 뜻하지 않음")))
        stats["included_points"]=len(points)
        stats["access_scope_counts"]=dict(Counter(p["properties"]["access_scope"] for p in points))
        stats["reference_years"]=sorted({p["properties"]["reference_year"] for p in points if p["properties"]["reference_year"] is not None})
        return points,stats

    heat,heat_stats=shelters(heat_rows,"heat_shelter")
    cold,cold_stats=shelters(cold_rows,"cold_shelter")
    _save(SUPPORT_DIR/LAYER_FILES["bus_stops"],_fc(bus))
    _save(SUPPORT_DIR/LAYER_FILES["heat_shelters"],_fc(heat))
    _save(SUPPORT_DIR/LAYER_FILES["cold_shelters"],_fc(cold))

    terrain_features=[];terrain_stats={"available":False,"reason":"source_DEM_not_supplied"}
    if dem_path is not None:
        import rasterio,pickle
        from rasterio.crs import CRS
        dem_path=Path(dem_path)
        with rasterio.open(dem_path) as src:
            if src.crs!=CRS.from_epsg(5186):raise ValueError("The original Dongjak DEM must be EPSG:5186.")
            z=src.read(1,masked=True).filled(np.nan).astype(float)
            dx,dy=abs(src.transform.a),abs(src.transform.e)
            if src.transform.b or src.transform.d:raise ValueError("Rotated DEM needs explicit handling.")
            slope,aspect=dem_gradients(z,dx,dy)
            with open(ROOT/"data/graphs.pkl","rb") as stream:walking=pickle.load(stream)["walk"]
            valid_slopes=0;valid_aspects=0
            for node_id,node in walking.nodes(data=True):
                lon,lat=float(node["lon"]),float(node["lat"])
                row,col=src.index(*toxy.transform(lon,lat))
                value_slope=None;value_aspect=None
                if 0<=row<z.shape[0] and 0<=col<z.shape[1]:
                    if np.isfinite(slope[row,col]):value_slope=round(float(slope[row,col]),4);valid_slopes+=1
                    if np.isfinite(aspect[row,col]):value_aspect=round(float(aspect[row,col]),4);valid_aspects+=1
                terrain_features.append(_point_feature(lon,lat,dict(id="terrain_node_"+str(node_id),node_id=int(node_id),
                    slope_deg=value_slope,aspect_deg=value_aspect,terrain_aspect_deg=value_aspect,
                    source_resolution_m=dx,source_grid_row=int(row),source_grid_col=int(col),
                    aspect_status="derived_from_original_DEM" if value_aspect is not None else "masked_or_flat_or_outside_DEM",
                    metric_type="terrain_orientation_proxy_not_weather_observation")))
            terrain_stats={"available":valid_aspects>0,"node_count":len(terrain_features),"valid_slope_nodes":valid_slopes,
                "valid_aspect_nodes":valid_aspects,"null_aspect_nodes":len(terrain_features)-valid_aspects,
                "source_crs":"EPSG:5186","source_resolution_m":[dx,dy],"source_DEM_filename":dem_path.name,
                "source_DEM_sha256":hashlib.sha256(dem_path.read_bytes()).hexdigest(),
                "method":"Original30mDEM central difference: east gradient=dZ/dx; north gradient=-dZ/drow; downslope bearing=atan2(-east,-north) mod360",
                "aspect_convention":{"north":0,"east":90,"south":180,"west":270},
                "flat_slope_threshold_deg":2.,"flat_handling":"slope<2° has null aspect; no arbitrary orientation",
                "mask_handling":"3×3source-neighborhood must be valid; missing pixels are not filled",
                "sampling":"actual OSM walking-node coordinates sampled at original DEM cell; no100m aggregation/interpolation",
                "reference_observation_year":"individual Terrain Tiles observation years unverified",
                "not_measured":["solar radiation","street/building shade","air/surface temperature","actual icing","health risk"]}
    _save(SUPPORT_DIR/LAYER_FILES["terrain_aspect"],_fc(terrain_features))
    source_info=[
        dict(id="OA-15067",name="서울시 버스정류소 위치정보",publisher="서울특별시 미래첨단교통과",reference_date="2026-09-02",
             url="https://data.seoul.go.kr/dataList/OA-15067/A/1/datasetView.do",retrieved_at=retrieved,license="공공누리1유형",
             download_url="https://datafile.seoul.go.kr/bigfile/iot/inf/nio_download.do?&useCache=false",
             download_parameters={"infId":"OA-15067","seq":"58","infSeq":"1"},api_key_required=False),
        dict(id="OA-21065",name="서울시 무더위쉼터",publisher="서울특별시 재난안전실 재난안전예방과 / 서울안전누리",reference_years=heat_stats["reference_years"],
             url="https://data.seoul.go.kr/dataList/OA-21065/S/1/datasetView.do",retrieved_at=retrieved,license="공공누리1유형",
             download_url="https://datafile.seoul.go.kr/bigfile/iot/sheet/csv/download.do",api_key_required=False,
             note="2026.8.10. 이후 시설면적·이용가능인원·비고 제공중단 안내; 미제공 capacity는null"),
        dict(id="OA-21066",name="서울시 한파쉼터",publisher="서울특별시 재난안전실 재난안전예방과 / 서울안전누리",reference_year=None,
             url="https://data.seoul.go.kr/dataList/OA-21066/S/1/datasetView.do",retrieved_at=retrieved,license="공공누리1유형",
             download_url="https://datafile.seoul.go.kr/bigfile/iot/sheet/csv/download.do",api_key_required=False,
             note="원자료CSV에 시설기준연도·전체시즌기간이없으므로2026운영실적으로재정의하지않음"),
        dict(id="terrain_tiles",name="Mapzen Terrain Tiles / Terrarium",publisher="Mapzen / underlying USGS and other open DEMs",
             url="https://registry.opendata.aws/terrain-tiles/",retrieved="2026-11-03",observation_year=None,
             note="동작구 약30m원DEM 기반 방향proxy; 100m집계격자가아님"),
    ]
    metadata={"schema_version":1,"scope":"explicit Dongjak research area; buses include500m adjacent buffer",
        "prepared_at":retrieved,"source_snapshot_complete":True,"complete_definition":"field coverage/current operation/accessibility completeness remains unverified",
        "files":LAYER_FILES,"raw_source_sha256":provenance,"sources":source_info,
        "bus_stops":{"source_rows":len(bus_rows),"included_points":len(bus),"inside_dongjak":sum(p["properties"]["inside_dongjak"] for p in bus),
            "invalid_coordinates_source_rows":bus_invalid,"same_official_NODE_ID_duplicates_removed":bus_duplicates,"river_ferry_rows_excluded":river_excluded,
            "scope":"actual district boundary +500m; complete official snapshot filtered spatially",
            "coordinate_validation":"X≈126–127/Y≈37–38: actual values are longitude/latitude EPSG4326; source page mixes WGS84 and EPSG5179 labels, so metricbuffer uses reprojection to5186",
            "types":dict(Counter(p["properties"]["stop_type"] for p in bus)),
            "interpretation":"stop-point locations, not timetable/route/low-floor service availability"},
        "heat_shelters":heat_stats,"cold_shelters":cold_stats,"terrain_aspect":terrain_stats,
        "spatial_validation":"shelter address/location-code must identify Dongjak and point must be inside actual district polygon; no geocoding or nearest-district imputation",
        "access_scope_definition":{"general_public":"source explicitly says 누구나","restricted":"source says 특정인/특정계층/회원",
            "not_specified":"source does not explicitly establish universal access; public facility category alone is insufficient"},
        "seasons":{"heat_shelters":"summer_heat list; source basic weekday/hour schedule preserved; calendar start/end not supplied",
            "cold_shelters":"winter_cold list; use_yn and text remarks preserved; exact season dates/current opening not inferred"},
        "limitations":["등록쉼터가현재열려있거나누구나이용가능하다고일괄가정하지않음.",
            "동일시설이무더위·한파목록에각각등록될수있어두종류의수를단순합산해고유시설총수로해석하지않음.",
            "기존쉼터는소유권·실제공실·Hub전환사용권을확인한후보공간이아님.",
            "제공범위밖지역은미확보이며빈FeatureCollection을실측0개로해석하지않음.",
            "버스정류소대표좌표에는운행빈도·노선·저상차량·승하차장애·신호횡단여건이포함되지않음.",
            "사면방향은거시지형proxy이며실제일사량·그늘·노면온도·결빙발생실측또는예측이아님."]}
    _save(SUPPORT_DIR/"support_metadata.json",metadata)
    _read_cache.cache_clear()
    return metadata


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-from",type=Path,required=True,help="Folder containing official bus.xlsx/heat.csv/cold.csv downloads")
    parser.add_argument("--dem-path",type=Path)
    args=parser.parse_args()
    info=prepare_support_cache(args.prepare_from,args.dem_path)
    print(json.dumps({key:info.get(key) for key in ["bus_stops","heat_shelters","cold_shelters","terrain_aspect"]},ensure_ascii=True))
