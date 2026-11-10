'use strict';

const $=id=>document.getElementById(id);
const CRITERIA=['demand','access_gap','slope','price','vehicle'];
const COLORS={road:'#83919a',building:'#cbc8c0',station:'#3d789d',facility:'#7b9b5d',selected:'#bb512c',candidate:'#34566f'};
const BIVARIATE=[['#e5e5e5','#abdcdc','#55b9b5'],['#dfb0d0','#aaa9cd','#568fb1'],['#c0619e','#8a62aa','#414b8f']];
const SLOPE_ALPHA=[.01,.065,.13,.22,.32];
const SLOPE_LABELS=['0~3°','3~6°','6~10°','10~15°','15° 이상'];
const SUPPORT_KEYS=['bus_stops','heat_shelters','cold_shelters','terrain_aspect'];
const DEMAND_METRICS=['older','disability','welfare'];
const DEMAND_WEIGHT_KEYS=DEMAND_METRICS.map(metric=>metric+'_demand_weight');
const PLANNING_KEYS=['selection_strategy','travel_mode','threshold_min','condition','mobility','heat_speed_factor','ice_restriction','ice_slope_threshold_deg','wheelchair_max_slope_deg','transit_mode','prefer_outside_station_500m','priority_demand_multiplier',...DEMAND_WEIGHT_KEYS];
const CONDITION_NAMES={normal:'평상시',heat:'폭염',ice:'결빙'};
const VIEW_LAYER_KEYS=['basemap','roads','buildings','landmarks','candidates','terrain','buffers','boundary','stations','social','prices'];
const MAX_HUB_COUNT=10;
const EXACT_COMBINATION_LIMIT=50000;
const S={map:null,tiles:null,center:null,centerName:'',areaId:null,data:null,availability:{},result:null,candidates:[],selected:[],focus:null,layers:{},centerMarker:null,areaCircle:null,busy:false,epoch:0,controller:null,pollTimer:null,clock:null,start:0,searchEpoch:0,searchController:null,searchResults:[],sort:{key:'rank',direction:1},query:'',messageTimer:null,cache:false,analysisMode:false,criteriaArea:null,pickMode:false,collectionRequest:null,resultRequest:null,resultCollection:null,dataName:'',pendingDirty:false,collectionDirty:false,conditionDirty:false,criterionAvailability:{},centerRevision:0};
Object.assign(S,{support:null,supportStatus:'idle',supportEpoch:null,comparison:null,comparisonRequest:null,comparisonCollection:null,busyKind:'analysis'});

function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}

function num(v){if(v===null||v===undefined||v==='')return null;const n=Number(v);return Number.isFinite(n)?n:null;}

function fmt(v,d=0){const n=num(v);return n===null?'—':n.toLocaleString('ko-KR',{minimumFractionDigits:d,maximumFractionDigits:d});}

function get(o,...keys){for(const k of keys){const v=o?.[k];if(v!==undefined&&v!==null&&v!=='')return v;}return null;}

function idOf(c){return String(get(c,'id','hub_id','candidate_id')??'');}

function xy(c){if(c?.geometry?.type==='Point')return c.geometry.coordinates;const lon=num(get(c,'lon','lng','longitude')),lat=num(get(c,'lat','latitude'));return lon===null||lat===null?null:[lon,lat];}

function metric(c,...keys){return get(c?.metrics,...keys)??get(c,...keys);}

function features(g){if(!g)return [];if(Array.isArray(g))return g;if(g.type==='FeatureCollection')return g.features||[];return g.type==='Feature'?[g]:[];}

function fc(fs=[]){return {type:'FeatureCollection',features:fs};}

function candidateName(c){return [c?.street_name||c?.name||c?.adm_name||idOf(c)].filter(Boolean).join('');}

function score(c){return num(get(c,'single_score','score'));}

function pointOfFeature(f){const p=f.properties||{};if(num(p.label_lon)!==null&&num(p.label_lat)!==null)return [Number(p.label_lon),Number(p.label_lat)];if(f.geometry?.type==='Point')return f.geometry.coordinates;try{const ll=L.geoJSON(f).getBounds().getCenter();return [ll.lng,ll.lat];}catch{return null;}}

function message(text,error=true){clearTimeout(S.messageTimer);$('message').textContent=text;$('message').classList.toggle('error',error);$('message').hidden=false;S.messageTimer=setTimeout(()=>$('message').hidden=true,error?6000:2200);}

async function request(url,options={}){const response=await fetch(url,options);let data;try{data=await response.json();}catch{throw new Error(`HTTP ${response.status}`);}if(!response.ok){const detail=data?.detail||data?.error;const error=new Error(typeof detail==='string'?detail:`HTTP ${response.status}`);error.status=response.status;throw error;}return data;}

function post(url,body,signal){return request(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),signal});}

async function searchRegions(){const q=$('region-search').value.trim();if(!q){showSearchResults([]);return;}const epoch=++S.searchEpoch;S.searchController?.abort();const controller=new AbortController();S.searchController=controller;$('search-results').hidden=false;$('search-results').innerHTML='<div class="search-state">검색 중</div>';try{const result=await request(`/api/regions/search?q=${encodeURIComponent(q)}`,{signal:controller.signal});if(epoch!==S.searchEpoch)return;const results=result.results||[];showSearchResults(results);if(!results.length)$('search-results').insertAdjacentHTML('beforeend','<div class="search-state">0건</div>');}catch(error){if(error.name==='AbortError'||epoch!==S.searchEpoch)return;showSearchResults([]);$('search-results').insertAdjacentHTML('beforeend',`<div class="search-state">${esc(error.message)}</div>`);}}

async function waitJob(first,epoch,signal){let response=first;if(!response.job_id)return response;const jobId=response.job_id;for(;;){if(epoch!==S.epoch)throw new DOMException('Aborted','AbortError');response=await request(`/api/jobs/${encodeURIComponent(jobId)}`,{signal});if(response.status==='complete'||response.status==='completed')return response.result||response;if(response.status==='error'||response.status==='failed')throw new Error(typeof response.error==='string'?response.error:'분석 오류');await new Promise((resolve,reject)=>{const timer=setTimeout(resolve,1200);signal.addEventListener('abort',()=>{clearTimeout(timer);reject(new DOMException('Aborted','AbortError'));},{once:true});});}}

function normalizeAvailability(raw,data){const g=data.layers||{};const known={roads:features(g.roads).length>0,buildings:features(g.buildings).length>0,stations:features(g.stations).length>0,terrain:features(g.terrain).length>0,social:features(g.dongs).some(f=>num(f.properties?.elderly_pct)!==null),prices:features(g.prices).some(f=>num(f.properties?.price_per_m2_manwon)!==null),administrative_boundary:features(g.district).some(f=>f.properties?.kind!=='study_extent')};Object.keys(known).forEach(k=>{const value=raw[k];if(typeof value==='boolean')known[k]=value;else if(value&&typeof value==='object')known[k]=!!(value.available??value.loaded??value.exists);});return known;}

function socialClasses(){const all=features(S.data?.layers?.dongs),provided=new Map();all.forEach(f=>{const id=String(f.properties?.adm_cd||f.properties?.name||'');if(num(f.properties?.social_class)!==null)provided.set(id,Number(f.properties.social_class));});if(provided.size||S.areaId!=='dongjak')return provided;const keys=['elderly_pct','disability_pct','welfare_pct'];const indices=all.map(f=>{const values=keys.map(k=>{const value=num(f.properties?.[k]);if(value===null)return null;const observed=all.map(a=>num(a.properties?.[k])).filter(v=>v!==null),lower=observed.filter(v=>v<value).length,equal=observed.filter(v=>v===value).length;return (lower+(equal+1)/2)/observed.length;}).filter(v=>v!==null);return {id:String(f.properties?.adm_cd||f.properties?.name||''),value:values.length?values.reduce((a,b)=>a+b,0)/values.length:null};}).filter(x=>x.value!==null);const sorted=indices.map(x=>x.value).sort((a,b)=>a-b),quantile=q=>{const i=(sorted.length-1)*q,l=Math.floor(i);return sorted[l]+(sorted[Math.ceil(i)]-sorted[l])*(i-l);};if(!sorted.length)return provided;const cut1=quantile(1/3),cut2=quantile(2/3);indices.forEach(x=>provided.set(x.id,x.value<=cut1?0:x.value<=cut2?1:2));return provided;}

const PRIORITY_STROKE='#64264f';
function priorityArea(f){
 const p=f.properties||{};
 return num(p.social_class)===2&&num(p.price_class)===0&&(!S.mapThematic||
  (['administrative_dong','administrative_dong_age'].includes(p.social_unit)&&p.price_unit==='legal_dong'));
}
function analysisStyle(f){
 const p=f.properties||{},social=num(p.social_class),price=num(p.price_class);
 if(priorityArea(f))return {stroke:true,color:PRIORITY_STROKE,weight:2,fillColor:BIVARIATE[2][0],fillOpacity:1};
 if(social!==null&&price!==null)return {stroke:false,fillColor:BIVARIATE[Math.max(0,Math.min(2,social))][Math.max(0,Math.min(2,price))],fillOpacity:1};
 return S.mapThematic?{stroke:true,color:'#a39e99',dashArray:'3 3',weight:.8,fillColor:'#f6f6f6',fillOpacity:1}
  :{stroke:false,fillColor:'#ededed',fillOpacity:1};
}

function activeOverview(){return S.analysisMode&&S.mapScope!=='collection'?S.overview:null;}
function regionalShape(){return S.analysisMode&&(S.areaId==='dongjak'||activeOverview()?.scope==='district');}
function scopeCaption(){
 if(!S.analysisMode)return '기본 지도';
 if(regionalShape())return (activeOverview()?.name||'동작구')+' · 지역 전반 보기';
 if(S.mapScope==='collection')return '표본 범위 보기';
 if(S.overviewLoading)return '지역 전반 보기 불러오는 중';
 return S.overviewUnavailable||activeOverview()?'행정경계 미확보 · 표본 범위 보기':'';
}
const SAMPLING_COLOR='#07515d';
function samplingExtent(){
 const layers=S.data?.layers;
 return layers?.sampling_extent||layers?.analysis_boundary||fc();
}
function samplingDescription(){
 const properties=features(samplingExtent())[0]?.properties;
 if(!properties)return null;
 const radius=num(properties.radius_m);
 return radius>0?{title:'후보·출발 표본 범위',detail:'반경 '+fmt(radius)+'m'}
  :{title:'표본 선정 행정동',detail:fmt(properties.district_count)+'개 동'};
}
function mapGeometry(){
 const overview=activeOverview(),g={...S.data?.layers,...overview?.layers};
 if(overview)for(const key of ['map_social','map_prices','map_bivariate'])g[key]=overview.layers[key];
 return g;
}
function analysisBounds(){
 const bounds=activeOverview()?.bounds||S.data?.collection_bounds||S.data?.project?.bounds||S.data?.bounds;
 if(S.areaId==='dongjak'||!bounds)return S.layers.boundary?.getBounds();
 const sampling=S.layers.analysisBoundary?.getBounds();
 if(S.analysisMode&&S.mapScope==='collection'&&sampling?.isValid())return sampling;
 const view=L.latLngBounds(bounds);
 if(sampling?.isValid())view.extend(sampling);
 return view;
}

function gridSize(){return num(activeOverview()?.terrain_grid_m??S.data?.cartography?.terrain_grid_m??S.data?.terrain_grid_m??features(mapGeometry().terrain)[0]?.properties?.cell_m);}
function slopeCategory(feature){
 const p=feature.properties||{},slope=num(get(p,'mean_slope_deg','slope_deg'))??0;
 return Math.max(0,Math.min(4,num(p.slope_class)??(slope<3?0:slope<6?1:slope<10?2:slope<15?3:4)));
}
function terrainStyle(f){
 return {color:'#ffffff',weight:.5,opacity:.62,fillColor:'#141414',fillOpacity:SLOPE_ALPHA[slopeCategory(f)]};
}
function terrainSwatch(k){return 'rgba(20,20,20,'+SLOPE_ALPHA[k]+')';}

function countySocialClasses(layers){
 return new Map(features(layers.district).flatMap(({properties:p})=>{
  const category=num(p?.regional_context?.map_social_class);
  return p?.county_code&&category!==null?[[p.county_code,category]]:[];
 }));
}
function socialLayerAvailable(){return features(S.socialGeometry).length>0;}
function priceLayerAvailable(){return features(S.priceGeometry).some(f=>num(f.properties?.price_per_m2_manwon)!==null);}
function socialClass(feature,localClasses){
 const p=feature.properties||{};
 const observed=num(p.social_class);
 if(observed!==null)return observed;
 return S.availability.social?localClasses.get(String(p.adm_cd||p.name||'')):S.countyClasses.get(p.county_code);
}
function socialFill(category){return category===undefined?'#ededed':['#e4dced','#b69bd0','#7b5b9d'][category];}
function priceFill(feature){
 const p=feature.properties||{},value=num(p.price_per_m2_manwon),count=num(p.price_n_transactions);
 if(value===null||(count!==null&&count<30))return '#ededed';
 const index=num(p.price_class)??(value<1400?0:value<1800?1:2);
 return ['#d5edee','#87c8c9','#3d9699'][index]||'#ededed';
}
function thematicLabels(){
 const units=(values,detail,label)=>values?.includes(detail)?label+(values.includes('county')?'·시군구':''):'시군구';
 const meta=S.mapThematic;
 if(meta){
  const ageOnly=meta.social_units?.includes('administrative_dong_age');
  const bothObserved=meta.social_units?.includes('administrative_dong');
  const social=units(meta.social_units,bothObserved?'administrative_dong':'administrative_dong_age','행정동');
  const price=units(meta.price_units,'legal_dong','법정동');
  const indicator=ageOnly&&!bothObserved?'고령':'고령·장애';
  return {social:social+' '+indicator,indicator,price:price+' 아파트 가격',
   reference:meta.social_scope==='within_county'&&social!=='시군구'?'시군구 내 비교'+(ageOnly&&bothObserved?' · 일부 고령만':''):''};
 }
 const g=mapGeometry();
 const indicator=features(g.dongs).some(f=>num(f.properties?.welfare_pct)!==null)?'고령·장애·수급':'고령·장애';
 return {social:(S.countyClasses?.size?'시군구 ':'')+indicator,indicator,
  price:features(g.prices).some(f=>f.properties?.context_only)?'시군구 아파트 가격':'가격',reference:''};
}
function priorityCaption(labels){return labels.indicator+' 높음 × 주택가격 낮음';}
function priorityCalculationCaption(){
 const priority=S.result?.demand_weight_basis?.priority;
 if(!priority)return S.result&&S.areaId==='dongjak'?'동작구 연구 예시 · 보고서의 기본 평가식 적용':'';
 if(priority.weighted_origin_count>0){
  const covered=num(S.result?.coverage_metrics?.covered_priority_origin_count);
  const count=fmt(priority.weighted_origin_count);
  const weight=priority.used_in_objective?'수요 '+priority.multiplier+'배':'현재 평가 비중에서 미반영';
  return '우선 표본 '+(covered===null?count+'곳':fmt(covered)+'/'+count+'곳 도달')+' · '+weight;
 }
 if(priority.qualifying_origin_count>0)return '우선 표본 '+fmt(priority.qualifying_origin_count)+'곳 · 기본 배율 1배';
 return priority.eligible_origin_count>0?'입지 계산 반경 안에 우선 표본 없음':'입지 계산 반경 안에 두 지표 동시 관측 표본 없음';
}
function priceLegendRanges(){
 const breaks=Object.values(S.mapThematic?.price_breaks_by_county||{});
 if(S.mapThematic?.price_scope==='mixed')return ['법정동 · 시군구별 가격 구간','일부 지역 · 공통 가격 구간'];
 if(S.mapThematic?.price_scope==='within_county'){
  if(breaks.length===1){
   const [lower,upper]=breaks[0].map(value=>fmt(value,1));
   return ['하위 ≤ '+lower,'중위 '+lower+' 초과 ~ '+upper,'상위 > '+upper];
  }
  return ['시군구별 하위·중위·상위','등급 기준은 지역별로 다름'];
 }
 return ['낮음 <1,400','중간 1,400~<1,800','높음 ≥1,800'];
}
function thematicVisibility(){
 const social=$('layer-social').checked&&socialLayerAvailable(),price=$('layer-prices').checked&&priceLayerAvailable();
 const both=social&&price&&features(S.thematicGeometry).some(f=>!S.mapThematic||
  (num(f.properties?.social_class)!==null&&num(f.properties?.price_class)!==null));
 return {social,price:price&&(both||!social),both,missingOverlap:social&&price&&!both};
}
function thematicTooltip(feature,layer){
 const p=feature.properties||{},older=num(p.elderly_pct),disabled=num(p.disability_pct),price=num(p.price_per_m2_manwon);
 const items=[];
 if(priorityArea(feature))items.push(['우선 검토','']);
 if(older!==null)items.push([p.adm_name||'시군구','고령 '+fmt(older,1)+'%'+(disabled===null?'':' · 등록장애 '+fmt(disabled,1)+'%')]);
 if(num(p.county_disability_pct)!==null)items.push(['시군구 참고','등록장애 '+fmt(p.county_disability_pct,1)+'%']);
 if(price!==null)items.push([p.legal_name||'시군구','아파트 '+fmt(price)+'만원/㎡'+(num(p.price_n_transactions)===null?'':' · '+fmt(p.price_n_transactions)+'건')]);
 if(items.length)layer.bindTooltip(items.map(([name,value])=>'<b>'+esc(name)+'</b>'+(value?'<br>'+esc(value):'')).join('<br>'),{sticky:true});
}

