(() => {
  'use strict';

  const bands = ['낮음', '중간', '높음'];
  const format = new Intl.NumberFormat('ko-KR');
  const escape = text => String(text).replace(/[&<>"']/g,
    character => ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[character]));
  const features = collection => collection?.features || [];
  const keys = new Set();
  const tolerance = 1e-9;
  let activeKey = null;
  let scope = null;
  let indexedGeometry = null;
  let indexedLegacy = false;
  let index = [];
  let classes = new WeakMap();
  let classificationScope = '';

  function classKey(properties) {
    const {social_class: social, price_class: price} = properties;
    return Number.isInteger(social) && social >= 0 && social < 3
      && Number.isInteger(price) && price >= 0 && price < 3 ? social + ':' + price : null;
  }

  function provenance(properties, legacyDongjak) {
    if (['administrative_dong', 'administrative_dong_age'].includes(properties.social_unit)
        && properties.price_unit === 'legal_dong') return 'local';
    if (legacyDongjak && properties.adm_cd && properties.legal_name && !properties.context_only) return 'local';
    if (properties.social_unit === 'county' && properties.price_unit === 'county') return 'county';
    if (properties.context_only && properties.county_code) return 'county';
    return '';
  }

  function polygonIndex(coordinates) {
    const outer = coordinates[0];
    if (!outer || outer.length < 4) return null;
    const bounds = outer.reduce(([west, south, east, north], [lon, lat]) =>
      [Math.min(west, lon), Math.min(south, lat), Math.max(east, lon), Math.max(north, lat)],
    [Infinity, Infinity, -Infinity, -Infinity]);
    return {coordinates, bounds};
  }

  function rebuildIndex(geometry, legacyDongjak) {
    const polygons = features(geometry).flatMap(feature => {
      const shape = feature.geometry;
      if (!shape) return [];
      const coordinates = shape.type === 'Polygon' ? [shape.coordinates]
        : shape.type === 'MultiPolygon' ? shape.coordinates : [];
      const properties = feature.properties || {};
      const classification = classKey(properties);
      return [{feature, parts: coordinates.map(polygonIndex).filter(Boolean), classification,
        provenance: provenance(properties, legacyDongjak)}];
    }).filter(row => row.parts.length);
    const available = new Set(polygons.filter(row => row.classification).map(row => row.provenance));
    classificationScope = available.has('local') ? 'local' : available.has('county') ? 'county' : '';
    keys.clear();
    classes = new WeakMap();
    index = polygons.map(row => {
      const key = classificationScope && row.provenance === classificationScope ? row.classification : null;
      if (key) {
        keys.add(key);
        classes.set(row.feature, key);
      }
      return {parts: row.parts, key};
    });
    indexedGeometry = geometry;
    indexedLegacy = legacyDongjak;
  }

  function inBounds([lon, lat], [west, south, east, north]) {
    return lon >= west - tolerance && lon <= east + tolerance
      && lat >= south - tolerance && lat <= north + tolerance;
  }

  function ringLocation(point, ring) {
    const [lon, lat] = point;
    let inside = false;
    for (let i = 0, previous = ring.length - 1; i < ring.length; previous = i++) {
      const [x, y] = ring[i], [a, b] = ring[previous];
      if (x === a && y === b) continue;
      if (inBounds(point, [Math.min(x, a), Math.min(y, b), Math.max(x, a), Math.max(y, b)])
          && Math.abs((lon - x) * (b - y) - (lat - y) * (a - x))
              <= tolerance * Math.max(Math.abs(a - x), Math.abs(b - y))) return 2;
      if ((y > lat) !== (b > lat) && lon < (a - x) * (lat - y) / (b - y) + x) inside = !inside;
    }
    return inside ? 1 : 0;
  }

  function contains(point, polygon) {
    if (!inBounds(point, polygon.bounds)) return false;
    const [outer, ...holes] = polygon.coordinates;
    return ringLocation(point, outer) !== 0 && !holes.some(hole => ringLocation(point, hole) === 1);
  }

  function matchingClass(point) {
    if (!Array.isArray(point) || !Number.isFinite(point[0]) || !Number.isFinite(point[1])) return null;
    let found;
    for (const row of index) {
      if (!row.parts.some(part => contains(point, part))) continue;
      if (found !== undefined && row.key !== found) return null;
      found = row.key;
    }
    return found ?? null;
  }

  function pointOf(candidate) {
    if (candidate.geometry?.type === 'Point') return candidate.geometry.coordinates;
    return [candidate.lon ?? candidate.lng ?? candidate.longitude, candidate.lat ?? candidate.latitude];
  }

  function currentMatches(candidates, coverage) {
    if (!activeKey) return {matchingIds: null, origins: 0, covered: 0};
    const matchingIds = new Set(candidates
      .filter(candidate => matchingClass(pointOf(candidate)) === activeKey)
      .map(candidate => String(candidate.id ?? candidate.hub_id ?? candidate.candidate_id ?? '')).filter(Boolean));
    const origins = features(coverage).filter(feature => feature.geometry?.type === 'Point'
      && typeof feature.properties?.covered === 'boolean' && matchingClass(feature.geometry.coordinates) === activeKey);
    return {matchingIds, origins: origins.length, covered: origins.filter(feature => feature.properties.covered).length};
  }

  function buttons(palette, socialLabel, priceLabel) {
    return [2, 1, 0].flatMap(social => [0, 1, 2].map(price => {
      const key = social + ':' + price;
      const name = socialLabel + ' ' + bands[social] + ' · ' + priceLabel + ' ' + bands[price];
      const available = keys.has(key);
      return `<button type="button" class="map-class-swatch${key === '2:0' ? ' priority-cell' : ''}"
        data-map-class="${key}" aria-label="${escape(name)}" aria-pressed="${activeKey === key}"
        title="${escape(name + (available ? '' : ' · 해당 구역 없음'))}"
        style="--map-class-color:${palette[social][price]}"${available ? '' : ' disabled'}></button>`;
    })).join('');
  }

  function render({enabled, scope: nextScope, geometry, legacyDongjak = false, palette,
                   socialLabel = '사회지표', priceLabel = '주택가격', candidates = [], selectedIds = [], coverage}) {
    if (nextScope !== scope || !enabled) clear();
    scope = nextScope;
    if (!enabled) return null;
    if (geometry !== indexedGeometry || legacyDongjak !== indexedLegacy) rebuildIndex(geometry, legacyDongjak);
    if (!keys.has(activeKey)) clear();
    const cells = buttons(palette, socialLabel, priceLabel);
    const {matchingIds, origins, covered} = currentMatches(candidates, coverage);
    if (!activeKey) return {cells, summary: '', matchingIds, activeKey};

    const [social, price] = activeKey.split(':').map(Number);
    const activeLabel = '사회지표 ' + bands[social] + ' · 가격 ' + bands[price];
    const selected = selectedIds.filter(id => matchingIds.has(String(id))).length;
    const values = ['후보 ' + format.format(matchingIds.size), '선정 ' + format.format(selected)];
    if (origins) values.push('표본 도달 ' + format.format(covered) + '/' + format.format(origins));
    const attribution = classificationScope === 'local' ? '동별 교차 구역' : '시군구 집계';
    const summary = `<div class="map-inspection-summary"><div>
      <strong>${escape(activeLabel)}</strong>
      <button type="button" data-map-class="" aria-label="지도 등급 필터 해제">해제</button>
    </div><output aria-live="polite">${escape(attribution + ' · ' + values.join(' · '))}</output></div>`;
    return {cells, summary, matchingIds, activeKey, activeLabel};
  }

  function select(key) {
    if (key && !keys.has(key)) return false;
    const next = key && activeKey !== key ? key : null;
    if (next === activeKey) return false;
    activeKey = next;
    return true;
  }

  function clear() {
    activeKey = null;
  }

  function apply(layer, baseStyle) {
    if (!layer) return;
    if (!activeKey) {
      layer.resetStyle();
      return;
    }
    layer.setStyle(feature => {
      const style = baseStyle(feature);
      return classes.get(feature) === activeKey
        ? {...style, stroke: true, color: style.color || '#334c61', weight: style.weight || 1.5, opacity: 1}
        : {...style, fillOpacity: Math.min(style.fillOpacity ?? 1, .18), opacity: .25};
    });
  }

  window.MapInspection = {render, select, clear, apply};
})();
