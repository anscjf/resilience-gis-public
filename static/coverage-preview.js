(() => {
  'use strict';

  const modes = {
    outage: {title: '거점 운영 중단 가정', origin: '도달 상실 표본', site: '제외 거점', color: '#a64855'},
    expansion: {title: '거점 추가 단계', origin: '새로 도달한 표본', site: '추가 거점', color: '#1b7168'},
  };
  const format = new Intl.NumberFormat('ko-KR');
  const features = data => Array.isArray(data) ? data : data?.type === 'Feature' ? [data] : data?.features || [];
  const validPoint = (lon, lat) => typeof lon === 'number' && typeof lat === 'number'
    && Number.isFinite(lon) && Number.isFinite(lat) && Math.abs(lon) <= 180 && Math.abs(lat) <= 90;
  let preview = null;

  function point(record) {
    const coordinates = record?.geometry?.type === 'Point' ? record.geometry.coordinates
      : [record?.lon ?? record?.lng ?? record?.longitude, record?.lat ?? record?.latitude];
    if (!Array.isArray(coordinates)) return null;
    const [lon, lat] = coordinates;
    return validPoint(lon, lat) ? [lat, lon] : null;
  }

  function idOf(record) {
    const properties = record?.properties || record;
    return String(properties?.id ?? properties?.origin_id ?? properties?.demand_id
      ?? properties?.candidate_id ?? properties?.hub_id ?? record?.id ?? '');
  }

  function resolvedPoints(data, ids) {
    if (ids === null) return [];
    const requested = Array.isArray(ids) ? new Set(ids.map(String)) : null;
    const unique = new Map();
    for (const record of features(data)) {
      const id = idOf(record), latLng = point(record);
      if (!latLng || (requested && !requested.has(id))) continue;
      const key = id || latLng.join(',');
      if (!unique.has(key)) unique.set(key, {id, latLng});
    }
    return [...unique.values()];
  }

  function mapPane(map) {
    const name = 'coverage-preview';
    const pane = map.getPane(name) || map.createPane(name);
    pane.style.zIndex = '620';
    pane.style.pointerEvents = 'none';
    return name;
  }

  function draw() {
    if (!preview) return;
    const {map, layer, pane, origins, sites, current, mode, kind} = preview;
    const diameter = Math.round(Math.max(16, Math.min(30, 24 * 2 ** ((map.getZoom() - 14) / 2.4))));
    layer.clearLayers();
    for (const {latLng} of origins) {
      const overlapsMarker = current.some(site => site.latLng.every((value, i) => Math.abs(value - latLng[i]) < 1e-7));
      window.L.circleMarker(latLng, {pane, interactive: false, radius: overlapsMarker ? diameter / 2 + 3 : 5.5,
        color: overlapsMarker ? mode.color : 'white', weight: overlapsMarker ? 2.4 : 1.6,
        fill: !overlapsMarker, fillColor: mode.color, fillOpacity: .95,
        className: 'coverage-preview-origin'}).addTo(layer);
    }
    for (const {id, latLng} of sites) {
      if (current.some(site => site.id === id)) {
        window.L.circleMarker(latLng, {pane, interactive: false, radius: diameter / 2 + 5,
          color: mode.color, weight: 2.4, fill: false,
          dashArray: kind === 'outage' ? '4 3' : null, className: 'coverage-preview-site'}).addTo(layer);
      } else {
        const badge = document.createElement('span');
        badge.textContent = id.replace(/^hub_/, '');
        const size = Math.max(17, diameter - 2);
        const icon = window.L.divIcon({className: 'coverage-preview-site coverage-preview-badge coverage-preview-' + kind,
          html: badge, iconSize: [size, size], iconAnchor: [size / 2, size / 2]});
        window.L.marker(latLng, {pane, interactive: false, keyboard: false, icon}).addTo(layer);
      }
    }
  }

  function fit() {
    if (!preview) return false;
    const {map, origins, sites} = preview;
    const points = [...origins, ...sites].map(({latLng}) => latLng);
    if (!points.length) return false;
    const area = map.getContainer().parentElement;
    const legend = area.querySelector('.map-legend:not([hidden])');
    const scenarios = area.querySelector('.map-scenarios:not([hidden])');
    const right = legend ? Math.min(legend.offsetWidth + 24, map.getSize().x * .42) : 20;
    const top = scenarios ? scenarios.offsetTop + scenarios.offsetHeight + 16 : 24;
    map.fitBounds(points, {animate: false, maxZoom: 16,
      paddingTopLeft: [24, top], paddingBottomRight: [right, 54]});
    return true;
  }

  function addLabel(parent, className, text) {
    const span = document.createElement('span');
    span.className = className;
    span.textContent = text;
    parent.append(span);
  }

  function addButton(parent, text, title, action) {
    const button = document.createElement('button');
    button.type = 'button';
    button.textContent = text;
    button.setAttribute('aria-label', title);
    button.title = title;
    button.addEventListener('click', action);
    parent.append(button);
  }

  function legend() {
    const {label, kind, mode, state, map, returnFocus} = preview;
    const panel = document.createElement('section');
    panel.className = 'coverage-preview-key coverage-preview-' + kind;
    panel.setAttribute('aria-label', '도달 표본 지도 미리보기');
    const detail = document.createElement('div');
    const title = document.createElement('strong');
    title.textContent = label || mode.title;
    detail.append(title);
    const status = document.createElement('div');
    status.className = 'coverage-preview-status';
    status.setAttribute('role', 'status');
    addLabel(status, 'coverage-preview-origin-key', mode.origin + ' ' + format.format(state.expectedOriginCount) + '곳');
    if (state.shownSiteCount) {
      addLabel(status, 'coverage-preview-site-key', mode.site + ' ' + format.format(state.shownSiteCount) + '곳');
    }
    if (state.shownOriginCount !== state.expectedOriginCount) {
      addLabel(status, 'coverage-preview-unmapped', '표본 위치 ' + format.format(state.shownOriginCount)
        + '/' + format.format(state.expectedOriginCount));
    }
    detail.append(status);
    const actions = document.createElement('div');
    actions.className = 'coverage-preview-actions';
    if (state.shownOriginCount || state.shownSiteCount) addButton(actions, '확대', '표본 위치에 맞춰 지도 확대', fit);
    addButton(actions, '닫기', '표본 지도 미리보기 닫기', () => {
      clear();
      if (typeof returnFocus === 'function') returnFocus();
      else if (returnFocus?.isConnected) returnFocus.focus({preventScroll: true});
    });
    panel.append(detail, actions);
    map.getContainer().parentElement.append(panel);
    return panel;
  }

  function clear() {
    if (!preview) return null;
    const previous = preview;
    preview = null;
    previous.map.off('zoomend', draw);
    previous.layer.remove();
    previous.legend.remove();
    const state = {...previous.state, active: false};
    previous.onChange?.(state);
    return state;
  }

  function show({map, key, kind, label, origins, originIds, expectedOriginCount,
                 candidates, siteIds = [], currentSiteIds = [], fit: autoFit = false,
                 onChange, returnFocus}) {
    if (!map || !key || !Object.hasOwn(modes, kind) || !window.L) return null;
    clear();
    const resolvedOrigins = resolvedPoints(origins, originIds);
    const sites = resolvedPoints(candidates, siteIds);
    const current = resolvedPoints(candidates, currentSiteIds);
    const expected = Number.isInteger(expectedOriginCount) && expectedOriginCount >= 0
      ? expectedOriginCount : Array.isArray(originIds) ? new Set(originIds.map(String)).size : resolvedOrigins.length;
    const state = {key, active: true, shownOriginCount: resolvedOrigins.length,
      expectedOriginCount: expected, shownSiteCount: sites.length};
    const pane = mapPane(map), layer = window.L.layerGroup().addTo(map);
    preview = {map, pane, layer, state, label, kind, mode: modes[kind], origins: resolvedOrigins,
      sites, current, onChange, returnFocus};
    draw();
    map.on('zoomend', draw);
    preview.legend = legend();
    if (autoFit) fit();
    onChange?.(state);
    return state;
  }

  function isActive(key) {
    return preview !== null && (key === undefined || preview.state.key === key);
  }

  function toggle(options) {
    if (!options?.key) return null;
    return isActive(options.key) ? clear() : show(options);
  }

  window.CoveragePreview = {show, toggle, clear, fit, isActive};
})();