function drawData(){Object.values(S.layers).forEach(layer=>layer?.remove?.());S.layers={};const g=mapGeometry();const gh=S.layers;
  gh.roads=L.geoJSON(g.roads||fc(),{pane:'roads',interactive:false,style:f=>({color:COLORS.road,weight:['primary','secondary','trunk'].includes(f.properties?.highway)?2.3:1.1,opacity:.8,dashArray:f.properties?.stairs?'2 3':null})});
  gh.buildings=L.geoJSON(g.buildings||fc(),{pane:'buildings',interactive:false,style:{color:'#aaa79e',weight:.45,fillColor:COLORS.building,fillOpacity:.65}});
  gh.boundary=L.geoJSON(g.district||fc(),{pane:'boundary',interactive:false,style:{color:'#24242b',weight:4.2,dashArray:S.availability.administrative_boundary?null:'5 4',fill:false,opacity:1}});
  const whiteDongs=S.areaId==='dongjak'||!!activeOverview();
  gh.adminBoundaries=L.geoJSON(g.dongs||fc(),{pane:'boundary',interactive:false,style:{color:whiteDongs?'#ffffff':'#758996',weight:whiteDongs?2.5:1.4,fill:false,opacity:1}});
  const sampling=samplingExtent(),samplingStyle={pane:'sampling',interactive:false,smoothFactor:.15};
  gh.analysisBoundary=L.featureGroup([
   L.geoJSON(sampling,{...samplingStyle,style:{color:'white',weight:6,fill:false}}),
   L.geoJSON(sampling,{...samplingStyle,style:{color:SAMPLING_COLOR,weight:3.1,fill:false}}),
  ]);
  gh.collectionBase=L.geoJSON(sampling,{pane:'analysis-background',interactive:false,style:{stroke:false,fillColor:'#f1f4f5',fillOpacity:1}});
  gh.overviewBase=L.geoJSON(g.district||fc(),{pane:'analysis-background',interactive:false,style:{stroke:false,fillColor:'#edf0f0',fillOpacity:1}});
  gh.terrainMissing=L.geoJSON(g.terrain_missing||fc(),{pane:'terrain',interactive:false,style:{color:'#a27653',weight:.8,dashArray:'3 3',fill:false,opacity:.75}});
  gh.terrain=L.geoJSON(g.terrain||fc(),{pane:'terrain',interactive:false,style:terrainStyle});
  const classes=socialClasses();
  S.countyClasses=S.availability.social?new Map():countySocialClasses(S.data.layers);
  S.mapThematic=(activeOverview()||S.data).map_thematic;
  S.socialGeometry=g.map_social||(S.availability.social?g.dongs:fc(features(g.district).filter(f=>S.countyClasses.has(f.properties?.county_code))));
  S.priceGeometry=g.map_prices||g.prices;
  const mapTheme={pane:'themes',interactive:!!S.mapThematic,onEachFeature:thematicTooltip};
  gh.social=L.geoJSON(S.socialGeometry||fc(),{...mapTheme,style:f=>({stroke:false,fillColor:socialFill(socialClass(f,classes)),fillOpacity:.9})});
  gh.prices=L.geoJSON(S.priceGeometry||fc(),{...mapTheme,style:f=>({stroke:false,fillColor:priceFill(f),fillOpacity:1})});
  const countyAnalysis=features(g.prices).filter(f=>f.properties?.context_only).map(f=>{
   const p=f.properties,price=num(p.price_per_m2_manwon),n=num(p.price_n_transactions);
   return {...f,properties:{...p,social_class:S.countyClasses.get(p.county_code)??null,
    price_class:price===null||n===null||n<30?null:price<1400?0:price<1800?1:2}};
  });
  S.thematicGeometry=g.map_bivariate||(S.availability.social?(g.analysis||g.bivariate||fc()):fc(countyAnalysis));
  gh.analysis=L.geoJSON(S.thematicGeometry,{...mapTheme,style:analysisStyle});
  gh.stations=L.geoJSON(g.stations||fc(),{pane:'facilities',pointToLayer:(f,ll)=>L.circleMarker(ll,{pane:'facilities',radius:4,color:'white',weight:1,fillColor:COLORS.station,fillOpacity:1,bubblingMouseEvents:false}),onEachFeature:(f,l)=>l.bindTooltip(esc(f.properties?.name||'역'))});
  gh.landmarks=L.geoJSON(g.landmarks||fc(),{pane:'facilities',style:{color:'#99ad87',weight:.6,fillColor:'#dfe7d7',fillOpacity:.45},pointToLayer:(f,ll)=>L.circleMarker(ll,{pane:'facilities',radius:3,color:'white',weight:1,fillColor:COLORS.facility,fillOpacity:1,bubblingMouseEvents:false}),onEachFeature:(f,l)=>{if(f.properties?.name)l.bindTooltip(esc(f.properties.name));}});
  gh.stationLabels=L.layerGroup();gh.facilityLabels=L.layerGroup();gh.areaLabels=L.layerGroup();gh.candidates=L.layerGroup();gh.selected=L.layerGroup();gh.connections=L.layerGroup();drawSupportLayers();drawAnalysisLayers();drawCandidateMarkers();drawBuffers();drawLabels();
  ['roads','buildings','stations','landmarks','terrain'].forEach(key=>$(`count-${key}`).textContent=fmt(features(g[key]).length));$('count-candidates').textContent=fmt(S.candidates.length);$('boundary-name').textContent=S.availability.administrative_boundary?'경계':'범위';$('social-layer-label').textContent=thematicLabels().social;
  setLayerAvailability('social',socialLayerAvailable(),features(S.socialGeometry).length);
  setLayerAvailability('prices',priceLayerAvailable(),features(S.priceGeometry).length);
  setLayerAvailability('terrain',features(g.terrain).length>0,features(g.terrain).length);
  ['social','prices','terrain'].forEach(key=>{const input=$(`layer-${key}`);if(input.disabled)input.checked=false;});
  applyLayers();renderLegend();
}

function northTerrainFeatures(){const threshold=num($('ice-slope-threshold').value)??10;return features(S.data?.layers?.terrain_aspect).filter(f=>{const p=f.properties||{},slope=num(get(p,'slope_deg','terrain_slope_deg')),aspect=num(get(p,'aspect_deg','terrain_aspect_deg'));return f.geometry?.type==='Point'&&slope!==null&&aspect!==null&&slope>=threshold&&aspect>=0&&aspect<=360&&Math.min(aspect,360-aspect)<=45;});}

function setLayerAvailability(key,available,count){const input=$('layer-'+key);if(!input)return;input.disabled=!available;input.closest('label')?.classList.toggle('disabled',!available);$('count-'+key).textContent=available?fmt(count):'—';}

function supportTooltip(feature,key){const p=feature.properties||{},name=get(p,'name','shelter_name','station_name','stop_name','시설명','정류소명')||(key==='bus_stops'?'버스정류소':key==='heat_shelters'?'무더위쉼터':'한파쉼터');if(key==='bus_stops')return '<div class="support-tooltip">'+esc(name)+(get(p,'stop_id','bus_stop_id','ars_id')?'<br><small>'+esc(get(p,'stop_id','bus_stop_id','ars_id'))+'</small>':'')+'<br><small>위치 자료 · 운행·승하차 조건 별도 확인</small></div>';const access=get(p,'access_scope','access','access_status','restriction','access_note','이용대상'),restricted=p.restricted===true||p.public_access===false||/restricted|private|제한|회원|입주|경로당/.test(String(access||'')),accessLabel=restricted?'이용대상 제한 · 일반인 개방 확인 필요':access==='general_public'?'원자료상 일반인 대상 · 현재 개방 미확인':!access||access==='not_specified'?'이용대상·접근조건 미확인':String(access),hours=get(p,'hours','operating_hours','opening_hours','운영시간');return '<div class="support-tooltip">'+esc(name)+'<br><small>'+esc(accessLabel)+(hours?'<br>등록시간: '+esc(hours):'')+'<br>시설 운영·이용 가능 여부 별도 확인</small></div>';}

function drawSupportLayers(){if(!S.data)return;const colors={bus_stops:'#78639c',heat_shelters:'#ce7637',cold_shelters:'#468da5',terrain_aspect:'#876aa7'};SUPPORT_KEYS.forEach(key=>{S.layers[key]?.remove();const fs=key==='terrain_aspect'?northTerrainFeatures():features(S.data.layers?.[key]);S.layers[key]=L.geoJSON(fc(fs),{pane:key==='terrain_aspect'?'connections':'facilities',style:{color:colors[key],weight:1,fillColor:colors[key],fillOpacity:.22},pointToLayer:(f,ll)=>L.circleMarker(ll,{pane:key==='terrain_aspect'?'connections':'facilities',radius:key==='terrain_aspect'?2.3:4,weight:1,color:'white',fillColor:colors[key],fillOpacity:key==='terrain_aspect'?.6:1,bubblingMouseEvents:false}),onEachFeature:(f,layer)=>{if(key==='terrain_aspect'){const p=f.properties||{};layer.bindTooltip('북향 사면 '+fmt(get(p,'aspect_deg','terrain_aspect_deg'))+'° · 경사 '+fmt(get(p,'slope_deg','terrain_slope_deg'),1)+'°<br>DEM 지형 조건 · 실제 결빙 관측 아님');}else layer.bindTooltip(supportTooltip(f,key));}});const raw=S.support?.availability?.[key],available=typeof raw==='boolean'?raw:raw&&typeof raw==='object'?!!(raw.available??raw.loaded??raw.exists):features(S.data.layers?.[key]).length>0;S.availability[key]=available;setLayerAvailability(key,available,fs.length);});}

function drawAnalysisLayers(){const origins=features(S.result?.analysis_layers?.origins),restricted=features(S.result?.analysis_layers?.restricted_edges);['origins','restricted_edges'].forEach(k=>S.layers[k]?.remove());S.layers.origins=L.geoJSON(fc(origins),{pane:'facilities',pointToLayer:(f,ll)=>{const p=f.properties||{},covered=p.covered===true,time=num(get(p,'travel_time_min','time_min'));return L.circleMarker(ll,{pane:'facilities',radius:3.8,color:'white',weight:1,fillColor:covered?'#528375':time===null?'#a1a7ac':'#bc7351',fillOpacity:1,bubblingMouseEvents:false});},onEachFeature:(f,layer)=>{const p=f.properties||{},time=num(get(p,'travel_time_min','time_min'));layer.bindTooltip(esc(p.name||p.id||'표본 출발점')+' · '+(p.covered===true?'기준 내 도달':time===null?'경로 미확보':'기준시간 초과')+(time!==null?' · '+fmt(time,1)+'분':'')+'<br>표본 지점 · 실제 이용자 수 아님');}});S.layers.restricted_edges=L.geoJSON(fc(restricted),{pane:'connections',style:{color:'#9a5379',weight:2.2,opacity:.8,dashArray:'4 4'},onEachFeature:(f,layer)=>layer.bindTooltip('설정 기준에 따른 분석 제외 도로<br>실제 통행금지·결빙 관측을 뜻하지 않음')});setLayerAvailability('origins',origins.length>0,origins.length);setLayerAvailability('restricted_edges',restricted.length>0,restricted.length);}

async function loadSupport(areaId,epoch,signal){S.supportStatus='loading';S.supportEpoch=epoch;try{const support=await request('/api/support/'+encodeURIComponent(areaId),{signal});if(epoch!==S.epoch||areaId!==S.areaId)return;S.support=support;S.supportStatus='complete';S.data.layers={...S.data.layers,...support.layers};const sources=new Map((S.data.sources||[]).map(source=>[JSON.stringify(source),source]));(support.sources||[]).forEach(source=>sources.set(JSON.stringify(source),source));S.data.sources=[...sources.values()];drawSupportLayers();applyLayers();renderAvailability();renderLegend();}catch(error){if(error.name==='AbortError'||epoch!==S.epoch||areaId!==S.areaId)return;S.supportStatus='unavailable';renderAvailability();}}

function selectedLabel(id,index){
 const number=/^hub_(\d{1,3})$/.exec(id)?.[1];
 return S.result?.robust&&number?number:String(index+1);
}
function siteMarkerDiameter(selected,zoom=S.map?.getZoom()??14){
 const size=(selected?24:15)*Math.pow(2,(zoom-14)/2.4);
 return Math.round(Math.max(selected?16:11,Math.min(selected?30:21,size)));
}
function drawCandidateMarkers(){
 const group=S.layers.candidates,selectedGroup=S.layers.selected;
 if(!group||!selectedGroup)return;
 group.clearLayers();selectedGroup.clearLayers();
 S.candidates.forEach((candidate,i)=>{
  const point=xy(candidate);
  if(!point)return;
  const id=idOf(candidate),index=S.selected.indexOf(id),selected=index>=0,focused=S.focus===id;
  const size=siteMarkerDiameter(selected)+(focused&&!selected?3:0);
  const label=selected?selectedLabel(id,index):String(i+1);
  const icon=L.divIcon({
   className:`candidate-marker${selected?' selected':''}${focused?' focused':''}`,
   html:`<span style="font-size:${Math.max(8,Math.round(size*(selected ? 0.43 : 0.45)))}px">${esc(label)}</span>`,
   iconSize:[size,size],iconAnchor:[size/2,size/2],
  });
  L.marker([point[1],point[0]],{pane:'candidates',bubblingMouseEvents:false,icon})
   .bindTooltip(esc(candidateName(candidate))).on('click',event=>{
    L.DomEvent.stopPropagation(event);
    focusCandidate(id,false);
   }).addTo(selected?selectedGroup:group);
 });
}

function candidateAddress(candidate){
 const area=candidate.adm_full_name
  ||(S.areaId==='dongjak'&&candidate.adm_name?'서울특별시 동작구 '+candidate.adm_name:null)
  ||[candidate.county_name,candidate.adm_name].filter(Boolean).join(' ')||'행정구역 미매칭';
 const street=candidate.road_address||candidate.street_name||'도로명 미등록';
 const point=xy(candidate);
 return {area,street,coordinates:point?`${Number(point[1]).toFixed(6)}, ${Number(point[0]).toFixed(6)}`:''};
}

function stationBufferStatus(candidate){
 const buffer=candidate.station_buffer_500m;
 if(!buffer)return '';
 return {outside:'500m 밖',inside:'500m 안',unknown:'500m 판정 미확보'}[buffer.status]||'';
}

function stationBufferSelectionCaption(){
 const counts=S.result?.station_buffer_preference?.selected_counts;
 if(!counts)return '';
 const unknown=counts.unknown?' · 미확보 '+fmt(counts.unknown):'';
 return '역 500m 직선권 · 밖 '+fmt(counts.outside)+' · 안 '+fmt(counts.inside)+unknown;
}

function siteAddressMarkup(){
 const entries=S.selected.map((id,i)=>{
  const candidate=S.candidates.find(item=>idOf(item)===id);
  if(!candidate)return '';
  const {area,street,coordinates}=candidateAddress(candidate);
  const station=stationBufferStatus(candidate);
  return `<button type="button" class="site-address" data-site-focus="${esc(id)}"><b>${esc(selectedLabel(id,i))}</b><span><strong>${esc(area)}</strong><span>${esc(street)}</span><small title="위도, 경도">${esc(coordinates)}</small>${station?'<small>역 '+esc(station)+'</small>':''}</span></button>`;
 }).join('');
 return entries?`<section class="site-address-legend" aria-label="선정 위치 주소"><strong>선정 위치 · ${fmt(S.selected.length)}곳</strong><div class="site-address-list">${entries}</div></section>`:'';
}

function drawAdministrativeLabels(bounds){
 const extent=S.areaId==='dongjak'||activeOverview()?null:analysisBounds();
 const mapSize=S.map.getSize(),legend=$('map-legend'),right=legend.hidden?mapSize.x:mapSize.x-legend.offsetWidth-24;
 const size=Math.max(13,Math.min(17,16+(S.map.getZoom()-14)));
 const radius=siteMarkerDiameter(true)/2+4;
 const occupied=S.candidates.filter(c=>S.selected.includes(idOf(c))).flatMap(c=>{
  const xyPoint=xy(c);
  if(!xyPoint)return [];
  const p=S.map.latLngToContainerPoint([xyPoint[1],xyPoint[0]]);
  return [{left:p.x-radius,right:p.x+radius,top:p.y-radius,bottom:p.y+radius}];
 });
 const intersects=(a,b)=>a.left<b.right&&a.right>b.left&&a.top<b.bottom&&a.bottom>b.top;
 for(const feature of features(mapGeometry().dongs)){
  const point=pointOfFeature(feature),name=get(feature.properties,'name','adm_name');
  if(!point||!name)continue;
  const latLng=[point[1],point[0]];
  if(!bounds.contains(latLng)||(extent&&!extent.contains(latLng)))continue;
  const p=S.map.latLngToContainerPoint(latLng),width=String(name).length*size*.92+10;
  for(const offset of [0,18,-18]){
   const box={left:p.x-width/2,right:p.x+width/2,top:p.y+offset-size/2-2,bottom:p.y+offset+size/2+2};
   if(box.left<7||box.right>right||box.top<7||box.bottom>mapSize.y-8||occupied.some(other=>intersects(box,other)))continue;
   occupied.push(box);
   const icon=L.divIcon({className:'area-label',html:`<span style="font-size:${size.toFixed(1)}px">${esc(name)}</span>`,
    iconSize:[140,30],iconAnchor:[70,15-offset]});
   L.marker(latLng,{pane:'labels',interactive:false,icon}).addTo(S.layers.areaLabels);
   break;
  }
 }
}

