
"""Actual-network GIS routing and candidate context for an explicitly assumed research demonstration."""
from pathlib import Path
import json,pickle,math
import networkx as nx,numpy as np
from scipy.spatial import cKDTree
from pyproj import Transformer

class GISEngine:
    def __init__(self,data_dir:Path):
        self.data_dir=Path(data_dir)
        self._bootstrap=json.loads((self.data_dir/"bootstrap.json").read_text(encoding="utf8"))
        from gis_layers import enrich_analysis_layers
        enrich_analysis_layers(self._bootstrap)
        self._context=json.loads((self.data_dir/"candidate_context.json").read_text(encoding="utf8"))
        sampling_file = self.data_dir / "dongjak_sampling_extent.geojson"
        if sampling_file.is_file():
            self._bootstrap["layers"]["sampling_extent"] = json.loads(sampling_file.read_text(encoding="utf8"))
        with open(self.data_dir/"graphs.pkl","rb") as graph_file:
            graphs=pickle.load(graph_file)
        self.walk=graphs["walk"];self.drive=graphs["drive"]
        self.transform=Transformer.from_crs(4326,5186,always_xy=True)
        self._ids=list(self.walk)
        self._tree=cKDTree([(self.walk.nodes[n]["x"],self.walk.nodes[n]["y"]) for n in self._ids])
        self._drive_ids=list(self.drive)
        self._drive_tree=cKDTree([(self.drive.nodes[n]["x"],self.drive.nodes[n]["y"]) for n in self._drive_ids])
        self._hubs={h["id"]:h for h in self._bootstrap["hubs"]}
        self._destinations={d["id"]:d for d in self._bootstrap["destinations"]}
        self._condition_cache={}
    def bootstrap(self)->dict:
        return self._bootstrap
    def _snap(self,lon,lat,drive=False):
        xy=self.transform.transform(float(lon),float(lat))
        tree,ids=(self._drive_tree,self._drive_ids) if drive else (self._tree,self._ids)
        dist,index=tree.query(xy)
        return ids[int(index)],float(dist)
    def _feature(self,path,mode="walk",props=None):
        graph=self.drive if mode=="drive" else self.walk
        coords=[[graph.nodes[n]["lon"],graph.nodes[n]["lat"]] for n in path]
        if len(coords)==1:coords.append(coords[0].copy())
        return {"type":"Feature","geometry":{"type":"LineString","coordinates":coords},"properties":{"mode":mode,**(props or {})}}
    def get_candidate_context(self,settings=None)->dict:
        settings=settings or {}
        mobility=settings.get("mobility","standard")
        condition=settings.get("condition","normal")
        nested=settings.get("settings") or {}
        threshold=float(nested.get("ice_slope_deg",settings.get("ice_slope_deg",10)))
        if condition!="ice":
            if mobility!="wheelchair":return self._context
            return {**self._context,"distance_matrix_m":self._context["wheelchair_distance_matrix_m"],"candidate_routes":self._context["wheelchair_candidate_routes"],"active_mobility":"wheelchair","active_condition":condition}
        key=(condition,mobility,threshold)
        if key in self._condition_cache:return self._condition_cache[key]
        def permitted(u,v):
            a=self.walk[u][v]
            return not (mobility=="wheelchair" and a.get("stairs")) and not (a.get("slope_deg") is not None and a["slope_deg"]>=threshold)
        G=nx.subgraph_view(self.walk,filter_edge=permitted)
        matrix=[];routes={c["id"]:{} for c in self._context["candidates"]}
        for d in self._context["demand_points"]:
            lengths,paths=nx.single_source_dijkstra(G,d["node_id"],weight="length_m")
            matrix.append([round(lengths[c["node_id"]],1) if c["node_id"] in lengths else None for c in self._context["candidates"]])
            for c in self._context["candidates"]:
                if c["node_id"] in paths:routes[c["id"]][d["id"]]=self._feature(paths[c["node_id"]],props={"candidate_id":c["id"],"demand_id":d["id"],"condition":"ice","mobility":mobility})
        result={**self._context,"distance_matrix_m":matrix,"candidate_routes":routes,"active_mobility":mobility,"active_condition":condition,"assumptions":self._context["assumptions"]+[f"결빙 시연: DEM 기반 도로 끝점 고도차 경사가 {threshold:g}° 이상인 구간을 차단하는 가정. 실제 결빙 관측이 아님."]}
        self._condition_cache[key]=result
        return result
    def analyze(self,payload:dict)->dict:
        payload=payload or {}
        mobility=payload.get("mobility","standard")
        condition=payload.get("condition","normal")
        settings=payload.get("settings") or {}
        ice_threshold=max(1,min(35,float(settings.get("ice_slope_deg",10))))
        wait=max(0,min(60,float(settings.get("wait_min",8))))
        hub_open=bool(settings.get("hub_open",True))
        origin=payload.get("origin") or self._bootstrap["origins"][0]
        source,snap_m=self._snap(origin["lon"],origin["lat"])
        dest=self._destinations.get(payload.get("destination_id")) or next(iter(self._destinations.values()))
        target=dest["node_id"]
        dest_drive,_=self._snap(dest["lon"],dest["lat"],drive=True)
        chosen=payload.get("hub_ids")
        if chosen is None:chosen=[payload["hub_id"]] if payload.get("hub_id") else list(self._hubs)
        hubs=[self._hubs[h] for h in chosen if h in self._hubs]
        speed={"standard":1.2,"slow":.75,"wheelchair":.85}.get(mobility,1.2)
        assumptions=list(self._bootstrap["assumptions"])
        assumptions += [f"보행 기준속도 {speed:g}m/s; 지형 고도차 부담계수 1+0.035×|경사도|, 계단 보행속도 상한0.55m/s.",
                        "폭염은 보행속도0.8배 가정. 실외노출시간은 보행과 실외대기의 합이며 열스트레스·건강영향의 실측값이 아님.",
                        f"결빙은 DEM 고도차 경사 {ice_threshold:g}° 이상 구간 차단 가정. 차량은 실제 도로망에서 평균18km/h 가정.",
                        "Hub가 열려 있으면 대기는 실내, 차량 이동은 냉난방되는 실내로 가정. 실제 운영조건은 미확인.",
                        "통합대안은 선택된 접근경로의 제설·보행환경 개선을 가정하며 계단의 휠체어 통과 제한은 유지한다."]
        def cost(u,v,a,improved=False):
            if mobility=="wheelchair" and a.get("stairs"):return None
            slope=a.get("slope_deg") or 0.
            if condition=="ice" and slope>=ice_threshold and not improved:return None
            sp=min(speed,.55 if mobility=="standard" else .4) if a.get("stairs") else speed
            sp=sp/(1+.035*abs(slope))
            if condition=="heat" and not improved:sp*=.8
            return a["length_m"]/max(sp,.15)/60
        def walk_path(u,v,improved=False):
            return nx.shortest_path(self.walk,u,v,weight=lambda a,b,d:cost(a,b,d,improved))
        def stats(path,mode,improved=False):
            length=0.;minutes=0.
            G=self.drive if mode=="drive" else self.walk
            for u,v in zip(path[:-1],path[1:]):
                a=G[u][v];length+=a["length_m"]
                minutes+=a["length_m"]/(18_000/60) if mode=="drive" else cost(u,v,a,improved)
            return length,minutes
        def unreachable(route_id,name,warnings):
            return {"id":route_id,"name":name,"reachable":False,"geometry":None,"segments":{"type":"FeatureCollection","features":[]},"metrics":{"total_min":None,"outdoor_min":None,"walk_m":None,"drive_m":None,"wait_min":None},"warnings":warnings}
        def baseline():
            if snap_m>350:return unreachable("baseline","기존 보행 경로",["출발지가 확보된 실제 도로망에서350m보다 멉니다. 도로망 내 출발예시를 선택하세요."])
            try:
                path=walk_path(source,target);length,minutes=stats(path,"walk")
                warns=[f"입력 좌표에서 실제 도로 노드로 {snap_m:.0f}m 스냅. 스냅 구간은 경로·시간에 포함하지 않음."] if snap_m>10 else []
                feat=self._feature(path)
                return {"id":"baseline","name":"기존 보행 경로","reachable":True,"geometry":feat,"segments":{"type":"FeatureCollection","features":[feat]},"metrics":{"total_min":round(minutes,2),"outdoor_min":round(minutes,2),"walk_m":round(length,1),"drive_m":0.,"wait_min":0.},"warnings":warns}
            except (nx.NetworkXNoPath,nx.NodeNotFound):return unreachable("baseline","기존 보행 경로",["현재 이동·기후 가정에서 도달 가능한 보행 경로가 없습니다."])
        def hub_route(improved=False):
            route_id="integrated" if improved else "hub_drt";name="접근로 개선·Hub·DRT" if improved else "Hub·DRT 연계"
            if snap_m>350:return unreachable(route_id,name,["출발지가 확보된 실제 도로망에서350m보다 멉니다."])
            options=[]
            for hub in hubs:
                hn=hub["node_id"]
                try:
                    before=walk_path(source,hn,improved)
                    vehicle=nx.shortest_path(self.drive,hn,dest_drive,weight="length_m")
                    after=walk_path(dest_drive,target,improved)
                    wl1,wm1=stats(before,"walk",improved);dl,dm=stats(vehicle,"drive");wl2,wm2=stats(after,"walk",improved)
                    rest=3. if condition=="heat" and hub_open else 0.
                    outdoor=wm1+wm2+(0 if hub_open else wait)
                    total=wm1+wm2+dm+wait+rest
                    options.append((total,hub,before,vehicle,after,dict(total_min=round(total,2),outdoor_min=round(outdoor,2),walk_m=round(wl1+wl2,1),drive_m=round(dl,1),wait_min=wait,rest_min=rest)))
                except (nx.NetworkXNoPath,nx.NodeNotFound):continue
            if not options:return unreachable(route_id,name,["선택한 Hub와 목적지를 현재의 보행·차량 도로망으로 연결하지 못했습니다."])
            _,hub,before,vehicle,after,metrics=min(options,key=lambda x:x[0])
            seg=[self._feature(before,"walk"),self._feature(vehicle,"drive"),self._feature(after,"walk")]
            coords=[]
            for f in seg:
                part=f["geometry"]["coordinates"]
                coords.extend(part[1:] if coords and coords[-1]==part[0] else part)
            warns=["DRT 배차·차량·승하차는 시연 가정이며 실제 운행계획이 아닙니다.","Hub 후보의 실제 공실·사용권·정차공간은 미확인입니다."]
            if not hub_open:warns.append("Hub 닫힘: 실내 대기·휴식 편익을 적용하지 않았습니다.")
            if improved:warns.append("접근로 개선을 적용한 가상 대안입니다. 실제 공사 가능성은 검증하지 않았습니다.")
            return {"id":route_id,"name":name,"reachable":True,"hub_id":hub["id"],"geometry":{"type":"Feature","geometry":{"type":"LineString","coordinates":coords},"properties":{"route_id":route_id}},"segments":{"type":"FeatureCollection","features":seg},"metrics":metrics,"warnings":warns}
        routes=[baseline(),hub_route(),hub_route(True)]
        blocked=[]
        for u,v,a in self.walk.edges(data=True):
            reason="계단 통과 제한" if mobility=="wheelchair" and a.get("stairs") else ("결빙 차단 시연 가정" if condition=="ice" and (a.get("slope_deg") or 0)>=ice_threshold else None)
            if reason:
                blocked.append(self._feature([u,v],props={"reason":reason,"slope_deg":a.get("slope_deg")}))
                if len(blocked)>=1000:break
        return {"routes":routes,"recommended_hub_id":next((r.get("hub_id") for r in routes if r["id"]=="integrated" and r["reachable"]),None),"assumptions":assumptions,"blocked_edges":{"type":"FeatureCollection","features":blocked},"network_stats":self._bootstrap["network_stats"],"origin_snap_m":round(snap_m,1),"destination":dest}

