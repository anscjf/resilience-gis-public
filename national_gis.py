"""Bounded, cached acquisition of actual Korean local GIS from OSM.

The requested rectangle is a study extent, not an administrative boundary. Social
and housing observations are deliberately absent until a separately verified
statistics service attaches observations at their original spatial granularity.
"""
from __future__ import annotations

from pathlib import Path
import base64
import hashlib
import io
import json
import math
import pickle
import threading
import time
import xml.etree.ElementTree as ET

import networkx as nx
import numpy as np
import requests
from PIL import Image
from pyproj import Transformer
from scipy.spatial import cKDTree
from shapely.geometry import Point, Polygon, LineString, box, mapping
from shapely.ops import transform as geometry_transform

from gis_engine import GISEngine


VERSION = "national-actual-osm-v2"
ADMIN_VERSION = "exact-admin-join-v3"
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


def _download(url, path, *, min_interval=1.1, timeout=70):
    """Single-user public-data requests, with persistent raw cache and no proxy."""
    global LAST_REQUEST
    path = Path(path)
    if path.exists() and path.stat().st_size:
        return path.read_bytes(), True
    with HTTP_LOCK:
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


class NationalGISEngine(GISEngine):
    def __init__(self, data_dir):
        super().__init__(data_dir)
        self.transform = TO_XY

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
    def __init__(self, data_dir: Path, default_engine=None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.default_engine = default_engine
        self._engines = {}
        self._lock = threading.RLock()
        self._admin = None

    def get_engine(self, area_id):
        if area_id in {"dongjak", "default", None} and self.default_engine is not None:
            return self.default_engine
        if not isinstance(area_id, str) or not area_id.startswith("area_") or not all(
                c in "0123456789abcdef" for c in area_id[5:]) or len(area_id) != 17:
            raise ValueError("유효하지 않은 분석지역 ID입니다.")
        with self._lock:
            if area_id not in self._engines:
                folder = self.data_dir / area_id
                if not (folder / "bootstrap.json").is_file():
                    raise ValueError("아직 준비되지 않은 분석지역입니다.")
                self._engines[area_id] = NationalGISEngine(folder)
            return self._engines[area_id]

    def prepare_region(self, lat, lon, radius_m=1200, region_name=None,
                       region_code=None, name=None, **kwargs):
        lat, lon, radius_m = float(lat), float(lon), float(radius_m)
        if not math.isfinite(lat + lon + radius_m) or not (32 <= lat <= 39.5 and 124 <= lon <= 132):
            raise ValueError("대한민국 주변의 유효한 위도·경도가 필요합니다.")
        if not 300 <= radius_m <= 2000:
            raise ValueError("분석 반경은 300~2,000m 범위여야 합니다.")
        radius_m = int(round(radius_m))
        request = {"lat": round(lat, 6), "lon": round(lon, 6), "radius_m": radius_m,
                   "region_code": str(region_code or ""), "version": VERSION}
        area_id = "area_" + hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:12]
        folder = self.data_dir / area_id
        with self._lock:
            cached = (folder / "bootstrap.json").is_file() and (folder / "graphs.pkl").is_file()
            if not cached:
                folder.mkdir(parents=True, exist_ok=True)
                self._prepare(folder, area_id, lat, lon, radius_m,
                              str(region_name or name or "선택지역"), region_code)
                self._engines.pop(area_id, None)
            engine = self.get_engine(area_id)
            self._enrich_administration(engine, lat, lon, radius_m)
            bootstrap = engine.bootstrap()
        return {"area_id": area_id, "status": "ready", "cache_hit": cached,
                "area_name": bootstrap["area_name"], "bootstrap": bootstrap,
                "availability": bootstrap["availability"], "data_status": bootstrap["data_status"]}

    def _enrich_administration(self, engine, lat, lon, radius):
        """Use exact polygon containment; county statistics remain county context."""
        import geopandas as gpd
        from shapely.geometry import shape
        from gis_layers import enrich_analysis_layers
        bootstrap,context=engine._bootstrap,engine._context
        if bootstrap.get("administration_enriched_version")==ADMIN_VERSION:return
        try:
            if self._admin is None:
                path=self.data_dir/"admin"/"HangJeongDong_ver20261001.geojson"
                _download("https://raw.githubusercontent.com/vuski/admdongkor/master/ver20261001/HangJeongDong_ver20261001.geojson",path,timeout=120)
                self._admin=gpd.read_file(path).to_crs(4326)
            admin=self._admin
            cx,cy=TO_XY.transform(lon,lat)
            extent_ll=geometry_transform(TO_LL.transform,box(cx-radius,cy-radius,cx+radius,cy+radius))
            circle_ll=geometry_transform(TO_LL.transform,Point(cx,cy).buffer(radius,resolution=64))
            indices=admin.sindex.query(extent_ll,predicate="intersects")
            selected=admin.iloc[sorted(set(int(i) for i in indices))]
            counties=set(str(v) for v in selected["sgg"])
            regional={};lookup=None
            try:
                from national_stats import lookup_region_stats
                lookup=lookup_region_stats
            except ImportError:pass
            for county_code in counties:
                rows=admin[admin["sgg"].astype(str)==county_code]
                fullname=str(rows.iloc[0]["adm_nm"]).rsplit(" ",1)[0]
                regional[county_code]=lookup(fullname,region_code=county_code) if lookup else None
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
                rows=admin[admin["sgg"].astype(str)==county]
                geom=rows.geometry.union_all()
                district_features.append(feat(mapping(geom),dict(name=str(rows.iloc[0]["adm_nm"]).rsplit(" ",1)[0],county_code=county,kind="administrative_boundary",boundary_year="2026-10-01",source="SGIS 기반 admdongkor 재가공")))
            bootstrap["layers"]["district"]=fc(district_features)
            dong_features=[]
            for _,row in selected.iterrows():
                full=str(row["adm_nm"])
                dong_features.append(feat(mapping(row.geometry),dict(name=full.rsplit(" ",1)[-1],adm_name=full.rsplit(" ",1)[-1],adm_full_name=full,
                    adm_cd=str(row["adm_cd"]),adm_cd2=str(row["adm_cd2"]),county_code=str(row["sgg"]),
                    elderly_pct=None,disability_pct=None,welfare_pct=None,boundary_year="2026-10-01",kind="administrative_boundary")))
            bootstrap["layers"]["dongs"]=fc(dong_features)
            bootstrap["layers"]["analysis_boundary"]=fc([feat(mapping(circle_ll),dict(name="분석 반경",radius_m=radius,kind="analysis_radius_not_administrative_boundary",distance_crs="EPSG:5179"))])
            bootstrap["availability"]["administrative_boundary"]=True
            bootstrap["data_status"]["administrative_boundary"]="loaded_actual_administrative_polygons"
            bootstrap["regional_statistics"]=list(x for x in regional.values() if x is not None)
            context["regional_statistics"]=bootstrap["regional_statistics"]
            bootstrap["availability"]["regional_statistics"]=bool(bootstrap["regional_statistics"])
            bootstrap["data_status"]["social"]="county_context_only" if bootstrap["regional_statistics"] else "not_loaded"
            source=dict(name="전국 행정동 경계",publisher="SGIS 기반 vuski/admdongkor 재가공",url="https://github.com/vuski/admdongkor/tree/master/ver20261001",year="2026-10-01",detail="행정동·구 공간 포함관계; 지적 경계가 아님",license="CC BY 4.0 (repository)")
            bootstrap["sources"].append(source);context["sources"].append(source)
            bootstrap["assumptions"][0]="분석망은 선택 좌표 주변 사각 수집범위이며, 원형 분석반경·실제 행정경계는 별도 레이어로 구분한다."
            context["assumptions"][0]=bootstrap["assumptions"][0]
            bootstrap["administration_enriched_version"]=ADMIN_VERSION
            bootstrap["layers"].pop("analysis",None)
            enrich_analysis_layers(bootstrap)
            for key in ["district","dongs","analysis_boundary","station_buffers","analysis"]:
                write_json(engine.data_dir/f"{key}.geojson",bootstrap["layers"][key])
            write_json(engine.data_dir/"bootstrap.json",bootstrap)
            write_json(engine.data_dir/"candidate_context.json",context)
            metadata_path=engine.data_dir/"GIS_metadata.json"
            metadata=json.loads(metadata_path.read_text(encoding="utf8"))
            metadata.update(administration_source=source,administrative_dongs=len(dong_features),administrative_counties=len(district_features),
                            county_codes=sorted(counties),availability=bootstrap["availability"],data_status=bootstrap["data_status"],
                            social_granularity="시군구 맥락; 동별 점수에 사용하지 않음",
                            unmatched_admin_points=[p["id"] for p in context["candidates"]+context["demand_points"] if p.get("adm_cd") is None])
            write_json(metadata_path,metadata)
        except Exception as exc:
            bootstrap["layers"]["analysis_boundary"]=fc([feat(mapping(geometry_transform(TO_LL.transform,Point(*TO_XY.transform(lon,lat)).buffer(radius,resolution=64))),dict(name="분석 반경",kind="analysis_radius_not_administrative_boundary",radius_m=radius))])
            bootstrap["layers"]["district"]=fc();bootstrap["layers"]["dongs"]=fc()
            bootstrap["availability"]["administrative_boundary"]=False
            bootstrap["data_status"]["administrative_boundary"]="unavailable"
            bootstrap["assumptions"].append(f"전국 행정경계 연결 실패: {type(exc).__name__}: {exc}. 분석반경만 표시함.")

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

    def _terrain(self, folder, bounds, extent):
        """Actual Terrain Tiles DEM; never substitute an unrelated local raster."""
        import rasterio
        from rasterio.transform import from_bounds
        from rasterio.warp import calculate_default_transform, reproject, Resampling
        west,south,east,north = bounds
        zoom=12; total=2**zoom
        def tile(lon,lat):
            return int((lon+180)/360*total), int((1-math.asinh(math.tan(math.radians(lat)))/math.pi)/2*total)
        left,top=tile(west,north);right,bottom=tile(east,south)
        mosaic=np.zeros(((bottom-top+1)*256,(right-left+1)*256),dtype="float32")
        for x in range(left,right+1):
            for y in range(top,bottom+1):
                path=self.data_dir/"terrain_tiles"/str(zoom)/str(x)/f"{y}.png"
                raw,_=_download(f"https://s3.amazonaws.com/elevation-tiles-prod/terrarium/{zoom}/{x}/{y}.png",path,min_interval=.25)
                rgb=np.asarray(Image.open(io.BytesIO(raw)).convert("RGB"),dtype=np.float32)
                mosaic[(y-top)*256:(y-top+1)*256,(x-left)*256:(x-left+1)*256]=rgb[:,:,0]*256+rgb[:,:,1]+rgb[:,:,2]/256-32768
        half=20037508.342789244;tile_width=half*2/total
        src_bounds=(-half+left*tile_width,half-(bottom+1)*tile_width,-half+(right+1)*tile_width,half-top*tile_width)
        src_transform=from_bounds(*src_bounds,mosaic.shape[1],mosaic.shape[0])
        transform,width,height=calculate_default_transform(3857,CRS,mosaic.shape[1],mosaic.shape[0],*src_bounds,resolution=30)
        dem=np.full((height,width),np.nan,dtype="float32")
        reproject(mosaic,dem,src_transform=src_transform,src_crs=3857,dst_transform=transform,dst_crs=CRS,
                  src_nodata=None,dst_nodata=np.nan,resampling=Resampling.bilinear)
        gy,gx=np.gradient(dem,30.,30.);slope=np.degrees(np.arctan(np.hypot(gx,gy)))
        for filename,arr in [("terrain_dem_30m_epsg5179.tif",dem),("terrain_slope_30m_epsg5179.tif",slope)]:
            with rasterio.open(folder/filename,"w",driver="GTiff",width=width,height=height,count=1,
                               dtype="float32",crs=f"EPSG:{CRS}",transform=transform,nodata=np.nan,compress="deflate") as out:
                out.write(arr,1)
        terrain=[]
        # Display exact100m projected cells; source slope samples remain approximately30m.
        minx,miny,maxx,maxy=extent.bounds;inverse=~transform
        for x1 in range(int(math.floor(minx/100))*100,int(math.ceil(maxx/100))*100,100):
            for y1 in range(int(math.floor(miny/100))*100,int(math.ceil(maxy/100))*100,100):
                cell=box(x1,y1,x1+100,y1+100)
                if not extent.covers(cell.centroid):continue
                col0,row0=inverse*(x1,y1+100);col1,row1=inverse*(x1+100,y1)
                row0,row1=max(0,int(math.floor(row0))),min(height,int(math.ceil(row1)))
                col0,col1=max(0,int(math.floor(col0))),min(width,int(math.ceil(col1)))
                if row1<=row0 or col1<=col0:continue
                value=float(np.nanmean(slope[row0:row1,col0:col1]))
                if math.isfinite(value):
                    terrain.append(feat(mapping(geometry_transform(TO_LL.transform,cell)),{"slope_deg":round(value,2),"cell_m":100,"source":"Terrain Tiles DEM","aggregation":"100m cell intersecting30m raster samples mean"}))
        # A geographically correct imageOverlay raster in Web Mercator.
        merc=Transformer.from_crs(4326,3857,always_xy=True)
        wx,sy=merc.transform(west,south);ex,ny=merc.transform(east,north)
        c0,r0=~src_transform*(wx,ny);c1,r1=~src_transform*(ex,sy)
        c0,r0=max(0,int(math.floor(c0))),max(0,int(math.floor(r0)))
        c1,r1=min(mosaic.shape[1],int(math.ceil(c1))),min(mosaic.shape[0],int(math.ceil(r1)))
        crop=mosaic[r0:r1,c0:c1];dy,dx=np.gradient(crop,tile_width/256,tile_width/256)
        sl=np.arctan(np.hypot(dx,dy));aspect=np.arctan2(-dx,dy)
        illumination=np.sin(math.radians(45))*np.cos(sl)+np.cos(math.radians(45))*np.sin(sl)*np.cos(math.radians(315)-aspect)
        gray=np.clip(illumination*210+30,0,255).astype("uint8")
        rgba=np.dstack([gray,gray,gray,np.full_like(gray,120)])
        image=Image.fromarray(rgba);image.save(folder/"hillshade.png")
        from_merc=Transformer.from_crs(3857,4326,always_xy=True)
        iw,inorth=from_merc.transform(*(src_transform*(c0,r0)))
        ie,isouth=from_merc.transform(*(src_transform*(c1,r1)))
        data_url="data:image/png;base64,"+base64.b64encode((folder/"hillshade.png").read_bytes()).decode()
        return dem,slope,transform,fc(terrain),{"url":data_url,"image_url":data_url,"bounds":[[isouth,iw],[inorth,ie]],"opacity":.4}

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
        terrain_layer=fc();hillshade=None;terrain_error=None
        try:
            dem,slope,tr,terrain_layer,hillshade=self._terrain(folder,bounds,extent)
            inverse=~tr
            for n in nodes.values():
                col,row=inverse*(n["x"],n["y"]);row,col=int(row),int(col)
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
            is_station=tags.get("railway")=="station" or tags.get("public_transport")=="station"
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
        sources=[dict(name="실제 도로·보행로·건물·시설",publisher="OpenStreetMap contributors",url="https://www.openstreetmap.org/copyright",method="공식 Map API 영역 분할·원본 XML 영속 캐시",retrieved="2026-11-03",license="ODbL")]
        if hillshade:sources.append(dict(name="실제 표고·지형경사",publisher="Mapzen Terrain Tiles / USGS",url="https://registry.opendata.aws/terrain-tiles/",method="Terrarium z12 DEM → EPSG:5179 30m 격자",retrieved="2026-11-03"))
        network_stats=dict(walk_nodes=len(W),walk_edges=W.number_of_edges(),drive_nodes=len(V),drive_edges=V.number_of_edges(),candidate_count=len(candidates),demand_count=len(demand),area=name,distance_crs="EPSG:5179",graph_direction="보행 양방향, 차량 OSM 일방통행 반영")
        layers=dict(district=fc([feat(mapping(ll_extent),dict(name=name+" 조사범위",kind="study_extent",radius_m=radius,boundary_verified=False))]),
                    dongs=fc(),prices=fc(),terrain=terrain_layer,roads=fc(road_features),stations=fc([feat({"type":"Point","coordinates":[s["lon"],s["lat"]]},s) for s in stations]),buildings=fc(buildings),landmarks=fc(landmarks),roadlabels=fc(roadlabels))
        from shapely.geometry import shape
        layers["landmarklabels"]=fc([feat(mapping(shape(l["geometry"]).representative_point()),{**l["properties"],"label_priority":1 if l["properties"]["kind"]=="hospital" else 3}) for l in landmarks])
        availability=dict(roads=True,buildings=bool(buildings),stations=bool(stations),terrain=bool(hillshade),social=False,prices=False,administrative_boundary=False)
        data_status=dict(roads="loaded",buildings="loaded" if buildings else "not_observed",stations="loaded" if stations else "not_observed",terrain="loaded" if hillshade else "unavailable",social="not_loaded",prices="not_loaded",administrative_boundary="study_extent_only")
        origins=[{k:v for k,v in d.items() if k in {"id","name","lon","lat","node_id"}} for d in demand[:3]]
        bootstrap=dict(area_id=area_id,area_name=name,region_name=name,region_code=region_code,layers=layers,hubs=candidates,candidates=candidates,
                       demand_points=demand,origins=origins,destinations=destinations,projectcenter=[lat,lon],center=[lat,lon],bounds=[[bounds[1],bounds[0]],[bounds[3],bounds[2]]],
                       graph_coverage_bbox=bounds,radius_m=radius,sources=sources,assumptions=assumptions,network_stats=network_stats,availability=availability,data_status=data_status)
        if hillshade:bootstrap["hillshade"]=hillshade
        context=dict(area_id=area_id,candidates=candidates,demand_points=demand,distance_matrix_m=matrix,wheelchair_distance_matrix_m=wmatrix,
                     candidate_routes=routes,wheelchair_candidate_routes=wroutes,assumptions=assumptions,sources=sources,network_stats=network_stats,
                     availability=availability,metric_availability=dict(social=False,price=False,slope=bool(hillshade),station=bool(connected_stations),vehicle=True),
                     scope="실제 도로 노드의 시나리오 표본; 실제 수혜인구 또는 공실 건물의 위치가 아님")
        for layer_name,layer in layers.items():write_json(folder/f"{layer_name}.geojson",layer)
        write_json(folder/"candidate_context.json",context)
        with open(folder/"graphs.pkl","wb") as out:pickle.dump(dict(walk=W,drive=V),out,pickle.HIGHEST_PROTOCOL)
        write_json(folder/"GIS_metadata.json",dict(version=VERSION,area_id=area_id,region_name=name,region_code=region_code,center=[lat,lon],radius_m=radius,
                   extent_kind="projected_square_not_administrative_boundary",analysis_crs="EPSG:5179",output_crs="EPSG:4326",network_stats=network_stats,
                   raw_osm_parts=len(paths),raw_osm_nodes=len(nodes),raw_osm_ways=len(ways),buildings=len(buildings),landmarks=len(landmarks),stations=len(stations),
                   layer_counts={k:len(v["features"]) for k,v in layers.items()},availability=availability,data_status=data_status,sources=sources,limitations=assumptions,
                   preparation_seconds=round(time.monotonic()-started,2),terrain_error=terrain_error))
        # Completion marker is written last, so incomplete acquisition is never presented as ready.
        write_json(folder/"bootstrap.json",bootstrap)