function stationBufferPoints(g){const stations=S.data?.layers?.station_buffer_points||g.stations;return features(stations).filter(f=>f.geometry?.type==='Point').map(f=>f.geometry.coordinates);}
function stationBufferPolygons(){return Number($('buffer-radius').value)===500?S.data?.layers?.station_buffers_full:null;}
function drawBuffers(){
 S.layers.buffers?.remove();
 const style={pane:'buffers',color:'#4b5c62',weight:1.6,dashArray:'7 5',opacity:.72,fill:false,interactive:false};
 const polygons=stationBufferPolygons(),group=L.layerGroup();
 if(polygons)L.geoJSON(polygons,style).addTo(group);
 else{
  const radius=Number($('buffer-radius').value);
  stationBufferPoints(mapGeometry()).forEach(([lon,lat])=>L.circle([lat,lon],{...style,radius}).addTo(group));
 }
 S.layers.buffers=group;
}

function drawLabels(){if(!S.data||!S.layers.stationLabels)return;S.layers.stationLabels.clearLayers();S.layers.facilityLabels.clearLayers();S.layers.areaLabels?.clearLayers();const zoom=S.map.getZoom(),bounds=S.map.getBounds().pad(.05);if(S.analysisMode){drawAdministrativeLabels(bounds);}else{if(zoom>=13)features(S.data.layers.stations).forEach(f=>{const p=pointOfFeature(f),name=f.properties?.name;if(!p||!name||!bounds.contains([p[1],p[0]]))return;L.marker([p[1],p[0]],{pane:'labels',interactive:false,icon:L.divIcon({className:'station-label',html:esc(String(name).replace(/\([^)]*\)/g,'')+(name.endsWith('역')?'':'역')),iconSize:[130,20],iconAnchor:[-8,10]})}).addTo(S.layers.stationLabels);});if(zoom>=15)features(S.data.layers.landmarklabels||S.data.layers.landmarks).filter(f=>(num(f.properties?.label_priority)??3)<=2).slice(0,45).forEach(f=>{const p=pointOfFeature(f),name=f.properties?.name;if(!p||!name||!bounds.contains([p[1],p[0]]))return;L.marker([p[1],p[0]],{pane:'labels',interactive:false,icon:L.divIcon({className:'facility-label',html:esc(name),iconSize:[150,20],iconAnchor:[75,10]})}).addTo(S.layers.facilityLabels);});}applyLayers();}

function toggleLayer(key,on){const layer=S.layers[key];if(!layer)return;on?layer.addTo(S.map):S.map.removeLayer(layer);}

function showConnections(){return S.result?.travel_mode==='time'&&(!activeOverview()||$('layer-origins').checked);}
function applyLayers(){
 if(!S.map)return;
 $('layer-basemap').checked?S.tiles.addTo(S.map):S.tiles.remove();
 const theme=thematicVisibility();
 const overview=!!activeOverview(),boundary=$('layer-boundary').checked,terrain=$('layer-terrain').checked;
 toggleLayer('analysis',theme.both);
 toggleLayer('social',theme.social&&!theme.both);
 toggleLayer('prices',theme.price&&!theme.both);
 ['roads','buildings','stations','landmarks','buffers','candidates'].forEach(k=>toggleLayer(k,$(`layer-${k}`).checked));
 SUPPORT_KEYS.forEach(k=>toggleLayer(k,$('layer-'+k).checked&&!$('layer-'+k).disabled));
 ['origins','restricted_edges'].forEach(k=>toggleLayer(k,S.result?.travel_mode==='time'&&$('layer-'+k).checked&&!$('layer-'+k).disabled));
 toggleLayer('overviewBase',overview);
 toggleLayer('collectionBase',S.analysisMode&&!overview&&terrain);
 toggleLayer('terrain',terrain);
 toggleLayer('terrainMissing',terrain);
 toggleLayer('adminBoundaries',boundary);
 toggleLayer('boundary',boundary);
 toggleLayer('analysisBoundary',features(samplingExtent()).length>0);
 toggleLayer('stationLabels',!S.analysisMode&&$('layer-stations').checked);
 toggleLayer('facilityLabels',!S.analysisMode&&$('layer-landmarks').checked);
 toggleLayer('areaLabels',S.analysisMode&&boundary);
 toggleLayer('selected',S.selected.length>0);
 toggleLayer('connections',showConnections()||!S.analysisMode&&$('layer-candidates').checked);
}

function drawSelection(){S.layers.connections?.clearLayers();if(S.result?.connections)L.geoJSON(S.result.connections,{pane:'connections',interactive:false,style:{color:COLORS.selected,weight:3.1,opacity:.9}}).addTo(S.layers.connections);drawAnalysisLayers();drawCandidateMarkers();drawLabels();}

function focusCandidate(id,pan=true){
 const c=S.candidates.find(candidate=>idOf(candidate)===String(id));
 if(!c)return;
 S.focus=String(id);
 drawCandidateMarkers();
 renderCandidates();
 const point=xy(c);
 if(!point)return;
 const latLng=[point[1],point[0]];
 if(pan)S.map.panTo(latLng,{animate:false});
 const selected=S.selected.includes(idOf(c)),p=S.resultRequest;
 const rows=[['행정동',c.adm_name]];
 const add=(label,value,digits,suffix)=>{
  if(num(value)!==null)rows.push([label,fmt(value,digits)+suffix]);
 };
 add('지형 경사',metric(c,'slope_deg'),1,'°');
 if(S.result?.travel_mode==='time'){
  add(p.transit_mode==='combined'?'대중교통 대표노드':'철도역 대표노드',metric(c,'nearest_transit_time_min'),1,'분');
  if(coveredCount(c)!==null)rows.push([fmt(p.threshold_min)+'분 내 단독 도달',fmt(coveredCount(c))+'개 표본']);
 }else add('철도역 보행망',metric(c,'station_distance_m'),0,'m');
 const station=stationBufferStatus(c);
 if(station){
  rows.push(['철도역 직선권',station]);
  add('관측 역까지 직선거리',c.station_buffer_500m.distance_m,0,'m');
 }
 for(const [label,key,localKey,digits,suffix] of [
  ['아파트 단위가격','price_per_m2_manwon','price_per_m2',0,'만원/㎡'],
  ['고령','older_rate_pct','elderly_pct',1,'%'],
  ['등록장애','registered_disability_rate_pct','disabled_pct',1,'%']
 ]){
  const observation=candidateObservation(c,key,localKey);
  add(label+(observation.unit?' · '+observation.unit:''),observation.value,digits,suffix);
 }
 const title=selected?(S.result?.robust?'고정 거점':'선정 후보'):'조사 후보';
 const data=rows.filter(([,value])=>value).map(([label,value])=>`<dt>${esc(label)}</dt><dd>${esc(value)}</dd>`).join('');
 L.popup({maxWidth:270,autoPanPadding:[24,24],className:'candidate-popup'})
  .setLatLng(latLng).setContent(`<div class="candidate-detail-label">${title} ${esc(idOf(c).replace(/^hub_/,''))}</div><strong>${esc(candidateName(c))}</strong><dl>${data}</dl>`).openOn(S.map);
}

function fitCandidates(){const ps=S.candidates.map(xy).filter(Boolean).map(([x,y])=>[y,x]);if(ps.length)S.map.fitBounds(ps,{animate:false,padding:[80,80],maxZoom:16});}

function robustSummary(result,payload){
 const robust=result.robust,coverage=result.coverage_metrics;
 if(!robust)return '';
 return (robust.verified?'강건 고정':'강건 탐색')+' · '+worstCoverageLabel(robust.demand_mode)+' '+fmt(robust.worst_weighted_coverage_pct,2)+'% · '+
  CONDITION_NAMES[payload.condition]+' '+fmt(coverage.covered_sample_points)+' / '+fmt(coverage.total_sample_points);
}
function legendMarkup(){
 const {social,price,both,missingOverlap}=thematicVisibility();
 const g=mapGeometry();
 const labels=thematicLabels();
 let html='';
 if(both){
  const colors=S.inspection?.cells||[2,1,0].flatMap(y=>[0,1,2].map(x=>'<i'+(y===2&&x===0?' class="priority-cell"':'')+' style="background:'+BIVARIATE[y][x]+'"></i>')).join('');
  const noMatch=features(S.thematicGeometry).some(priorityArea)?'':'<small>현재 지도 범위에 해당 구역 없음</small>';
  const calculation=priorityCalculationCaption();
  html='<div class="legend-bivariate"><strong>↑ 세로 · '+labels.social+' 상대지표</strong><div class="matrix-body"><div class="matrix-y"><span>높음</span><span>중간</span><span>낮음</span></div><div class="matrix-grid">'+colors+'</div></div><div class="matrix-x"><span>낮음</span><span>중간</span><span>높음</span></div><b>가로 · 주택가격 →</b></div>'+
   (S.inspection?.summary||'')+'<div class="legend-priority"><b>우선 검토</b><span>'+priorityCaption(labels)+'</span>'+noMatch+(calculation?'<small>'+esc(calculation)+'</small>':'')+'</div>';
 }else if(social){
  html='<div class="single-axis"><strong>'+labels.social+' 상대지표</strong><div class="single-colors"><i style="background:#e4dced"></i><i style="background:#b69bd0"></i><i style="background:#7b5b9d"></i></div><div class="single-labels"><span>낮음</span><span>중간</span><span>높음</span></div></div>';
 }
 if(social&&labels.reference)html+='<div class="legend-coverage-note">'+labels.reference+'</div>';
 if(missingOverlap)html+='<div class="legend-coverage-note">두 지표의 관측 구역이 겹치지 않음</div>';
 if(price){
  html+='<div class="legend-prices"><strong>'+labels.price+' · 만원/㎡</strong>'+priceLegendRanges().map(range=>'<span>'+esc(range)+'</span>').join('')+'</div>';
  if(S.mapThematic?.price_units?.includes('legal_dong'))html+='<div class="legend-support"><i class="missing-thematic"></i><span>동별 지표 미확보</span></div>';
 }
 if($('layer-terrain').checked&&features(g.terrain).length){
  const cells=SLOPE_LABELS.map((label,i)=>'<span><i style="background:'+terrainSwatch(i)+'"></i>'+label+'</span>').join('');
  html+='<div class="legend-terrain"><strong>지형 경사'+(gridSize()?' · '+fmt(gridSize())+'m 격자':' · °')+'</strong>'+cells+'</div>';
  if(features(g.terrain_missing).length)html+='<div class="legend-support"><i class="missing-grid"></i><span>DEM 부분·미확보</span></div>';
 }
 if($('layer-buffers').checked&&stationBufferPoints(g).length)
  html+='<div class="legend-buffer"><i></i><span>역 '+$('buffer-radius').value+'m</span></div>';
 if(S.selected.length){
  html+=S.result?.robust?'<div class="legend-selection"><i>01</i><span>고정 거점</span></div>':'<div class="legend-selection"><i>1</i><span>선정</span></div>';
 }
 return html;
}

function supportLegendMarkup(){const items=[['bus_stops','bus','버스정류소'],['heat_shelters','heat','무더위쉼터'],['cold_shelters','cold','한파쉼터'],['terrain_aspect','north','북향·급경사 지형']];let html=items.filter(([key])=>$('layer-'+key)?.checked&&!$('layer-'+key)?.disabled).map(([key,style,label])=>'<div class="legend-support"><i class="'+style+'"></i><span>'+label+'</span></div>').join('');if(S.result?.travel_mode==='time'){if($('layer-origins').checked&&!$('layer-origins').disabled)html+='<div class="legend-support origin-key"><i style="background:#528375"></i><span>기준 내</span><i style="background:#bc7351"></i><span>초과</span><i style="background:#a1a7ac"></i><span>경로 미확보</span></div>';if($('layer-restricted_edges').checked&&!$('layer-restricted_edges').disabled)html+='<div class="legend-support"><i class="restricted"></i><span>설정 기준으로 제외한 도로</span></div>';}return html;}

function terrainCoverageMarkup(){
 const overview=activeOverview(),coverage=overview?.terrain_coverage||S.data?.terrain_coverage;
 if(overview&&coverage?.status==='unavailable')return '<div class="legend-coverage-note">경사 자료 미확보</div>';
 if(!coverage||!$('layer-terrain').checked)return '';
 if(coverage.total_grid_cells===null&&overview?.scope==='district')return '<div class="legend-coverage-note">행정구역 경사 '+fmt(coverage.coverage_pct,1)+'% 관측</div>';
 if(!coverage.total_grid_cells)return '';
 const observed=fmt(coverage.observed_grid_cells),total=fmt(coverage.total_grid_cells);
 const partial=(coverage.partial_grid_cells||0)+(coverage.missing_grid_cells||0);
 return `<div class="legend-coverage-note">${overview?.scope==='district'?'행정구역':'수집 범위'} 경사 ${observed} / ${total} 격자${partial?' · 부분·결측 '+fmt(partial):''}</div>`;
}
function renderLegend(){
 const legend=$('map-legend');
 const priorFilter=S.inspection?.activeKey;
 const focused=legend.contains(document.activeElement)?document.activeElement.dataset.mapClass:null;
 const scrollTop=legend.scrollTop;
 const labels=thematicLabels();
 S.inspection=window.MapInspection?.render({
  enabled:!!S.data&&S.analysisMode&&thematicVisibility().both,
  scope:[S.areaId,S.mapScope,activeOverview()?.scope].join('|'),geometry:S.thematicGeometry,palette:BIVARIATE,
  socialLabel:labels.social,priceLabel:'주택가격',legacyDongjak:S.areaId==='dongjak',
  candidates:S.candidates,selectedIds:S.selected,coverage:S.result?.analysis_layers?.origins||S.result?.coverage,
 });
 const caption=scopeCaption(),sampling=samplingDescription();
 const scope=caption?`<div class="map-scope-caption">${esc(caption)}</div>`:'';
 const samplingKey=sampling?`<button type="button" class="sampling-key" data-fit-sampling title="표본 범위에 맞춰 지도 확대">
  <i aria-hidden="true"></i><span>${esc(sampling.title)}<small>${esc(sampling.detail)}</small></span>
  <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M8 3H3v5m9-5h5v5M3 12v5h5m9-5v5h-5"/></svg>
 </button>`:'';
 const station=stationBufferSelectionCaption();
 const context=station?`<div class="legend-coverage-note">${esc(station)}</div>`:'';
 legend.innerHTML=S.data?scope+samplingKey+legendMarkup()+terrainCoverageMarkup()+context+siteAddressMarkup()+regionalLegendMarkup()+supportLegendMarkup():'';
 legend.hidden=!S.data;
 legend.scrollTop=scrollTop;
 if(focused!=null)[...legend.querySelectorAll('[data-map-class]')].find(button=>button.dataset.mapClass===focused)?.focus({preventScroll:true});
 window.MapInspection?.apply(S.layers.analysis,analysisStyle);
 if(priorFilter!==S.inspection?.activeKey)renderCandidates();
}

function coveredCount(c){const value=metric(c,'covered_sample_points','covered_sample_count','covered_samples');return Array.isArray(value)?value.length:num(value);}
function sortValue(c,key){if(key==='rank')return num(get(c,'single_rank','rank'));if(key==='selected')return S.selected.includes(idOf(c))?1:0;if(key==='name')return candidateName(c);if(key==='slope')return num(metric(c,'slope_deg'));if(key==='station')return num(metric(c,'station_distance_m'));if(key==='older')return candidateObservation(c,'older_rate_pct','elderly_pct').value;if(key==='disabled')return candidateObservation(c,'registered_disability_rate_pct','disabled_pct','disability_pct').value;if(key==='price')return candidateObservation(c,'price_per_m2_manwon','price_per_m2').value;if(key==='covered')return coveredCount(c);if(key==='minutes')return num(metric(c,'mean_covered_time_min'));return score(c);}

function renderCandidates(){const matched=S.inspection?.matchingIds;let rows=S.candidates.filter(c=>(!matched||matched.has(idOf(c)))&&(!S.query||[candidateName(c),c.adm_name,c.legal_name,idOf(c)].join(' ').toLocaleLowerCase().includes(S.query)));const {key,direction}=S.sort;rows.sort((a,b)=>{const av=sortValue(a,key),bv=sortValue(b,key);if(av===null&&bv===null)return idOf(a).localeCompare(idOf(b));if(av===null)return 1;if(bv===null)return -1;return (typeof av==='string'?av.localeCompare(bv,'ko'):av-bv)*direction;});$('candidate-rows').innerHTML=rows.map(c=>{const id=idOf(c),index=S.selected.indexOf(id);return `<tr data-id="${esc(id)}" class="${index>=0?'selected ':''}${S.focus===id?'focused':''}"><td>${fmt(get(c,'single_rank','rank'))}</td><td>${index>=0?(S.result?.robust?selectedLabel(id,index):'H'+(index+1)):'—'}</td><td class="name-cell" title="공실 미확인·유휴공간 조사 후보지">${esc(candidateName(c))}</td><td>${fmt(metric(c,'slope_deg'),1)}</td><td>${fmt(metric(c,'station_distance_m'))}</td>${observedCell(c,'older_rate_pct','elderly_pct',1)}${observedCell(c,'registered_disability_rate_pct','disabled_pct',1)}${observedCell(c,'price_per_m2_manwon','price_per_m2',0)}<td>${fmt(coveredCount(c))}</td><td class="minute-cell">${fmt(metric(c,'mean_covered_time_min'),1)}</td><td>${fmt(score(c),1)}</td></tr>`;}).join('');$('candidate-rows').querySelectorAll('tr').forEach(row=>row.addEventListener('click',()=>focusCandidate(row.dataset.id,true)));$('result-count').hidden=!S.candidates.length;$('result-count').textContent=matched?' '+rows.length+'/'+S.candidates.length:' '+S.candidates.length;}

function sourceYear(key){const regex={roads:/도로|OSM|OpenStreetMap/i,buildings:/건물|OSM|OpenStreetMap/i,stations:/역|OSM|OpenStreetMap/i,terrain:/표고|경사|DEM|terrain/i,social:/고령|장애|사회|KOSIS/i,prices:/실거래|가격/i,administrative_boundary:/경계|행정/i}[key];const source=(S.data?.sources||[]).find(s=>regex?.test([s.name,s.publisher,s.detail].join(' ')));return source?.year||source?.retrieved?.slice(0,4)||'—';}

const COUNTY_METRICS=[
 ['older_rate_pct','고령','%',1],['registered_disability_rate_pct','등록장애','%',1],
 ['price_per_m2_manwon','아파트 단위가격','만원/㎡',0]
];
function regionalRecords(){
 const records=new Map();
 function add(record){
  if(Array.isArray(record)){record.forEach(add);return;}
  if(record?.region_name&&(!record.status||record.status==='observed')&&!records.has(record.region_name))records.set(record.region_name,record);
 }
 add(S.data?.regional_statistics);
 S.candidates.forEach(candidate=>add(candidate.regional_context));
 return [...records.values()];
}
function regionalValue(record,key){
 const indicator=record?.indicators?.[key];
 if(indicator?.status&&indicator.status!=='observed')return null;
 return num(indicator?.value??record?.metrics?.[key]);
}
function candidateObservation(candidate,key,...aliases){
 const nearby=candidate.neighborhood_context,social=nearby?.social;
 const values={older_rate_pct:social?.elderly_pct,registered_disability_rate_pct:social?.disability_pct,
  price_per_m2_manwon:nearby?.price?.price_per_m2_manwon};
 const observed=num(values[key]);
 if(observed!==null)return {value:observed,unit:key==='price_per_m2_manwon'?'법정동':'행정동'};
 const regional=regionalValue(candidate.regional_context,key);
 const local=num(metric(candidate,key,...aliases));
 return local===null
  ? {value:regional,unit:regional===null?'':'시군구'}
  : {value:local,unit:key==='price_per_m2_manwon'&&candidate.price_granularity==='county'?'시군구':''};
}
function observedCell(candidate,key,alias,digits){
 const observation=candidateObservation(candidate,key,alias);
 const note=observation.unit?'<small class="metric-scope">'+observation.unit+'</small>':'';
 return '<td>'+fmt(observation.value,digits)+note+'</td>';
}
function regionalStatRows(){
 return regionalRecords().flatMap(record=>COUNTY_METRICS.flatMap(([key,label,unit,digits])=>{
  const value=regionalValue(record,key);
  if(value===null)return [];
  const indicator=record.indicators?.[key],date=indicator?.reference_date||record.year||'—';
  return [`<tr><td>${esc(record.region_name)} ${label} · 시군구</td><td>${esc(date)}</td><td class="available">${fmt(value,digits)}${unit==='%'?'':' '}${unit}</td></tr>`];
 })).join('');
}
function regionalLegendMarkup(){
 if(S.areaId==='dongjak')return '';
 const overview=activeOverview();
 const regions=overview?features(overview.layers.district).map(f=>f.properties?.regional_context).filter(Boolean):regionalRecords(),region=regions[0];
 const values=COUNTY_METRICS.map(([key,label,unit,digits])=>{
  const value=regionalValue(region,key);
  return value===null?'':`<span>${label} ${fmt(value,digits)} ${unit}</span>`;
 }).join('');
 const stats=overview&&!$('layer-social').checked&&!$('layer-prices').checked?'':regions.length>1?`<div class="regional-legend"><strong>시군구 통계 ${fmt(regions.length)}곳</strong><span>자료 탭 · 후보 상세</span></div>`
  :values?`<div class="regional-legend"><strong>${esc(region.region_name.split(' ').at(-1))} · 시군구</strong>${values}</div>`:'';
 return stats;
}

function supportYear(key){const meta=S.support?.metadata?.[key]||S.support?.metadata?.layers?.[key]||{},availability=S.support?.availability?.[key]||{},sourceId={bus_stops:'OA-15067',heat_shelters:'OA-21065',cold_shelters:'OA-21066',terrain_aspect:'terrain_tiles'}[key],source=(S.support?.sources||S.support?.metadata?.sources||[]).find(s=>s.id===sourceId)||{};return get(meta,'reference_date','reference_year','year')||get(availability,'reference_date','year')||get(source,'reference_date','reference_year','year')||(source.reference_years?.length?source.reference_years.join(', '):'—');}
function renderAvailability(){const row=(name,key)=>`<tr><td>${name}</td><td>${S.availability[key]?esc(SUPPORT_KEYS.includes(key)?supportYear(key):sourceYear(key)):'—'}</td><td class="${S.availability[key]?'available':'unavailable'}">${S.availability[key]?'●':'—'}</td></tr>`;const rows=[['도로','roads'],['건물','buildings'],['철도역','stations'],['DEM 경사','terrain'],['가격','prices'],['행정경계','administrative_boundary'],['버스정류소','bus_stops'],['무더위쉼터','heat_shelters'],['한파쉼터','cold_shelters'],['DEM 사면 방향','terrain_aspect']];const coverage=S.data?.terrain_coverage;
const resolution=coverage?.raster_resolution_m;
const resolutionLabel=Array.isArray(resolution)?[...new Set(resolution)].map(v=>fmt(v)).join(' × '):fmt(resolution);
const coverageRow=coverage?.total_grid_cells?'<tr><td>경사 격자 관측</td><td>'+resolutionLabel+' m DEM</td><td>'+fmt(coverage.observed_grid_cells)+' / '+fmt(coverage.total_grid_cells)+' · '+fmt(coverage.coverage_pct,1)+'%</td></tr>':'';
$('availability-rows').innerHTML=row('고령·장애(동)','social')+regionalStatRows()+rows.map(([name,key])=>row(name,key)).join('')+coverageRow;const notes=['후보는 도로망의 조사 지점이며 실제 공실·소유권을 확인한 공간이 아닙니다.','사회통계는 제공된 공간단위 그대로 사용하며, 주택 거래가격은 소득이나 거점 매입비가 아닙니다.'];if(S.result?.travel_mode==='time'){const p=S.resultRequest||{};notes.push('보행시간은 DEM 고도차에 따른 Tobler 함수로 계산합니다. 느린 보행·휠체어 속도와 경사 제외는 별도 사용자 조건입니다.');if(p.condition==='heat')notes.push('폭염 속도계수 '+fmt(p.heat_speed_factor,2)+'는 시나리오 설정값입니다. 그늘·휴식 및 실제 기후피해를 관측한 값이 아닙니다.');if(p.condition==='ice')notes.push(p.ice_restriction==='none'?'결빙 조건: 지형에 따른 도로 제외를 적용하지 않았습니다.':'결빙 조건: '+(p.ice_restriction==='north_facing_steep'?'북향·':'')+'급경사 '+fmt(p.ice_slope_threshold_deg)+'° 이상 제외. 실제 결빙 관측·안전 판정이 아닙니다.');notes.push('DEM 고도 미확보 도로는 제외하며, 북향·급경사는 지형 조건입니다. 사면 방향 미확보를 도로 방향으로 대체하지 않습니다.');}if(S.supportStatus==='loading')notes.push('기후·연결 자료를 확인 중입니다.');$('analysis-notes').innerHTML=notes.map(note=>'<p>'+esc(note)+'</p>').join('');}

function selectedNames(ids){return (ids||[]).map(id=>candidateName(S.candidates.find(c=>idOf(c)===String(id))||{id})).join(' · ');}
function comparisonTable(title,headers,rows){if(!rows.length)return '';return '<section class="comparison-block"><h3>'+esc(title)+'</h3><table><thead><tr>'+headers.map(h=>'<th>'+esc(h)+'</th>').join('')+'</tr></thead><tbody>'+rows.join('')+'</tbody></table></section>';}
function comparisonSelection(ids){return '<td title="'+esc(selectedNames(ids))+'">'+esc((ids||[]).map(id=>String(id).replace(/^hub_/, '')).join(' · ')||'—')+'</td>';}
function worstCoverageLabel(mode){
 if(['social_weighted','neighborhood_weighted','neighborhood_priority'].includes(mode))return '최저 수요가중 도달률';
 if(mode==='county_weighted')return '최저 시군구 가중 도달률';
 return '최저 표본 도달률';
}
function fixedComparisonMarkup(fixed){
 if(!fixed?.rows?.length)return '';
 const columns=Object.keys(CONDITION_NAMES);
 const title=worstCoverageLabel(fixed.demand_mode);
 const rows=fixed.rows.map(row=>{
  const cells=columns.map(condition=>{
   const m=row.scenarios[condition];
   return `<td title="${title.replace('최저 ','')} ${fmt(m.weighted_coverage_pct,2)}%">${fmt(m.covered_sample_points)} / ${fmt(m.total_sample_points)}</td>`;
  }).join('');
  const worst=row.worst_conditions.map(key=>CONDITION_NAMES[key]).join('·');
  return `<tr class="${row.id==='robust'?'robust-row':''}"><td>${esc(row.name)}</td>${comparisonSelection(row.selected_ids)}${cells}<td><strong>${fmt(row.worst_weighted_coverage_pct,2)}%</strong> <span class="worst-condition">${esc(worst)}</span></td></tr>`;
 });
 const gain=num(fixed.gain_vs_normal_pp);
 const gainText=gain===null?'':` · 평상시 고정 대비 ${gain>=0?'+':''}${fmt(gain,1)}%p`;
 const table=comparisonTable('연중 고정 거점 비교',['선정 방식','후보 번호',...columns.map(k=>CONDITION_NAMES[k]+' 표본'),title],rows);
 const verified=fixed.verified!==false;
 const count=verified
  ? `${fmt(fixed.combinations_checked)}개 조합 전수 비교`
  : `${fmt(fixed.combinations_checked)} / ${fmt(fixed.combinations_total)}개 조합 탐색`;
 return `<div class="fixed-comparison">${table}<div class="fixed-comparison-footer"><span>${count}${gainText}</span><button type="button" id="fixed-comparison-csv">비교 CSV</button></div></div>`;
}
function renderComparison(){
 const states=[$('comparison-state'),$('fixed-state')];
 if(!S.comparison){
  states.forEach(state=>{state.textContent=S.busyKind==='compare'&&S.busy?'조건을 비교하고 있습니다.':'조건 비교를 실행하세요.';state.classList.remove('stale');});
  $('comparison-tables').innerHTML='';
  $('fixed-comparison-tables').innerHTML='';
  return;
 }
 let current=null;try{current=optimizePayload();}catch{}
 const stale=S.collectionDirty||!conditionsEqual(current,S.comparisonRequest),p=S.comparisonRequest;
 const fixedStale=S.collectionDirty||!conditionsEqual(current&&{...current,condition:p.condition},p);
 const stateText=(stale?'입력 조건 변경 · 이전 비교 · ':'')+fmt(p.hub_count)+'개 거점 · 보행 '+fmt(p.threshold_min)+'분';
 states[0].classList.toggle('stale',stale);
 states[1].classList.toggle('stale',fixedStale);
 states[0].textContent=stateText+' · 거리 '+fmt(p.radius_m)+'m';
 states[1].textContent=(fixedStale?'이전 비교 · ':'')+fmt(p.hub_count)+'개 거점 · 보행 '+fmt(p.threshold_min)+'분 · 출발 표본 '+fmt(S.comparison.fixed_site_comparison?.total_sample_points)+'개';
 const c=S.comparison;
 let html=comparisonTable('기후조건별 재선정',['조건','선정 후보','도달 표본','도달률 %','평균 분','경로 미확보'],(c.scenario_comparison||[]).map(r=>'<tr><td>'+esc(r.name||CONDITION_NAMES[r.condition]||r.condition)+'</td>'+comparisonSelection(r.selected_ids)+'<td>'+fmt(r.covered_sample_points)+' / '+fmt(r.total_sample_points)+'</td><td>'+fmt(r.coverage_pct,1)+'</td><td>'+fmt(r.mean_covered_time_min,1)+'</td><td>'+fmt(r.unreachable_sample_points)+'</td></tr>'));
 html+=comparisonTable('평가 비중 변화',['설정','선정 후보','교체 거점','도달 표본','도달률 %','평가'],(c.sensitivity||[]).map(r=>'<tr><td title="'+esc(JSON.stringify(r.weights||{}))+'">'+esc(r.name)+'</td>'+comparisonSelection(r.selected_ids)+'<td>'+fmt(Array.isArray(r.changed_hubs)?r.changed_hubs.length:r.changed_hubs)+'</td><td>'+fmt(r.covered_sample_points)+'</td><td>'+fmt(r.coverage_pct,1)+'</td><td>'+fmt(r.objective_score,1)+'</td></tr>'));
 html+=comparisonTable('거리·시간 기준',['기준','선정 후보','도달 표본','도달률 %','평균 분'],(c.distance_comparison||[]).map(r=>'<tr><td>'+esc(r.name)+'</td>'+comparisonSelection(r.selected_ids)+'<td>'+fmt(r.covered_sample_points)+'</td><td>'+fmt(r.coverage_pct,1)+'</td><td>'+fmt(r.mean_covered_time_min,1)+'</td></tr>'));
 $('comparison-tables').innerHTML=html||'<div class="comparison-state">확보된 비교 결과가 없습니다.</div>';
 $('fixed-comparison-tables').innerHTML=fixedComparisonMarkup(c.fixed_site_comparison);
}

async function compareConditions(tab='comparison'){
 if(S.busy||!S.data||S.collectionDirty)return;
 let payload;try{payload=optimizePayload();}catch(error){message(error.message);return;}
 const {epoch,signal}=beginRequest('compare');
 showResults(true,tab);
 renderComparison();
 try{
  const initial=await post('/api/planning/compare',payload,signal),result=await waitJob(initial,epoch,signal);
  if(epoch!==S.epoch)return;
  S.comparison=result;S.comparisonRequest=clone(payload);S.comparisonCollection=clone(S.collectionRequest);
 }catch(error){
  if(error.name!=='AbortError'&&epoch===S.epoch)message(error.message);
 }finally{
  endBusy(epoch);
  if(epoch===S.epoch&&S.supportStatus!=='complete'&&S.supportEpoch!==epoch)void loadSupport(S.areaId,epoch,signal);
 }
}

function verificationKey(payload){
 const {condition,selection_strategy,travel_mode,reference_candidate_ids,...settings}=payload;
 return JSON.stringify({...settings,reference_candidate_ids:reference_candidate_ids.slice().sort()});
}

function verificationPayload(){
 if(!S.resultRequest||!S.selected.length)return null;
 return {...S.resultRequest,reference_candidate_ids:S.selected.slice()};
}

function currentVerification(){
 const payload=verificationPayload();
 return payload&&S.verification?.key===verificationKey(payload)?S.verification:null;
}

function renderEvidence(){
 const panel=$('evidence-wrap');
 if(panel.hidden||$('result-panel').hidden)return;
 const verification=currentVerification();
 window.SiteEvidence?.render(panel,{
  map:S.map,result:S.result,request:S.resultRequest,candidates:S.candidates,
  comparison:verification?.result,comparisonStale:S.pendingDirty,resultStale:S.pendingDirty,
  verificationError:S.verificationError,busy:S.busy,canCompare:!!S.result&&!S.pendingDirty,address:candidateAddress,
  focus:id=>focusCandidate(id,true),compare:()=>verifyConditions(),openReport:openAnalysisReport,
 });
}

async function verifyConditions({showPanel=true}={}){
 if(S.busy||S.pendingDirty)return null;
 const cached=currentVerification();
 if(cached)return cached;
 const payload=verificationPayload();
 if(!payload)return null;
 S.verificationError='';
 const {epoch,signal}=beginRequest('verify');
 if(showPanel)showResults(true,'evidence');
 try{
  const result=await post('/api/planning/verify',payload,signal);
  if(epoch===S.epoch){
   S.verification={key:verificationKey(payload),result,payload,collection:clone(S.resultCollection)};
   return S.verification;
  }
 }catch(error){
  if(error.name!=='AbortError'&&epoch===S.epoch)S.verificationError=error.message;
 }finally{
  endBusy(epoch);
 }
 return null;
}

function renderJourney(){
 const panel=$('journey-wrap');
 window.JourneyCompare?.render(panel,{
  map:S.map,areaId:S.areaId,areaName:S.dataName,
  active:!panel.hidden&&!$('result-panel').hidden,
  conditions:captureConditions(),selectedIds:S.selected,request,post,openReport:openJourneyReport,
 });
}

function openJourneyReport(result){
 if(!result||result.area_id!==S.areaId||!window.AnalysisReport)return;
 const preview=window.open('','_blank');
 if(!preview){message('PDF 미리보기 창을 열 수 없습니다.');return;}
 preview.opener=null;
 preview.document.title='여정 비교 보고서';
 preview.document.body.textContent='여정 비교 보고서를 준비하고 있습니다.';
 void window.AnalysisReport.openJourney({
  result,areaName:S.dataName,roads:S.data?.layers?.roads,
 },preview).catch(error=>{if(!preview.closed)preview.document.body.textContent='보고서를 준비할 수 없습니다. '+error.message;});
}

function openAnalysisReport(){
 if(!S.result||S.pendingDirty||S.busy){message('현재 조건으로 분석을 실행하세요.');return;}
 if(!window.AnalysisReport){message('PDF 미리보기를 준비 중입니다.');return;}
 const preview=window.open('','_blank');
 if(!preview){message('PDF 미리보기 창을 열 수 없습니다.');return;}
 preview.opener=null;
 preview.document.title='분석 보고서 준비';
 preview.document.body.style.cssText='font:16px/1.6 "Malgun Gothic",sans-serif;padding:32px;color:#244b68';
 preview.document.body.textContent='세 기후조건을 교차확인하고 보고서를 준비하고 있습니다.';
 const payload={
  title:'거점 입지 분석',areaName:S.dataName,areaId:S.areaId,settings:S.resultRequest,result:S.result,
  candidates:S.candidates,collection:S.resultCollection,availability:S.availability,
  sources:S.data.sources,supportMetadata:S.support?.metadata,mapCondition:S.resultRequest.condition,
  mapScope:S.analysisMode?S.mapScope:null,sampling:samplingDescription(),
 };
 const mapSnapshot=mapSVG();
 const snapshot=S.result;
 const data=S.data;
 const mapReady=S.analysisMode&&S.mapScope==='district'&&S.overviewLoading
  ?S.overviewRequest.then(()=>S.data===data&&S.result===snapshot&&S.analysisMode&&S.mapScope==='district'?mapSVG():mapSnapshot)
  :Promise.resolve(mapSnapshot);
 void Promise.all([verifyConditions({showPanel:false}),mapReady]).then(([verification,svg])=>{
  if(preview.closed)return;
  return window.AnalysisReport.open({...payload,mapSvg:svg,comparison:verification?.result,
   comparisonSettings:verification?.payload,comparisonCollection:verification?.collection,
   verificationError:S.result===snapshot?S.verificationError:null},preview);
 }).catch(error=>{if(!preview.closed)preview.document.body.textContent='보고서를 준비할 수 없습니다. '+error.message;});
}

function openComparison(tab){
 let payload;try{payload=optimizePayload();}catch(error){message(error.message);return;}
 if(tab==='fixed'&&S.comparisonRequest)payload={...payload,condition:S.comparisonRequest.condition};
 if(S.comparison&&conditionsEqual(payload,S.comparisonRequest))showResults(true,tab);
 else void compareConditions(tab);
}

async function openFixedAnalysis(){
 if(S.busy||S.collectionDirty||!S.data)return;
 if(!S.result?.robust||S.pendingDirty||$('selection-strategy').value!=='robust'){
  $('selection-strategy').value='robust';
  updateClimateControls();
  await analyze();
 }
 if(S.result?.robust&&!S.pendingDirty)openComparison('fixed');
}

function download(content,type,name){const url=URL.createObjectURL(new Blob([content],{type})),a=document.createElement('a');a.href=url;a.download=name;document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),1500);}

function downloadCsv(rows,name){
 const content=rows.map(row=>row.map(value=>'"'+String(value??'').replace(/"/g,'""')+'"').join(',')).join('\r\n');
 download('\ufeff'+content,'text/csv;charset=utf-8',name+'.csv');
}

function saveFixedComparison(){
 const fixed=S.comparison?.fixed_site_comparison,p=S.comparisonRequest;
 if(!fixed?.rows?.length||!p)return;
 const rows=[['area_id','strategy','candidate_ids','condition','threshold_min','mobility',
  'covered_samples','total_samples','sample_coverage_pct','weighted_coverage_pct',
  'worst_weighted_coverage_pct','worst_conditions','demand_mode','weight_total',
  'combinations_checked','combinations_total','algorithm','verified','heat_speed_factor','ice_restriction','ice_slope_threshold_deg']];
 fixed.rows.forEach(row=>{
  Object.entries(row.scenarios).forEach(([condition,m])=>{
   rows.push([p.area_id,row.id,row.selected_ids.join(' '),condition,fixed.threshold_min,p.mobility,
    m.covered_sample_points,m.total_sample_points,m.sample_coverage_pct,m.weighted_coverage_pct,
    row.worst_weighted_coverage_pct,row.worst_conditions.join(' '),fixed.demand_mode,fixed.weight_total,
    fixed.combinations_checked,fixed.combinations_total,fixed.algorithm,fixed.verified,
    p.heat_speed_factor,p.ice_restriction,p.ice_slope_threshold_deg]);
  });
 });
 downloadCsv(rows,p.area_id+'-고정거점비교');
}

function mapSVG(){
  const w=1600,mapH=1000,mapW=1260,pad=36,R=6378137;
  const g=mapGeometry(),national=S.areaId!=="dongjak",overview=activeOverview(),regional=regionalShape();
  const b=analysisBounds()||S.map.getBounds();
  const merc=lat=>R*Math.log(Math.tan(Math.PI/4+lat*Math.PI/360));
  const west=R*b.getWest()*Math.PI/180,east=R*b.getEast()*Math.PI/180;
  const north=merc(b.getNorth()),south=merc(b.getSouth());
  const scale=Math.min((mapW-pad*2)/(east-west),(mapH-pad*2)/(north-south));
  const spanX=(east-west)*scale,spanY=(north-south)*scale;
  const ox=(mapW-spanX)/2,oy=(mapH-spanY)/2;
  const zoom=Math.log2(scale*2*Math.PI*R/256);
  const candidateById=new Map(S.candidates.map(c=>[idOf(c),c]));
  const sites=S.selected.flatMap((id,index)=>{
    const candidate=candidateById.get(id);
    return candidate?[{candidate,label:selectedLabel(id,index)}]:[];
  });
  const h=mapH+(sites.length?66+Math.ceil(sites.length/2)*49:0);
  const project=p=>[ox+(R*p[0]*Math.PI/180-west)*scale,oy+(north-merc(p[1]))*scale],line=coordinates=>coordinates.map((p,i)=>`${i?'L':'M'}${project(p).map(v=>v.toFixed(2)).join(',')}`).join('');
  function path(g){if(g?.type==='Polygon')return g.coordinates.map(r=>line(r)+'Z').join('');if(g?.type==='MultiPolygon')return g.coordinates.flatMap(p=>p.map(r=>line(r)+'Z')).join('');if(g?.type==='LineString')return line(g.coordinates);if(g?.type==='MultiLineString')return g.coordinates.map(line).join('');return '';}
  const paths=(geo,attrs)=>features(geo).map(f=>{const d=path(f.geometry);return d?`<path d="${d}" ${typeof attrs==='function'?attrs(f):attrs}/>`:'';}).join('');
  const points=(geo,color,r=4)=>features(geo).filter(f=>f.geometry?.type==='Point').map(f=>{const [x,y]=project(f.geometry.coordinates),fill=typeof color==='function'?color(f):color;return `<circle cx="${x}" cy="${y}" r="${r}" fill="${fill}" stroke="white" stroke-width="1"/>`;}).join('');
  const visible=key=>$('layer-'+key)?.checked&&!$('layer-'+key)?.disabled;
  const text=(x,y,value,size=15,weight=400,anchor='start',color='#625b6b')=>`<text x="${x}" y="${y}" text-anchor="${anchor}" font-family="Malgun Gothic,sans-serif" font-size="${size}" font-weight="${weight}" fill="${color}">${esc(value)}</text>`;
  const {social,price,both}=thematicVisibility(),labels=thematicLabels(),classes=socialClasses();
  const footprint=overview||!national?g.district:g.collection_extent;
  const studyPolygons=features(footprint).flatMap(({geometry})=>geometry?.type==="Polygon"?[geometry.coordinates]:geometry?.type==="MultiPolygon"?geometry.coordinates:[]);
  const projectedStudy=studyPolygons.map(polygon=>polygon.map(ring=>ring.map(project)));
  function insideRing(x,y,ring){
    let inside=false;
    for(let i=0,j=ring.length-1;i<ring.length;j=i++){
      const [xi,yi]=ring[i],[xj,yj]=ring[j];
      if((yi>y)!==(yj>y)&&x<(xj-xi)*(y-yi)/(yj-yi)+xi)inside=!inside;
    }
    return inside;
  }
  const insideFrame=(x,y)=>x>=ox-1&&x<=ox+spanX+1&&y>=oy-1&&y<=oy+spanY+1;
  const insideMap=(x,y)=>insideFrame(x,y)&&
    (!projectedStudy.length||projectedStudy.some(([outer,...holes])=>insideRing(x,y,outer)&&!holes.some(ring=>insideRing(x,y,ring))));
  const radius=selected=>Math.max(5,Math.min(selected?14:9,siteMarkerDiameter(selected,zoom)/2));
  const occupied=[];
  const clipShape=projectedStudy.length?paths(footprint,'clip-rule="evenodd"'):`<rect x="${ox}" y="${oy}" width="${spanX}" height="${spanY}"/>`;
  let svg=`<svg xmlns="http://www.w3.org/2000/svg" width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" data-map-view="${!S.analysisMode?'basemap':regional?'regional':'sampling'}"><rect width="${w}" height="${h}" fill="white"/><defs><clipPath id="map-frame"><rect width="${mapW}" height="${mapH}"/></clipPath><clipPath id="canvas-map"><rect width="${mapW}" height="${mapH}"/></clipPath><clipPath id="study-shape">${clipShape}</clipPath></defs><g clip-path="url(#map-frame)"><g clip-path="url(#study-shape)" fill-rule="evenodd">`;
  if(overview||!social&&!price)svg+=paths(features(g.district).length?g.district:g.dongs,'fill="#edf0f0" stroke="none"');
  if(both)svg+=paths(S.thematicGeometry,f=>{
    const style=analysisStyle(f);
    const outline=style.stroke?`stroke="${style.color}" stroke-width="${style.weight}"`:'stroke="none"';
    const dash=style.dashArray?` stroke-dasharray="${style.dashArray}"`:'';
    return `fill="${style.fillColor}" ${outline}${dash}${priorityArea(f)?' data-map-layer="priority-area"':''}`;
  });
  else if(social)svg+=paths(S.socialGeometry,f=>`fill="${socialFill(socialClass(f,classes))}" fill-opacity=".9" stroke="none"`);
  else if(price)svg+=paths(S.priceGeometry,f=>`fill="${priceFill(f)}" stroke="none"`);
  if(visible('terrain'))svg+=paths(g.terrain,f=>{const s=terrainStyle(f);return `fill="${s.fillColor}" fill-opacity="${s.fillOpacity}" stroke="white" stroke-width="${s.weight}" stroke-opacity="${s.opacity}"`;});
  if(visible('buildings'))svg+=paths(g.buildings,'fill="#cbc8c0" fill-opacity=".65" stroke="#aaa79e" stroke-width=".5"');
  if(visible('roads'))svg+=paths(g.roads,'fill="none" stroke="#83919a" stroke-width="1.1" stroke-opacity=".8"');
  if(visible('stations'))svg+=points(g.stations,COLORS.station,4);
  if(visible('landmarks'))svg+=points(g.landmarks,COLORS.facility,3);
  if(visible('bus_stops'))svg+=points(g.bus_stops,'#78639c',4);
  if(visible('heat_shelters'))svg+=points(g.heat_shelters,'#ce7637',4.5);
  if(visible('cold_shelters'))svg+=points(g.cold_shelters,'#468da5',4.5);
  if(visible('terrain_aspect'))svg+=points(fc(northTerrainFeatures()),'#876aa7',2.2);
  if(S.result?.travel_mode==='time'){
    if(visible('restricted_edges'))svg+=paths(S.result.analysis_layers?.restricted_edges,'fill="none" stroke="#9a5379" stroke-width="2.2" stroke-dasharray="4 4"');
    if(showConnections())svg+=paths(S.result.connections,'fill="none" stroke="#bb512c" stroke-width="2.5" stroke-opacity=".85"');
    if(visible('origins'))svg+=points(S.result.analysis_layers?.origins,f=>f.properties?.covered===true?'#528375':num(get(f.properties,'travel_time_min','time_min'))===null?'#a1a7ac':'#bc7351',4);
  }
  if(visible('terrain'))svg+=paths(g.terrain_missing,'fill="none" stroke="#a27653" stroke-width=".8" stroke-dasharray="3 3"');
  if(visible("boundary")){
    svg+=paths(g.dongs,national&&!overview?'fill="none" stroke="#758996" stroke-width="1.4"':'fill="none" stroke="white" stroke-width="2.8"');
    if(national&&!overview)svg+=paths(g.district,'fill="none" stroke="#24242b" stroke-width="4.8" stroke-linejoin="round"');
  }
  svg+='</g>';
  if(visible('buffers')){
    const polygons=stationBufferPolygons();
    const style='data-map-layer="station-buffer" fill="none" stroke="#4b5c62" stroke-width="1.7" stroke-dasharray="8 5" stroke-opacity=".7"';
    if(polygons)svg+=paths(polygons,style);
    else stationBufferPoints(g).forEach(point=>{
      const [x,y]=project(point),radius=Number($('buffer-radius').value)*scale/Math.cos(point[1]*Math.PI/180);
      svg+=`<circle cx="${x}" cy="${y}" r="${radius}" ${style}/>`;
    });
  }
  if((overview||!national)&&visible('boundary'))svg+=paths(g.district,'fill="none" stroke="#24242b" stroke-width="4.8" stroke-linejoin="round"');
  svg+='</g><g clip-path="url(#canvas-map)">';
  svg+=paths(samplingExtent(),'fill="none" stroke="white" stroke-width="7" stroke-linejoin="round"');
  svg+=paths(samplingExtent(),`data-map-layer="sampling-extent" fill="none" stroke="${SAMPLING_COLOR}" stroke-width="3.8" stroke-linejoin="round"`);
  const markers=[];
  S.candidates.forEach((candidate,i)=>{
    const id=idOf(candidate),index=S.selected.indexOf(id),selected=index>=0;
    if(!selected&&!visible("candidates"))return;
    const coords=xy(candidate);
    if(!coords)return;
    const [x,y]=project(coords);
    if(!(selected?insideFrame(x,y):insideMap(x,y)))return;
    const r=radius(selected);
    occupied.push([x-r-4,y-r-4,x+r+4,y+r+4]);
    markers.push({x,y,r,selected,label:selected?selectedLabel(id,index):String(i+1)});
  });
  if(visible("boundary"))features(g.dongs).forEach(f=>{
    const coords=pointOfFeature(f),name=get(f.properties,"name","adm_name");
    if(!coords||!name)return;
    const [x,y]=project(coords),label=String(name),size=national?17:19;
    const halfWidth=Array.from(label).reduce((sum,char)=>sum+(/[^\x00-\x7f]/.test(char)?1:.59),0)*size/2+5;
    const [left,top,right,bottom]=[x-halfWidth,y-13,x+halfWidth,y+13];
    if(![[left,top],[right,top],[left,bottom],[right,bottom]].every(([xx,yy])=>insideMap(xx,yy)))return;
    if(occupied.some(([a,b,c,d])=>left<c&&right>a&&top<d&&bottom>b))return;
    occupied.push([left,top,right,bottom]);
    svg+=`<text x="${x}" y="${y+6}" text-anchor="middle" font-family="Malgun Gothic,sans-serif" font-size="${size}" font-weight="800" fill="#26232d" stroke="white" stroke-width="4" paint-order="stroke">${esc(label)}</text>`;
  });
  markers.sort((a,b)=>Number(a.selected)-Number(b.selected)).forEach(({x,y,r,selected,label})=>{
    const color=selected?"#ffbc30":"white",size=selected?Math.min(13,r+2):Math.min(10,r+1);
    svg+=`<circle cx="${x}" cy="${y}" r="${r}" fill="${color}" stroke="white" stroke-width="5"/><circle cx="${x}" cy="${y}" r="${r}" fill="${color}" stroke="#29252d" stroke-width="${selected?2:1}"/>`;
    svg+=text(x,y+size*.34,label,size,700,"middle","#26232d");
  });
  svg+="</g>";
  const extraLegend=[['bus_stops','#78639c','버스정류소'],['heat_shelters','#ce7637','무더위쉼터'],['cold_shelters','#468da5','한파쉼터'],['terrain_aspect','#876aa7','북향·급경사 지형']].filter(([key])=>visible(key));if(S.result?.travel_mode==='time'&&visible('origins'))extraLegend.push(['origins','#528375','기준 내 표본'],['origins','#bc7351','기준시간 초과'],['origins','#a1a7ac','경로 미확보']);if(S.result?.travel_mode==='time'&&visible('restricted_edges'))extraLegend.push(['restricted_edges','#9a5379','설정 기준으로 제외한 도로']);if(extraLegend.length){const ly0=mapH-28-extraLegend.length*21;svg+=`<rect x="20" y="${ly0-14}" width="235" height="${extraLegend.length*21+16}" fill="white" fill-opacity=".94"/>`;extraLegend.forEach(([key,color,label],i)=>{const y=ly0+i*21;svg+=(key==='restricted_edges'?`<path d="M30 ${y}h16" stroke="${color}" stroke-width="2" stroke-dasharray="4 3"/>`:`<circle cx="38" cy="${y}" r="4" fill="${color}"/>`)+text(54,y+4,label,12,400,'start','#526777');});}
  const lx=1305,cell=57,sampling=samplingDescription();let ly=sampling?180:145;
  if(scopeCaption())svg+=text(lx,25,scopeCaption(),14,700,'start','#324957');
  if(S.result?.robust){
    const p=S.resultRequest||{},r=S.result.robust;
    svg+=text(lx,48,(r.verified?"강건 고정":"강건 탐색")+" · "+(CONDITION_NAMES[p.condition]||"평상시")+" "+fmt(p.threshold_min??r.threshold_min??10)+"분",17,700);
    svg+=text(lx,75,worstCoverageLabel(r.demand_mode)+' '+fmt(r.worst_weighted_coverage_pct,2)+'%',14);
  }
  if(sampling){
    svg+=`<path d="M${lx} 99h25" stroke="${SAMPLING_COLOR}" stroke-width="3.8"/>`;
    svg+=text(lx+34,104,sampling.title,14,700,'start',SAMPLING_COLOR)+text(lx+34,121,sampling.detail,12);
  }
  if(both){
    svg+=text(lx+cell*1.5,ly-38,'↑ 세로 · '+labels.social+' 상대지표',14,700,'middle','#25232d');
    if(labels.reference)svg+=text(lx+cell*1.5,ly-15,labels.reference,12,400,'middle');
    for(let y=0;y<3;y++)for(let x=0;x<3;x++)
      svg+=`<rect x="${lx+x*cell}" y="${ly+(2-y)*cell}" width="${cell}" height="${cell}" fill="${BIVARIATE[y][x]}" stroke="white" stroke-width="2"/>`;
    svg+=`<rect data-map-layer="priority-cell" x="${lx+2}" y="${ly+2}" width="${cell-4}" height="${cell-4}" fill="none" stroke="${PRIORITY_STROKE}" stroke-width="3"/>`;
    ['높음','중간','낮음'].forEach((label,i)=>svg+=text(lx-12,ly+(i+.5)*cell+5,label,13,400,'end'));
    ['낮음','중간','높음'].forEach((label,i)=>svg+=text(lx+(i+.5)*cell,ly+3*cell+24,label,13,400,'middle'));
    svg+=text(lx+cell*1.5,ly+3*cell+53,'가로 · 주택가격 →',15,700,'middle','#25232d');
    ly+=3*cell+77;
    svg+=text(lx,ly,'우선 검토',14,700,'start',PRIORITY_STROKE)+text(lx,ly+20,priorityCaption(labels),13,400,'start',PRIORITY_STROKE);
    ly+=44;
    if(!features(S.thematicGeometry).some(priorityArea)){
      svg+=text(lx,ly-6,'현재 지도 범위에 해당 구역 없음',12);
      ly+=15;
    }
    if(priorityCalculationCaption()){
      svg+=text(lx,ly-5,priorityCalculationCaption(),11);
      ly+=18;
    }
  }
  else if(social){
    svg+=text(lx,ly,labels.social+' 상대지표',16,700);
    if(labels.reference){ly+=20;svg+=text(lx,ly,labels.reference,12);}
    ly+=35;
    ['#e4dced','#b69bd0','#7b5b9d'].forEach((color,i)=>{
      svg+='<rect x="'+(lx+i*cell)+'" y="'+ly+'" width="'+cell+'" height="35" fill="'+color+'" stroke="white"/>';
      svg+=text(lx+(i+.5)*cell,ly+57,['낮음','중간','높음'][i],13,400,'middle');
    });
    ly+=95;
  }
  if(price){
    svg+=text(lx,ly,labels.price+' · 만원/㎡',15,700);
    ly+=30;
    priceLegendRanges().forEach(label=>{svg+=text(lx,ly,label,14);ly+=26;});
    if(S.mapThematic?.price_units?.includes('legal_dong')){
      svg+=`<rect x="${lx}" y="${ly-13}" width="15" height="15" fill="#f6f6f6" stroke="#a39e99" stroke-dasharray="3 3"/>`+text(lx+24,ly,'동별 지표 미확보',13);
      ly+=25;
    }
    ly+=19;
  }
  if(visible('terrain')&&features(g.terrain).length){
    svg+=text(lx,ly,'지형 경사'+(gridSize()?' · '+fmt(gridSize())+'m 격자':' · °'),15,700);
    ly+=33;
    SLOPE_LABELS.forEach((label,i)=>{
      svg+=`<rect x="${lx}" y="${ly-16}" width="31" height="25" fill="#141414" fill-opacity="${SLOPE_ALPHA[i]}" stroke="#b0adb5" stroke-width=".8"/>`+text(lx+46,ly+3,label,14);
      ly+=37;
    });
    ly+=15;
  }
  if(visible('buffers')&&stationBufferPoints(g).length){svg+=`<path d="M${lx} ${ly}h50" fill="none" stroke="#4b5c62" stroke-width="2" stroke-dasharray="8 5"/>`+text(lx+65,ly+5,'역 '+$('buffer-radius').value+'m',14);ly+=48;}
  if(sites.length){
    svg+=`<circle cx="${lx+15}" cy="${ly}" r="10" fill="#ffbc30" stroke="#29252d" stroke-width="2"/>`;
    svg+=text(lx+15,ly+4,sites[0].label,11,700,"middle","#26232d")+text(lx+38,ly+5,"선정",14);
    svg+=`<path d="M${pad} ${mapH+8}H${w-pad}" stroke="#c6c3ca" stroke-width="1"/>`;
    svg+=text(pad,mapH+38,"선정 위치",20,700,"start","#25232d");
    const columnWidth=(w-pad*2-32)/2;
    function addressLine(x,y,value,size,weight){
      const string=String(value??""),limit=columnWidth-42;
      const estimate=Array.from(string).reduce((sum,char)=>sum+(/[^\x00-\x7f]/.test(char)?1:.59),0)*size;
      const fit=estimate>limit?` textLength="${limit}" lengthAdjust="spacingAndGlyphs"`:"";
      return `<text x="${x}" y="${y}" font-family="Malgun Gothic,sans-serif" font-size="${size}" font-weight="${weight}" fill="#25232d"${fit}>${esc(string)}</text>`;
    }
    sites.forEach(({candidate,label},index)=>{
      const x=pad+(index%2)*(columnWidth+32),y=mapH+65+Math.floor(index/2)*49;
      const address=candidateAddress(candidate);
      const area=address.area||"행정구역 미확인",street=address.street||"인접 도로명 미등록";
      svg+=`<circle cx="${x+12}" cy="${y-4}" r="10" fill="#ffbc30" stroke="#29252d" stroke-width="1.5"/>`;
      svg+=text(x+12,y,label,11,700,"middle","#26232d");
      svg+=addressLine(x+32,y,`${area} · ${street}`,16,700);
      const station=stationBufferStatus(candidate);
      const detail=[address.coordinates&&"위도·경도 "+address.coordinates,station&&"역 "+station].filter(Boolean).join(' · ');
      if(detail)svg+=addressLine(x+32,y+21,detail,13,400);
    });
  }
  svg+=text(w-16,h-14,overview?"Terrain Tiles DEM · SGIS 기반 경계 · © OpenStreetMap contributors":"© OpenStreetMap contributors",10,400,"end","#899097")+"</svg>";
  return svg;
}

function clone(value){return value==null?value:JSON.parse(JSON.stringify(value));}
function on(id,event,callback){$(id)?.addEventListener(event,callback);}
function sameCenter(a,b){return !!a&&!!b&&Math.abs(a.lat-b.lat)<.000002&&Math.abs(a.lon-b.lon)<.000002;}
function selectedRadius(){return $('area-radius').value==='loaded'?(num(S.collectionRequest?.radius_m)??num(S.data?.radius_m)??1200):Number($('area-radius').value);}
function collectionTarget(){return S.center?{lat:S.center.lat,lon:S.center.lon,radius_m:selectedRadius(),region_name:S.centerName}:null;}
function canReuseCollection(target=collectionTarget()){if(!S.data||!S.areaId||!sameCenter(target,S.collectionRequest))return false;return $('area-radius').value==='loaded'||Math.abs(target.radius_m-(S.collectionRequest?.radius_m??-1))<1;}
function captureDemandWeights(){
 const fields=Object.fromEntries(DEMAND_METRICS.map(metric=>[metric+'_demand_weight',Number($('demand-'+metric).value)/100]));
 return {...fields,priority_demand_multiplier:Number($('demand-priority').value)};
}

const RECORD_CONTROLS={
 hub_count:'hub-count',radius_m:'walk-radius',selection_strategy:'selection-strategy',
 travel_mode:'travel-mode',threshold_min:'threshold-min',condition:'condition',mobility:'mobility',
 heat_speed_factor:'heat-speed-factor',ice_restriction:'ice-restriction',
 ice_slope_threshold_deg:'ice-slope-threshold',wheelchair_max_slope_deg:'wheelchair-max-slope',
 transit_mode:'transit-mode',algorithm:'algorithm',priority_demand_multiplier:'demand-priority',
};

function parseAnalysisRecord(text){
 const file=JSON.parse(text),saved=file?.settings,area=file?.area_id;
 if(!saved||! /^(dongjak|area_[0-9a-f]{12})$/.test(area||'')||saved.area_id!==area||
    (file.record_format!==undefined&&(file.record_format!=='resilience-gis-analysis'||file.record_version!==1))){
  throw new Error('이 도구에서 저장한 분석 기록을 선택하세요.');
 }
 const settings={area_id:area,seed:42,population:60,generations:60};
 for(const [key,id] of Object.entries(RECORD_CONTROLS)){
  const value=saved[key],input=$(id);
  const valid=key==='hub_count'?Number.isInteger(value)&&value>=1&&value<=MAX_HUB_COUNT
   :input.tagName==='SELECT'?[...input.options].some(option=>option.value===value)
   :key==='wheelchair_max_slope_deg'&&value===null||Number.isFinite(value)&&value>=Number(input.min)&&value<=Number(input.max);
  if(!valid)throw new Error('기록의 입력값을 확인하세요. '+id);
  settings[key]=value;
 }
 for(const key of DEMAND_WEIGHT_KEYS){
  if(!Number.isFinite(saved[key])||saved[key]<0||saved[key]>1)throw new Error('기록의 수요 세부 비중을 확인하세요.');
  settings[key]=saved[key];
 }
 if(typeof saved.prefer_outside_station_500m!=='boolean')throw new Error('기록의 철도역 우선 조건을 확인하세요.');
 settings.prefer_outside_station_500m=saved.prefer_outside_station_500m;
 settings.weights=Object.fromEntries(CRITERIA.map(key=>[key,saved.weights?.[key]]));
 const weights=Object.values(settings.weights);
 if(weights.some(value=>!Number.isFinite(value)||value<0||value>1)||!weights.some(value=>value>0))throw new Error('기록의 평가 비중을 확인하세요.');
 const collection=file.collection_request;
 const canCollect=collection&&Number.isFinite(collection.lat)&&collection.lat>=32.5&&collection.lat<=39&&
  Number.isFinite(collection.lon)&&collection.lon>=124&&collection.lon<=132.1&&
  Number.isFinite(collection.radius_m)&&collection.radius_m>=500&&collection.radius_m<=2000;
 return {settings,collection:canCollect?{lat:collection.lat,lon:collection.lon,radius_m:collection.radius_m}:null,
  snapshot:file.analysis_snapshot||file.result?.analysis_snapshot};
}

function applyRecordedConditions(settings){
 if(settings.hub_count>S.candidates.length)throw new Error('현재 자료에 기록의 거점 수만큼 후보가 없습니다.');
 for(const [key,id] of Object.entries(RECORD_CONTROLS))$(id).value=settings[key]??'';
 CRITERIA.forEach(key=>{$('weight-'+key).value=100*settings.weights[key];});
 DEMAND_METRICS.forEach(key=>{$('demand-'+key).value=100*settings[key+'_demand_weight'];});
 $('prefer-outside-station').checked=settings.prefer_outside_station_500m;
 updateClimateControls();
 $('algorithm').value=settings.algorithm;
}

async function readAnalysisRecord(input){
 const file=input.files?.[0];
 input.value='';
 if(!file||S.busy)return;
 try{
  if(file.size>20*1024*1024)throw new Error('20MB 이하의 분석 기록을 선택하세요.');
  const record=parseAnalysisRecord(await file.text());
  if(!S.busy)await loadCached(record.settings.area_id,{record});
 }catch(error){message(error instanceof SyntaxError?'JSON 분석 기록을 읽을 수 없습니다.':error.message);}
}

function captureConditions(){return {hub_count:Number($('hub-count').value),radius_m:Number($('walk-radius').value),weights:Object.fromEntries(CRITERIA.map(k=>[k,Math.max(0,Number($('weight-'+k).value)||0)])),algorithm:$('algorithm').value,seed:42,population:60,generations:60,selection_strategy:$('selection-strategy').value,travel_mode:$('travel-mode').value,threshold_min:Number($('threshold-min').value),condition:$('condition').value,mobility:$('mobility').value,heat_speed_factor:Number($('heat-speed-factor').value),ice_restriction:$('ice-restriction').value,ice_slope_threshold_deg:Number($('ice-slope-threshold').value),wheelchair_max_slope_deg:num($('wheelchair-max-slope').value),transit_mode:$('transit-mode').value,prefer_outside_station_500m:$('prefer-outside-station').checked,...captureDemandWeights()};}
function payloadFrom(conditions,areaId=S.areaId){
 const payload=clone(conditions),enabled=criteriaEnabled();
 if(!Number.isFinite(payload.radius_m)||payload.radius_m<100||payload.radius_m>1500)throw new Error('보행 거리는 100~1,500m로 입력하세요.');
 if(!Number.isFinite(payload.threshold_min)||payload.threshold_min<1||payload.threshold_min>60)throw new Error('도달 시간은 1~60분으로 입력하세요.');
 if(!Number.isFinite(payload.heat_speed_factor)||payload.heat_speed_factor<=0||payload.heat_speed_factor>1)throw new Error('폭염 속도계수는 0보다 크고 1 이하로 입력하세요.');
 if(!Number.isFinite(payload.ice_slope_threshold_deg)||payload.ice_slope_threshold_deg<=0||payload.ice_slope_threshold_deg>=90)throw new Error('급경사 기준을 확인하세요.');
 if(payload.wheelchair_max_slope_deg!==null&&(payload.wheelchair_max_slope_deg<=0||payload.wheelchair_max_slope_deg>=90))throw new Error('경사 제외 기준을 확인하세요.');
 if(DEMAND_WEIGHT_KEYS.some(key=>!Number.isFinite(payload[key])||payload[key]<0||payload[key]>1))throw new Error('수요 세부 비중은 0~100으로 입력하세요.');
 const multiplier=payload.priority_demand_multiplier;
 if(!Number.isFinite(multiplier)||multiplier<1||multiplier>5)throw new Error('우선 표본 배율은 1~5배로 입력하세요.');
 CRITERIA.forEach(key=>{if(!enabled[key])payload.weights[key]=0;});
 const sum=Object.values(payload.weights).reduce((a,b)=>a+b,0);
 if(!sum)throw new Error('평가 비중 0');
 CRITERIA.forEach(key=>payload.weights[key]/=sum);
 return {area_id:areaId,...payload};
}
function optimizePayload(){return payloadFrom(captureConditions());}
function conditionsEqual(a,b){if(!a||!b||a.area_id!==b.area_id||a.hub_count!==b.hub_count||a.radius_m!==b.radius_m||a.algorithm!==b.algorithm||PLANNING_KEYS.some(key=>(a[key]??null)!==(b[key]??null)))return false;const enabled=criteriaEnabled(),activeWeights=p=>{const weights=Object.fromEntries(CRITERIA.map(k=>[k,enabled[k]?(p.weights[k]||0):0])),sum=Object.values(weights).reduce((x,y)=>x+y,0);return Object.fromEntries(CRITERIA.map(k=>[k,sum?weights[k]/sum:0]));},aw=activeWeights(a),bw=activeWeights(b);return CRITERIA.every(k=>Math.abs(aw[k]-bw[k])<1e-8);}
function updateClimateControls(source=null){
 const robust=$('selection-strategy').value==='robust',travel=$('travel-mode');
 travel.disabled=robust;
 if(robust||(source==='condition'&&$('condition').value!=='normal')||(source==='mobility'&&$('mobility').value!=='standard'))travel.value='time';
 if(source==='travel-mode'&&travel.value==='distance'){$('condition').value='normal';$('mobility').value='standard';}
 const time=travel.value==='time',condition=$('condition').value;
 const exact=time||$('transit-mode').value==='combined',alg=$('algorithm');
 if(exact&&!alg.disabled){S.distanceAlgorithm=alg.value;alg.value='exact';alg.disabled=true;}
 else if(!exact&&alg.disabled){alg.disabled=false;alg.value=S.distanceAlgorithm||'genetic';}
 $('distance-threshold-row').hidden=time;
 $('time-threshold-row').hidden=!time;
 $('heat-factor-row').hidden=!robust&&condition!=='heat';
 const ice=robust||condition==='ice';
 $('ice-rule-row').hidden=!ice;
 $('ice-slope-row').hidden=!ice||$('ice-restriction').value==='none';
 $('wheelchair-slope-row').hidden=$('mobility').value!=='wheelchair';
 $('condition-label').textContent=robust?'지도 기후':'기후 조건';
 $('weight-settings-label').textContent=robust?'비교용 평가 비중':'평가 비중';
 $('scenario-short').textContent=CONDITION_NAMES[condition]+' · '+(time?fmt($('threshold-min').value)+'분':'거리');
 $('label-access_gap').textContent=$('transit-mode').value==='combined'?'역·버스 공백':'역 공백';
 if(source==='ice-slope-threshold'&&S.data){drawSupportLayers();applyLayers();renderLegend();}
}
function configureHubCount(){
 const input=$('hub-count'),count=Number(input.value)||1;
 const limit=Math.max(1,Math.min(MAX_HUB_COUNT,S.candidates.length));
 input.innerHTML=Array.from({length:limit},(_,i)=>`<option value="${i+1}">${i+1}개</option>`).join('');
 input.value=String(Math.min(count,limit));
}
function updateSearchLabel(){
 const n=S.candidates.length,k=Math.min(Number($('hub-count').value)||1,n);
 let combinations=1;
 for(let i=1;i<=k;i++)combinations=combinations*(n-i+1)/i;
 const large=combinations>EXACT_COMBINATION_LIMIT;
 $('algorithm').querySelector('option[value="exact"]').textContent=large?'조합 탐색':'전수';
 $('algorithm').querySelector('option[value="genetic"]').textContent=large?'조합 탐색':'유전 + 전수';
}
function renderMapScenarios(){
 const bar=$('map-scenarios'),summary=$('map-scenario-summary');
 const time=S.result?.travel_mode==='time',condition=S.resultRequest?.condition;
 bar.hidden=!S.result;
 bar.querySelectorAll('button').forEach(button=>{
  button.setAttribute('aria-pressed',String(time&&button.dataset.mapCondition===condition));
  button.disabled=S.busy||S.pendingDirty;
 });
 summary.hidden=!time;
 if(!time){summary.textContent='';return;}
 const coverage=S.result.coverage_metrics,settings=S.resultRequest;
 const minutes=num(coverage.mean_covered_time_min);
 const text=(S.result.robust?'고정 거점 · ':'')+'도달 '+fmt(coverage.covered_sample_points)+'/'+fmt(coverage.total_sample_points)
  +(minutes===null?'':' · 도달 표본 평균 '+fmt(minutes,1)+'분')+(coverage.unreachable_sample_points?' · 미연결 '+fmt(coverage.unreachable_sample_points):'');
 const threshold=fmt(settings.threshold_min)+'분 기준';
 const detail=condition==='heat'?' · 보행 속도 '+fmt(settings.heat_speed_factor*100)+'%'
  :condition==='ice'?' · 결빙 기준 제외 '+fmt(S.result.data_quality?.excluded_arcs_by_reason?.ice_scenario_rule||0)+'개 방향 구간':'';
 summary.innerHTML=esc(text)+'<span>'+esc(threshold+detail)+'</span>';
}
function changeMapCondition(condition){
 if(S.busy||S.pendingDirty||!Object.hasOwn(CONDITION_NAMES,condition)||
    (S.result?.travel_mode==='time'&&S.resultRequest?.condition===condition))return;
 $('travel-mode').value='time';
 $('condition').value=condition;
 updateClimateControls('condition');
 void analyze();
}
function refreshState(){
 S.collectionDirty=!!S.center&&!canReuseCollection();let current=null;try{current=optimizePayload();}catch{}
 S.conditionDirty=!!S.resultRequest&&!conditionsEqual(current,S.resultRequest);S.pendingDirty=!!S.result&&(S.collectionDirty||S.conditionDirty);
 $('load-status').textContent=S.busy?'계산중':S.pendingDirty?'변경됨':S.result?'완료':'준비';$('result-state').textContent=S.pendingDirty?'변경됨':S.result?.robust?'강건 고정 · '+CONDITION_NAMES[S.resultRequest.condition]:'';
 $('collection-status').textContent=S.collectionDirty&&S.data?'영역 변경':S.data?fmt(S.candidates.length)+' 후보':'';
 $('report-case').disabled=S.busy;
 $('open-record').disabled=S.busy;
 $('record-status').hidden=S.pendingDirty||!S.recordValidation||
  S.recordValidation.runId!==S.result?.analysis_snapshot?.run_id;
 $('record-status').textContent=S.recordValidation?.label||'';
 updateSearchLabel();
 ['open-comparison','open-fixed'].forEach(id=>{$(id).disabled=S.busy||!S.data||S.collectionDirty;});
 $('open-evidence').disabled=!S.result;
 $('open-journey').disabled=!S.data||S.busy||S.collectionDirty;
 renderMapScenarios();
 $('analyze-button').disabled=S.busy||!S.center;$('analyze-button').textContent='분석 실행';$('export-save').disabled=!S.result;$('focus-selection').disabled=!S.selected.length;$('fit-analysis').disabled=!S.data;$('compare-button').disabled=S.busy||!S.data||S.collectionDirty;$('compare-button').textContent=S.busy&&S.busyKind==='compare'?'비교 중':'조건 비교';renderComparison();
 renderEvidence();
 renderJourney();
}
function setPickMode(on){S.pickMode=!!on;$('pick-center').setAttribute('aria-pressed',String(S.pickMode));document.body.classList.toggle('pick-mode',S.pickMode);S.map.getContainer().style.cursor=S.pickMode?'crosshair':'';}
function setPanel(panel){document.querySelectorAll('[data-panel]').forEach(b=>{const active=b.dataset.panel===panel;b.classList.toggle('active',active);b.setAttribute('aria-selected',String(active));});$('analysis-controls').hidden=panel!=='analysis';$('layer-controls').hidden=panel!=='layers';}
function setResultTab(tab){
 document.querySelectorAll('[data-result-tab]').forEach(button=>{
  const active=button.dataset.resultTab===tab;
  button.classList.toggle('active',active);button.setAttribute('aria-selected',String(active));
 });
 const panels={candidates:'candidate-table-wrap',data:'availability-table-wrap',evidence:'evidence-wrap',comparison:'comparison-wrap',fixed:'fixed-comparison-wrap',journey:'journey-wrap'};
 for(const [name,id] of Object.entries(panels))$(id).hidden=tab!==name;
 $('candidate-search').hidden=tab!=='candidates';
 $('fit-results').hidden=tab!=='candidates';
 $('compare-button').hidden=tab==='evidence'||tab==='journey';
 $('selection-totals').hidden=tab==='journey';
 $('open-journey').classList.toggle('active',tab==='journey'&&!$('result-panel').hidden);
 $('open-evidence').classList.toggle('active',tab==='evidence'&&!$('result-panel').hidden);
 $('data-button').classList.toggle('active',tab==='data'&&!$('result-panel').hidden);
 $('open-comparison').classList.toggle('active',tab==='comparison'&&!$('result-panel').hidden);
 $('open-fixed').classList.toggle('active',tab==='fixed'&&!$('result-panel').hidden);
 if(tab==='evidence')renderEvidence();
 else window.SiteEvidence?.clearPreview();
 renderJourney();
}
function fitAnalysis(bounds=analysisBounds()){
 if(!bounds?.isValid())return;
 const legend=$('map-legend'),mapWidth=S.map.getSize().x;
 const reserve=legend.hidden?20:Math.min(legend.offsetWidth+(innerWidth>850?32:14),Math.round(mapWidth*.42));
 const scenarios=$('map-scenarios');
 S.map.fitBounds(bounds,{animate:false,maxZoom:17,paddingTopLeft:[20,scenarios.hidden?24:scenarios.offsetTop+scenarios.offsetHeight+8],paddingBottomRight:[reserve,25]});
}
function updateScopeControls(){
 const regional=!!S.data&&S.areaId!=='dongjak'&&S.analysisMode;
 $('fit-collection').hidden=!regional;
 $('fit-analysis').setAttribute('aria-pressed',String(!!S.data&&S.analysisMode&&S.mapScope==='district'));
 $('fit-collection').setAttribute('aria-pressed',String(regional&&S.mapScope==='collection'));
 $('map').dataset.scope=activeOverview()?.scope||(S.analysisMode&&S.areaId==='dongjak'?'district':'collection');
}
function redrawScope(fit){
 drawData();
 drawSelection();
 updateScopeControls();
 if(fit)fitAnalysis();
}
function setMapScope(scope){
 if(!S.data)return;
 if(S.mapScope===scope||S.areaId==='dongjak'||!S.analysisMode){fitAnalysis();if(S.analysisMode&&scope==='district')loadOverview();return;}
 S.mapScope=scope;
 redrawScope(true);
 if(scope==='district')loadOverview();
}
function loadOverview(){
 if(S.areaId==='dongjak'||S.overviewLoading||S.overview)return;
 const data=S.data,controller=new AbortController();
 S.overviewController=controller;
 S.overviewLoading=true;
 S.overviewUnavailable=false;
 renderLegend();
 S.overviewRequest=(async()=>{
  try{
   const overview=await request('/api/areas/'+encodeURIComponent(S.areaId)+'/overview',{signal:controller.signal});
   if(S.data!==data)return;
   if(!features(overview.layers?.district).length||!Array.isArray(overview.bounds)){S.overviewUnavailable=true;return;}
   const keys=['terrain','social','prices'];
   const unavailable=keys.filter(key=>$('layer-'+key).disabled);
   S.overview=overview;
   if(S.analysisMode&&S.mapScope==='district'){
    redrawScope(true);
    unavailable.forEach(key=>{const layer=$('layer-'+key);if(!layer.disabled)layer.checked=true;});
    applyLayers();renderLegend();
   }
  }catch(error){
   if(error.name!=='AbortError'&&S.data===data)S.overviewUnavailable=true;
  }finally{
   if(S.data===data){S.overviewLoading=false;renderLegend();}
  }
 })();
}
function resizeMap(fit=false){requestAnimationFrame(()=>{S.map.invalidateSize({animate:false,pan:false});if(fit&&S.data)fitAnalysis();});}
function showResults(on,tab=null){$('result-panel').hidden=!on;document.body.classList.toggle('table-open',on);$('results-button').classList.toggle('active',on);$('results-button').setAttribute('aria-expanded',String(on));if(tab)setResultTab(tab);else $('data-button').classList.toggle('active',on&&!$('availability-table-wrap').hidden);if(!on){$('open-evidence').classList.remove('active');$('open-journey').classList.remove('active');window.SiteEvidence?.clearPreview();renderJourney();}resizeMap(true);}
function updateViewButtons(){document.querySelectorAll('[data-view]').forEach(b=>b.classList.toggle('active',b.dataset.view===(S.analysisMode?'analysis':'basemap')));}
function setViewMode(mode,fit=false){
 const previous=S.analysisMode?'analysis':'basemap';
 const previousOverview=activeOverview();
 if(S.data&&S.initialView&&mode!==previous){
  S.viewLayers[previous]=Object.fromEntries(VIEW_LAYER_KEYS.map(key=>[key,$('layer-'+key).checked]));
 }
 S.analysisMode=mode==='analysis';document.body.classList.toggle('analysis-mode',S.analysisMode);
 if(!S.data){$('layer-basemap').checked=true;}
 else if(!S.initialView||mode!==previous){
  const thematic=mode==='analysis';
  const defaults={basemap:mode==='basemap',roads:mode==='basemap',buildings:mode==='basemap',landmarks:mode==='basemap',candidates:false,
   terrain:mode==='analysis'&&features(mapGeometry().terrain).length>0,buffers:mode==='analysis',boundary:true,
   stations:mode==='basemap',social:thematic&&socialLayerAvailable(),prices:thematic&&priceLayerAvailable()};
  for(const key of VIEW_LAYER_KEYS){const input=$('layer-'+key);input.checked=!input.disabled&&!!(S.viewLayers[mode]?.[key]??defaults[key]);}
  S.initialView=true;
 }
 if(S.analysisMode&&canReuseCollection()){S.centerMarker?.remove();S.areaCircle?.remove();}
 updateViewButtons();
 if(S.data&&previousOverview!==activeOverview())redrawScope(fit);
 else{applyLayers();drawLabels();renderLegend();updateScopeControls();if(fit&&S.data)fitAnalysis();}
}
function enterAnalysisMode(){if(!S.data)return;if(!S.initialView)setViewMode('analysis',true);if(S.mapScope==='district')loadOverview();if(canReuseCollection()){const url=new URL(location.href);url.searchParams.set('area',S.areaId);url.searchParams.delete('lat');url.searchParams.delete('lon');history.replaceState(null,'',url);}}
function init(){
 if(!window.L){message('지도 로드 오류');return;}
 if(matchMedia('(max-width:850px)').matches){document.body.classList.add('panel-collapsed');$('panel-toggle').setAttribute('aria-expanded','false');}
 S.map=L.map('map',{zoomControl:false,attributionControl:true,preferCanvas:true,zoomAnimation:false,markerZoomAnimation:false,fadeAnimation:false,minZoom:5,maxZoom:19,zoomSnap:.1,zoomDelta:.5}).fitBounds([[33.1,124.5],[38.8,131.0]],{animate:false,padding:[40,40]});
 S.tiles=L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',{maxZoom:19,attribution:'© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap contributors</a>'}).addTo(S.map);S.map.attributionControl.setPrefix(false);L.control.zoom({position:'bottomright'}).addTo(S.map);L.control.scale({position:'bottomleft',imperial:false,maxWidth:90}).addTo(S.map);
 const panes={'analysis-background':260,themes:270,terrain:280,buffers:300,buildings:330,roads:350,boundary:370,sampling:380,connections:390,facilities:450,labels:500,candidates:600};Object.entries(panes).forEach(([name,z])=>{S.map.createPane(name);S.map.getPane(name).style.zIndex=String(z);});S.map.getPane('labels').style.pointerEvents='none';
 S.map.on('click',e=>{if(S.pickMode){setPickMode(false);chooseCenter(e.latlng.lat,e.latlng.lng,e.latlng.lat.toFixed(5)+', '+e.latlng.lng.toFixed(5),false);}});
 S.map.on('mousemove',e=>$('coordinates').textContent=e.latlng.lng.toFixed(5)+', '+e.latlng.lat.toFixed(5));S.map.on('zoomend',()=>{if(S.data){applyLayers();drawLabels();drawCandidateMarkers();}});
 on('search-form','submit',e=>{e.preventDefault();searchRegions();});on('saved-area','change',()=>{const area=$('saved-area').value;if(area!=='custom')loadCached(area);});on('pick-center','click',()=>setPickMode(!S.pickMode));on('area-radius','change',()=>{drawAreaCircle();refreshState();});on('analyze-button','click',analyze);
 ['hub-count','walk-radius','algorithm','demand-priority',...DEMAND_METRICS.map(key=>'demand-'+key),...CRITERIA.map(k=>'weight-'+k)].forEach(id=>{on(id,'input',refreshState);on(id,'change',refreshState);});
 on('prefer-outside-station','change',refreshState);
 ['selection-strategy','travel-mode','threshold-min','condition','mobility','heat-speed-factor','ice-restriction','ice-slope-threshold','wheelchair-max-slope','transit-mode'].forEach(id=>{const change=()=>{updateClimateControls(id);refreshState();};on(id,'input',change);on(id,'change',change);});
 on('compare-button','click',()=>compareConditions($('fixed-comparison-wrap').hidden?'comparison':'fixed'));
 on('open-comparison','click',()=>openComparison('comparison'));
 on('open-evidence','click',()=>showResults(true,'evidence'));
 on('open-fixed','click',openFixedAnalysis);
 on('report-case','click',loadReportCase);
 on('open-record','click',()=>$('record-file').click());
 on('record-file','change',event=>readAnalysisRecord(event.target));
 on('fixed-comparison-tables','click',event=>{if(event.target.closest('#fixed-comparison-csv'))saveFixedComparison();});
 on('map-legend','click',event=>{
  const classButton=event.target.closest('[data-map-class]');
  if(classButton&&window.MapInspection?.select(classButton.dataset.mapClass)){
   renderLegend();renderCandidates();
   if(S.inspection?.activeKey)showResults(true,'candidates');
   return;
  }
  if(event.target.closest('[data-fit-sampling]'))fitAnalysis(S.layers.analysisBoundary?.getBounds());
  const site=event.target.closest('[data-site-focus]');
  if(site)focusCandidate(site.dataset.siteFocus,true);
 });
 document.querySelectorAll('[data-map-condition]').forEach(button=>button.addEventListener('click',()=>changeMapCondition(button.dataset.mapCondition)));
 document.querySelectorAll('[data-panel]').forEach(b=>b.addEventListener('click',()=>setPanel(b.dataset.panel)));document.querySelectorAll('[data-view]').forEach(b=>b.addEventListener('click',()=>setViewMode(b.dataset.view)));
 on('panel-toggle','click',()=>{const closed=document.body.classList.toggle('panel-collapsed');$('panel-toggle').setAttribute('aria-expanded',String(!closed));$('panel-toggle').setAttribute('aria-label',closed?'조작 패널 열기':'조작 패널 접기');resizeMap(true);});on('panel-close','click',()=>{document.body.classList.add('panel-collapsed');$('panel-toggle').setAttribute('aria-expanded','false');resizeMap(true);});
 on('results-button','click',()=>showResults($('result-panel').hidden,'candidates'));on('data-button','click',()=>showResults(true,'data'));on('close-results','click',()=>showResults(false));on('open-journey','click',()=>showResults(true,'journey'));document.querySelectorAll('[data-result-tab]').forEach(b=>b.addEventListener('click',()=>setResultTab(b.dataset.resultTab)));
 document.querySelectorAll('[id^="layer-"]').forEach(input=>input.addEventListener('change',()=>{applyLayers();drawLabels();renderLegend();}));on('buffer-radius','change',()=>{drawBuffers();applyLayers();renderLegend();});on('candidate-search','input',()=>{S.query=$('candidate-search').value.trim().toLocaleLowerCase();renderCandidates();});
 document.querySelectorAll('th[data-sort]').forEach(th=>{th.tabIndex=0;const sort=()=>{const key=th.dataset.sort;if(key===S.sort.key)S.sort.direction*=-1;else S.sort={key,direction:['selected','score','older','disabled'].includes(key)?-1:1};renderCandidates();};th.addEventListener('click',sort);th.addEventListener('keydown',e=>{if(e.key==='Enter')sort();});});
 on('fit-results','click',fitCandidates);on('fit-analysis','click',()=>setMapScope('district'));on('fit-collection','click',()=>setMapScope('collection'));on('focus-selection','click',()=>{const ps=S.candidates.filter(c=>S.selected.includes(idOf(c))).map(xy).filter(Boolean).map(([x,y])=>[y,x]);if(ps.length===1)S.map.setView(ps[0],16,{animate:false});else if(ps.length)S.map.fitBounds(ps,{animate:false,padding:[70,70],maxZoom:16});});on('export-save','click',()=>exportFile($('export-format').value));
 document.addEventListener('click',e=>{if(!e.target.closest('#search-form'))$('search-results').hidden=true;});document.addEventListener('keydown',e=>{if(e.key==='Escape'){setPickMode(false);$('search-results').hidden=true;}});addEventListener('resize',()=>resizeMap());new ResizeObserver(()=>resizeMap()).observe($('map').parentElement);
 updateClimateControls();refreshState();const url=new URL(location.href),area=url.searchParams.get('area'),lat=num(url.searchParams.get('lat')),lon=num(url.searchParams.get('lon'));if(area)loadCached(area);else if(lat!==null&&lon!==null){setViewMode('basemap');chooseCenter(lat,lon,lat.toFixed(5)+', '+lon.toFixed(5),true);}else loadCached('dongjak');
}
function showSearchResults(results){S.searchResults=results;$('search-results').innerHTML=results.map((r,i)=>'<button type="button" data-search-result="'+i+'">'+esc(r.name||r.display_name)+'</button>').join('');$('search-results').hidden=false;$('search-results').querySelectorAll('[data-search-result]').forEach(button=>button.addEventListener('click',()=>{const r=S.searchResults[Number(button.dataset.searchResult)];chooseCenter(Number(r.lat),Number(r.lon||r.lng),r.name||r.display_name,true,r.bbox||r.bounds);$('region-search').value=r.name||r.display_name;$('search-results').hidden=true;}));}
function chooseCenter(lat,lon,name,pan=true,bbox=null){
 if(!Number.isFinite(lat)||!Number.isFinite(lon))return;++S.centerRevision;setPickMode(false);S.center={lat,lon};S.centerName=name||'';$('saved-area').value='custom';$('region-search').value=S.centerName;$('center-coordinates').textContent=lon.toFixed(6)+', '+lat.toFixed(6);
 S.centerMarker?.remove();S.centerMarker=L.circleMarker([lat,lon],{radius:5,color:'white',weight:2,fillColor:'#b2462f',fillOpacity:1,pane:'candidates',interactive:false}).addTo(S.map);drawAreaCircle();refreshState();
 const url=new URL(location.href);url.searchParams.delete('area');url.searchParams.set('lat',lat.toFixed(6));url.searchParams.set('lon',lon.toFixed(6));history.replaceState(null,'',url);
 if(pan){if(Array.isArray(bbox)&&bbox.length===2&&Array.isArray(bbox[0]))S.map.fitBounds(bbox,{maxZoom:14,animate:false,padding:[55,55]});else S.map.setView([lat,lon],14,{animate:false});}
}
function drawAreaCircle(){S.areaCircle?.remove();S.areaCircle=null;if(!S.center)return;if($('area-radius').value==='loaded'&&sameCenter(S.center,S.collectionRequest))return;S.areaCircle=L.circle([S.center.lat,S.center.lon],{radius:selectedRadius(),color:'#647d91',weight:1,dashArray:'5 4',fill:false,interactive:false,pane:'boundary'}).addTo(S.map);}
function startBusy(kind='analysis'){S.busy=true;S.busyKind=kind;S.start=Date.now();clearInterval(S.clock);refreshState();}
function endBusy(epoch){if(epoch!==S.epoch)return;S.busy=false;clearInterval(S.clock);refreshState();}
function beginRequest(kind='analysis'){const epoch=++S.epoch;S.controller?.abort();S.controller=new AbortController();startBusy(kind);return {epoch,signal:S.controller.signal};}
function adoptData(loaded,target,{cached=false}={}){
 S.overviewController?.abort();
 Object.assign(S,{overview:null,overviewLoading:false,overviewRequest:null,overviewUnavailable:false,mapScope:'district',verification:null,verificationError:'',recordValidation:null});
 window.SiteEvidence?.clearPreview();
 const data=loaded.bootstrap||loaded.data?.bootstrap||loaded.data||loaded;S.areaId=loaded.area_id||data.area_id;S.data=data;S.cache=cached;S.dataName=data.area_name||data.region_name||target?.region_name||loaded.region?.name||S.areaId;S.collectionRequest=clone({...target,area_id:S.areaId});S.availability=normalizeAvailability(loaded.availability||data.availability||{},data);S.candidates=(data.candidates||data.hubs||[]).map(c=>({...c}));S.result=null;S.resultRequest=null;S.resultCollection=null;S.selected=[];S.focus=null;S.criterionAvailability={};S.support=null;S.supportStatus='idle';S.comparison=null;S.comparisonRequest=null;S.comparisonCollection=null;S.initialView=false;S.viewLayers={};S.map.closePopup();configureHubCount();
 $('area-label').textContent=S.areaId==='dongjak'?'동작구':S.dataName;$('region-extent').textContent=samplingDescription()?.detail||'표본 범위 미확보';CRITERIA.forEach(k=>$('effective-'+k).textContent='—');drawData();configureCriteria();renderAvailability();renderCandidates();renderComparison();void loadSupport(S.areaId,S.epoch,S.controller?.signal);
}
async function analyze(){
 if(S.busy)return;if(!S.center){message('중심점 없음');return;}const target=clone(collectionTarget()),conditions=captureConditions(),reuse=canReuseCollection(target),{epoch,signal}=beginRequest();
 try{if(!reuse){const initial=await post('/api/areas/load',target,signal),loaded=await waitJob(initial,epoch,signal);if(epoch!==S.epoch)return;adoptData(loaded,target);}await optimizeArea(epoch,signal,conditions);if(epoch!==S.epoch)return;enterAnalysisMode();}
 catch(error){if(epoch!==S.epoch||error.name==='AbortError')return;message(error.message);}
 finally{endBusy(epoch);}
}
async function loadCached(areaId='dongjak',{record}={}){
 const aliases={seocho:'area_01df0be2f4a3',busan:'area_4c43b50925db',chuncheon:'area_766294b41fbc',daejeon:'area_9c21b603a533'};areaId=aliases[areaId]||areaId;const conditions=captureConditions(),centerRevision=S.centerRevision,{epoch,signal}=beginRequest();setPickMode(false);S.searchController?.abort();++S.searchEpoch;$('search-results').hidden=true;
 try{
  let loaded;
  try{loaded=await request('/api/areas/'+encodeURIComponent(areaId),{signal});}
  catch(error){
   if(error.status!==404||!record?.collection)throw error;
   loaded=await waitJob(await post('/api/areas/load',record.collection,signal),epoch,signal);
  }
  if(epoch!==S.epoch)return;
  const data=loaded.bootstrap||loaded,center=data.project?.center||data.center||data.projectcenter,bounds=data.project?.bounds||data.bounds;
  const loadedCenter=Array.isArray(center)?{lat:Number(center[0]),lon:Number(center[1])}:bounds?{lat:(bounds[0][0]+bounds[1][0])/2,lon:(bounds[0][1]+bounds[1][1])/2}:null;
  const loadedName=areaId==='dongjak'?'동작구':data.area_name||data.region_name||loaded.region?.name||'';if(!loadedCenter)throw new Error('좌표 없음');
  if(centerRevision===S.centerRevision){S.center=loadedCenter;S.centerName=loadedName;$('saved-area').value=[...$('saved-area').options].some(o=>o.value===areaId)?areaId:'custom';$('area-radius').value='loaded';$('region-search').value=S.centerName;$('center-coordinates').textContent=S.center.lon.toFixed(6)+', '+S.center.lat.toFixed(6);S.centerMarker?.remove();S.centerMarker=null;S.areaCircle?.remove();S.areaCircle=null;}
  const target={...loadedCenter,radius_m:num(data.radius_m)??(areaId==='dongjak'?null:1200),region_name:loadedName};
  adoptData(loaded,target,{cached:true});
  if(record)applyRecordedConditions(record.settings);
  await optimizeArea(epoch,signal,record?.settings||conditions,{replay:!!record});
  if(epoch!==S.epoch)return;
  if(record){
   const saved=record.snapshot,current=S.result.analysis_snapshot;
   const label=!saved?.run_id?'기록 조건으로 다시 계산했습니다.'
    :saved.run_id===current?.run_id?'기록과 재현 ID가 일치합니다.'
    :saved.schema_version!==current?.schema_version?'현재 기준으로 다시 계산했습니다. 재현 ID 산정 방식이 다릅니다.'
    :saved.dataset_id!==current?.dataset_id?'현재 자료로 다시 계산했습니다. 자료 버전이 다릅니다.'
    :saved.model_version!==current?.model_version?'현재 모델로 다시 계산했습니다. 모델 버전이 다릅니다.'
    :'현재 조건으로 다시 계산했습니다. 재현 ID가 다릅니다.';
   S.recordValidation={runId:current?.run_id,label};
  }
  enterAnalysisMode();
 }catch(error){if(epoch===S.epoch&&error.name!=='AbortError')message(error.message);}
 finally{endBusy(epoch);}
}
async function loadReportCase(){
 if(S.busy)return;
 const inputs={'hub-count':3,'walk-radius':500,'selection-strategy':'robust','travel-mode':'time',
  'threshold-min':10,'condition':'normal','mobility':'standard','heat-speed-factor':0.8,
  'ice-restriction':'north_facing_steep','ice-slope-threshold':10,'wheelchair-max-slope':'',
  'transit-mode':'combined','weight-demand':40,'weight-access_gap':30,'weight-slope':20,
  'weight-price':10,'weight-vehicle':0,'demand-older':100,'demand-disability':100,'demand-welfare':100,'demand-priority':2};
 Object.entries(inputs).forEach(([id,value])=>{$(id).value=value;});
 $('prefer-outside-station').checked=false;
 updateClimateControls();
 await loadCached('dongjak');
 if(S.areaId==='dongjak'&&S.resultRequest?.selection_strategy==='robust')await compareConditions('fixed');
}
function criteriaEnabled(){const result=S.criterionAvailability;return {demand:result.demand?.available??true,access_gap:result.access_gap?.available??(!!S.availability.stations||!S.data),slope:result.slope?.available??(!!S.availability.terrain||!S.data),price:result.price?.available??(!!S.availability.prices||!S.data),vehicle:result.vehicle?.available??true};}
function configureCriteria(){
 const enabled=criteriaEnabled();
 CRITERIA.forEach(key=>{const input=$('weight-'+key);input.disabled=!enabled[key];input.closest('.weight-row')?.classList.toggle('disabled',!enabled[key]);});
 const demand=S.result?.demand_weight_basis?.source_granularity;
 $('label-demand').textContent=demand==='county'?'시군구 수요':demand==='administrative_dong'?'행정동 수요':demand==='administrative_dong_age'?'행정동 고령 수요':S.availability.social?'수요':'표본 도달';
 const mix=S.result?.demand_weight_basis?.social_weights;
 DEMAND_METRICS.forEach(metric=>{
  const input=$('demand-'+metric),excluded=mix?.excluded?.[metric];
  input.disabled=Boolean(excluded);
  input.title=excluded||'';
  $('applied-'+metric).textContent=mix&&!excluded?fmt(100*mix.effective[metric],1):'—';
 });
 $('demand-priority').disabled=!!S.result&&!S.result.demand_weight_basis?.priority;
 const price=S.result?.price_weight_basis?.source_granularity;
 document.querySelector('label[for="weight-price"]').textContent=price==='legal_dong'?'법정동 가격':price==='county'?'시군구 가격':'주택가격';
}
async function optimizeArea(epoch,signal,conditions=captureConditions(),{replay=false}={}){
 if(!S.candidates.length)throw new Error('후보 0개');
 const payload=replay?{...conditions,area_id:S.areaId}:payloadFrom({...conditions,hub_count:Math.min(conditions.hub_count,S.candidates.length)});
 const result=await post('/api/optimize',payload,signal);
 if(epoch!==S.epoch)return;S.map.closePopup();S.result=result;S.resultRequest=clone(payload);S.resultCollection=clone(S.collectionRequest);S.selected=(result.selected_ids||result.selected?.map(idOf)||[]).map(String);S.criterionAvailability=result.criterion_availability||{};const all=new Map(S.candidates.map(c=>[idOf(c),c]));(result.candidates||[]).forEach(c=>all.set(idOf(c),{...all.get(idOf(c)),...c}));(result.selected||[]).forEach(c=>all.set(idOf(c),{...all.get(idOf(c)),...c}));S.candidates=[...all.values()];configureCriteria();drawSelection();renderCandidates();renderAvailability();renderLegend();const coverage=result.coverage_metrics||{},pct=get(coverage,'sample_coverage_pct','coverage_pct');$('selection-totals').textContent=robustSummary(result,payload)||S.selected.length+'개 · '+fmt(result.objective_score,1)+'점'+(num(pct)!==null?' · '+fmt(pct,1)+'%':'')+(result.travel_mode==='time'?' · '+CONDITION_NAMES[payload.condition]+' '+fmt(payload.threshold_min)+'분'+(num(coverage.mean_covered_time_min)!==null?' · 평균 '+fmt(coverage.mean_covered_time_min,1)+'분':''):'');CRITERIA.forEach(k=>$('effective-'+k).textContent=result.robust?'—':fmt((result.effective_weights||result.weights||{})[k]*100));if(S.supportStatus!=='complete'&&S.supportEpoch!==epoch)void loadSupport(S.areaId,epoch,signal);refreshState();
}
async function pngFile(svg,name){const blob=new Blob([svg],{type:'image/svg+xml;charset=utf-8'}),url=URL.createObjectURL(blob);try{const image=new Image();await new Promise((resolve,reject)=>{image.onload=resolve;image.onerror=()=>reject(new Error('PNG 변환 오류'));image.src=url;});const canvas=document.createElement('canvas');canvas.width=image.naturalWidth;canvas.height=image.naturalHeight;const context=canvas.getContext('2d');context.fillStyle='white';context.fillRect(0,0,canvas.width,canvas.height);context.drawImage(image,0,0);const png=await new Promise(resolve=>canvas.toBlob(resolve,'image/png'));if(!png)throw new Error('PNG 변환 오류');download(png,'image/png',name+'.png');}finally{URL.revokeObjectURL(url);}}
async function exportFile(type){
 if(!S.data||!S.result){message('분석 결과 없음');return;}const name=(S.areaId==='dongjak'?'동작구':S.dataName||'GIS').replace(/[\\/:*?"<>|]/g,'_').slice(0,60);
 if(type==='pdf'){
  if(!$('result-panel').hidden&&!$('journey-wrap').hidden){
   const journey=window.JourneyCompare?.result();
   if(journey)openJourneyReport(journey);
   else message('여정 비교를 먼저 실행하세요.');
  }else openAnalysisReport();
  return;
 }
 const data=S.data;
 if(['svg','png'].includes(type)&&S.analysisMode&&S.mapScope==='district'&&S.overviewLoading)await S.overviewRequest;
 if(S.data!==data||!S.result)return;
 try{
  const verification=currentVerification();
  const record={
   area_id:S.areaId,availability:S.availability,collection_request:clone(S.resultCollection),
   settings:clone(S.resultRequest),analysis_snapshot:S.result.analysis_snapshot,sources:S.data.sources,
   cross_verification:verification?{settings:verification.payload,result:verification.result}:null,
  };
  if(type==='svg')download(mapSVG(),'image/svg+xml;charset=utf-8',name+'.svg');
  else if(type==='png')await pngFile(mapSVG(),name);
  else if(type==='csv'){const p=S.resultRequest||{},rows=[['id','name','selected','lon','lat','slope_deg','station_distance_m','older_pct','disabled_pct','price_manwon_m2','price_n_transactions','covered_sample_points','mean_covered_time_min','score','travel_mode','condition','threshold_min','station_straight_distance_m','station_500m_status'],...S.candidates.map(c=>[idOf(c),candidateName(c),S.selected.includes(idOf(c)),...(xy(c)||['','']),metric(c,'slope_deg'),metric(c,'station_distance_m'),metric(c,'older_rate_pct','elderly_pct'),metric(c,'registered_disability_rate_pct','disabled_pct'),metric(c,'price_per_m2_manwon'),metric(c,'price_n_transactions'),coveredCount(c),metric(c,'mean_covered_time_min'),score(c),p.travel_mode,p.condition,p.threshold_min,c.station_buffer_500m?.distance_m,c.station_buffer_500m?.status])];downloadCsv(rows,name);}
  else if(type==='json')download(JSON.stringify({...record,record_format:'resilience-gis-analysis',record_version:1,area:S.dataName,result:S.result,support_metadata:S.support?.metadata,comparison:S.comparison,comparison_settings:S.comparisonRequest},null,2),'application/json;charset=utf-8',name+'.json');
  else{const all=[],addLayer=(layer,geo)=>features(geo).forEach(f=>all.push({...f,properties:{...f.properties,layer}}));Object.entries(S.data.layers||{}).forEach(([layer,geo])=>addLayer(layer,geo));Object.entries(S.result.analysis_layers||{}).forEach(([layer,geo])=>addLayer(layer,geo));addLayer('selected_connections',S.result.connections);S.candidates.forEach(c=>{const p=xy(c);if(p)all.push({type:'Feature',geometry:{type:'Point',coordinates:p},properties:{...c,layer:'candidates',selected:S.selected.includes(idOf(c))}});});download(JSON.stringify({...fc(all),...record,method:S.result.method,robust:S.result.robust,coverage_metrics:S.result.coverage_metrics},null,2),'application/geo+json;charset=utf-8',name+'.geojson');}
  message('저장',false);
 }
 catch(error){message(error.message);}
}
document.addEventListener('DOMContentLoaded',init);
