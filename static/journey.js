(() => {
  'use strict';

  const routes = {
    transit: {label: '기존 대중교통', color: '#3b6589', dash: null},
    drt: {label: 'DRT 단독', color: '#96533a', dash: '13 5'},
    hub_drt: {label: 'Hub·DRT 연계', color: '#176d65', dash: '5 4'},
  };
  const transitModes = {combined: '버스·지하철 통합', bus: '버스', rail: '지하철', mixed: '버스·지하철 환승'};
  const busWaitPolicies = {published_headway: '노선 배차간격 적용', fixed: '고정 대기 적용'};
  const busHeadwayPeriods = {weekday_offpeak: '평일 비첨두', weekday_peak: '평일 첨두', holiday: '휴일'};
  const railColor = '#69568e';
  const sequenceOnly = feature => ['stop_sequence', 'station_sequence'].includes(feature.properties?.geometry_basis);
  const conditions = {normal: '평상시', heat: '폭염', ice: '결빙'};
  const mobility = {standard: '일반 보행', slow: '느린 보행', wheelchair: '휠체어 조건'};
  const stages = {
    origin: ['출발', '출발지'], destination: ['도착', '목적지'], hub: ['H', 'Resilience Hub'],
    pickup: ['승', '승차'], dropoff: ['하', '하차'], drop_off: ['하', '하차'],
    board: ['승', '승차'], boarding: ['승', '승차'], alight: ['하', '하차'], alighting: ['하', '하차'],
    transfer: ['환', '환승'], wait: ['대', '대기'], indoor_wait: ['실', '실내 대기'],
    outdoor_wait: ['외', '실외 대기'],
  };
  const modes = {walk: '보행', drt: 'DRT', bus: '버스', rail: '지하철',
    indoor_wait: '실내 대기', outdoor_wait: '실외 대기'};
  const legLabels = {
    walk_to_hub: 'Hub까지 보행', walk_to_pickup: '승차 지점까지 보행', walk_to_destination: '시설까지 보행',
    walk_to_stop: '승차 지점까지 보행', transfer_walk: '환승 보행', station_transfer: '역사 내 환승', walk_from_stop: '시설까지 보행',
  };
  const settingFields = ['heat_speed_factor', 'ice_restriction', 'ice_slope_threshold_deg', 'wheelchair_max_slope_deg'];
  const tripFields = ['origin_id', 'destination_id', 'condition', 'mobility', 'journey_transit_mode',
    'bus_wait_policy', 'bus_headway_period', 'transit_wait_min', 'rail_wait_min', 'regional_bus_speed_kmh', 'drt_wait_min',
    'hub_drt_wait_min', 'drt_speed_kmh', 'hub_open'];
  const measurements = [
    ['total_min', '총 이동'], ['walk_min', '보행'], ['in_vehicle_min', '차내'],
    ['outdoor_wait_min', '실외 대기'], ['indoor_wait_min', '실내 대기'],
  ];
  const format = new Intl.NumberFormat('ko-KR', {minimumFractionDigits: 1, maximumFractionDigits: 1});
  const finite = value => typeof value === 'number' && Number.isFinite(value);
  const esc = value => String(value ?? '').replace(/[&<>"']/g, char => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[char]));
  const time = value => finite(value) ? format.format(value) + '분' : '—';
  const point = item => item?.geometry?.type === 'Point' ? item.geometry.coordinates : [item?.lon, item?.lat];
  const featureList = collection => collection?.type === 'FeatureCollection' ? collection.features || [] : [];
  const options = items => Object.entries(items).map(([value, label]) =>
    '<option value="' + esc(value) + '">' + esc(label) + '</option>').join('');

  let mount, context, state, overlay;
  const node = selector => mount.querySelector(selector);
  const field = name => mount.querySelector('[name="' + name + '"]');

  function initialize() {
    mount.innerHTML = `
      <div class="journey-panel">
        <form class="journey-form">
          <div class="journey-controls">
            <label>출발 표본<select name="origin_id" required></select></label>
            <label>목적 시설<select name="destination_id" required></select></label>
            <label>기후<select name="condition">${options(conditions)}</select></label>
            <label>대중교통 기준<select name="journey_transit_mode">${options(transitModes)}</select></label>
            <button class="journey-run" type="submit">여정 비교</button>
          </div>
          <details class="journey-settings">
            <summary>보행·운영 가정</summary>
            <div class="journey-settings-fields">
              <label>보행 유형<select name="mobility">${options(mobility)}</select></label>
              <label>버스 대기 기준<select name="bus_wait_policy">${options(busWaitPolicies)}</select></label>
              <label title="부산 BIMS에 시간대별 배차가 있는 노선에 적용">부산 배차 시간대<select name="bus_headway_period">${options(busHeadwayPeriods)}</select></label>
              <label title="배차간격이 없는 노선 또는 고정 대기 모드에서 적용">버스 기본 대기(분)<input name="transit_wait_min" type="number" required min="0" max="90" step="0.5" value="7"></label>
              <label>지하철 승차당 대기(분)<input name="rail_wait_min" type="number" required min="0" max="90" step="0.5" value="5"></label>
              <label title="구간 운행시간 자료가 없는 버스에만 적용">미관측 버스 속도(km/h)<input name="regional_bus_speed_kmh" type="number" required min="5" max="60" step="0.5" value="18"></label>
              <label>DRT 단독 대기(분)<input name="drt_wait_min" type="number" required min="0" max="90" step="0.5" value="8"></label>
              <label>Hub·DRT 대기(분)<input name="hub_drt_wait_min" type="number" required min="0" max="90" step="0.5" value="8"></label>
              <label>DRT 평균속도(km/h)<input name="drt_speed_kmh" type="number" required min="5" max="60" step="0.5" value="18"></label>
              <label class="journey-check"><input name="hub_open" type="checkbox" checked>Hub 실내 이용</label>
            </div>
          </details>
        </form>
        <div class="journey-message" role="status" aria-live="polite"></div>
        <div class="journey-output"></div>
      </div>`;
    node('form').addEventListener('submit', compare);
    node('form').addEventListener('change', formChanged);
    mount.addEventListener('click', handleOutputClick);
  }

  function clearMap() {
    if (!overlay) return;
    overlay.layers.remove();
    overlay.legend.remove();
    overlay = null;
  }

  function replaceState(areaId) {
    state?.catalogController?.abort();
    state?.compareController?.abort();
    clearMap();
    state = {areaId, catalog: null, result: null, payloadKey: null, display: 'all', mapVisible: true};
    node('.journey-settings').open = false;
    field('condition').value = context.conditions?.condition in conditions ? context.conditions.condition : 'normal';
    field('mobility').value = context.conditions?.mobility in mobility ? context.conditions.mobility : 'standard';
    field('journey_transit_mode').value = 'combined';
    field('bus_wait_policy').value = 'published_headway';
    field('bus_headway_period').value = 'weekday_offpeak';
    field('transit_wait_min').value = 7;
    field('rail_wait_min').value = 5;
    field('regional_bus_speed_kmh').value = 18;
    field('drt_wait_min').value = 8;
    field('hub_drt_wait_min').value = 8;
    field('drt_speed_kmh').value = 18;
    field('hub_open').checked = true;
    fillOptions();
    paint();
  }

  function pointName(item) {
    return item.name || item.label || item.id;
  }

  function fillOptions() {
    const origin = field('origin_id');
    const destination = field('destination_id');
    const modeSelect = field('journey_transit_mode');
    const availableModes = state.catalog?.available_transit_modes;
    for (const option of modeSelect.options) {
      const mode = option.value;
      const unavailable = Array.isArray(availableModes) && mode !== 'combined'
        && (mode === 'mixed' ? !['bus', 'rail'].every(item => availableModes.includes(item)) : !availableModes.includes(mode));
      option.disabled = unavailable;
      option.textContent = transitModes[mode] + (unavailable ? ' · 자료 부족' : '');
    }
    if (modeSelect.selectedOptions[0]?.disabled) modeSelect.value = 'combined';
    const origins = state.catalog?.origins || [];
    const destinations = state.catalog?.destinations || [];
    origin.innerHTML = origins.map((item, index) => {
      const raw = pointName(item);
      const label = raw && raw !== item.id ? raw : '출발 표본 ' + String(index + 1).padStart(2, '0');
      return '<option value="' + esc(item.id) + '">' + esc(label) + '</option>';
    }).join('');
    const byType = {hospital: [], welfare: [], other: []};
    for (const item of destinations) {
      const type = item.type === 'clinic' ? 'hospital' : Object.hasOwn(byType, item.type) ? item.type : 'other';
      byType[type].push('<option value="' + esc(item.id) + '">' + esc(pointName(item)) + '</option>');
    }
    const destinationGroups = {hospital: '의료시설', welfare: '복지시설', other: '생활시설'};
    destination.innerHTML = Object.keys(byType).filter(type => byType[type].length)
      .map(type => '<optgroup label="' + destinationGroups[type] + '">' + byType[type].join('') + '</optgroup>').join('');
    if (!origin.options.length) origin.innerHTML = '<option value="">출발 표본 없음</option>';
    if (!destination.options.length) destination.innerHTML = '<option value="">목적 시설 없음</option>';
  }

  async function loadCatalog() {
    if (!state.areaId || state.catalog || state.catalogController || state.catalogError || !context.request) return;
    const target = state;
    const controller = new AbortController();
    target.catalogController = controller;
    paint();
    try {
      const catalog = await context.request('/api/journeys/' + encodeURIComponent(target.areaId) + '/options',
        {signal: controller.signal});
      if (state !== target || controller.signal.aborted) return;
      target.catalog = catalog;
      fillOptions();
    } catch (error) {
      if (state === target && !controller.signal.aborted) target.catalogError = error.message;
    } finally {
      if (state === target) {
        target.catalogController = null;
        paint();
      }
    }
  }

  function payload() {
    const trip = {area_id: state.areaId, hub_ids: [...new Set(context.selectedIds || [])].sort()};
    for (const name of tripFields) {
      const input = field(name);
      trip[name] = input.type === 'number' ? input.valueAsNumber : input.type === 'checkbox' ? input.checked : input.value;
    }
    for (const name of settingFields) {
      const value = context.conditions?.[name];
      if (value != null) trip[name] = value;
    }
    return trip;
  }

  function discardComparison() {
    state.compareController?.abort();
    state.compareController = null;
    state.result = null;
    state.payloadKey = null;
    state.error = null;
    clearMap();
  }

  function formChanged() {
    discardComparison();
    paint();
  }

  async function compare(event) {
    event.preventDefault();
    if (!state.catalog || !context.post || !node('form').checkValidity() || state.compareController) return;
    const target = state;
    const request = payload();
    if (!request.origin_id || !request.destination_id) return;
    const requestKey = JSON.stringify(request);
    discardComparison();
    const controller = new AbortController();
    target.compareController = controller;
    target.payloadKey = requestKey;
    paint();
    try {
      const result = await context.post('/api/journeys/compare', request, controller.signal);
      if (state !== target || controller.signal.aborted || target.payloadKey !== requestKey) return;
      target.result = result;
      target.display = 'all';
      target.mapVisible = true;
      if (context.active) drawMap(true);
    } catch (error) {
      if (state === target && !controller.signal.aborted) target.error = error.message;
    } finally {
      if (state === target && target.compareController === controller) {
        target.compareController = null;
        paint();
      }
    }
  }

  function timeDifference(value, baseline) {
    if (!finite(value) || !finite(baseline)) return '';
    const diff = value - baseline;
    const rounded = Math.round(Math.abs(diff) * 10) / 10;
    return rounded ? (diff < 0 ? '−' : '+') + format.format(rounded) + '분' : '동일';
  }

  function delta(value, baseline) {
    const label = timeDifference(value, baseline);
    return label ? '<small class="journey-delta">' + label + '</small>' : '';
  }

  function sourceLabel(source) {
    if (typeof source === 'string') return source;
    return [source?.name || source?.label || source?.title || source?.publisher,
      source?.publisher, source?.reference_date || source?.date || source?.year].filter(Boolean).join(' · ');
  }

  function rideDetails(leg) {
    const details = [time(leg.time_min), leg.timing_label];
    if (leg.mode === 'bus') {
      if (finite(leg.distance_m) && leg.distance_m > 0) details.push(leg.distance_m < 1000 ? Math.round(leg.distance_m) + 'm' : (leg.distance_m / 1000).toFixed(2) + 'km');
      const range = leg.headway_range_min;
      if (Array.isArray(range) && range.length === 2 && range.every(finite) && range[0] !== range[1]) {
        details.push('배차 ' + range.map(value => format.format(value)).join('–') + '분');
      } else if (finite(leg.headway_min)) details.push('배차 ' + time(leg.headway_min));
      if (finite(leg.board_wait_min)) details.push('대기 ' + time(leg.board_wait_min) + (leg.wait_label ? ' · ' + leg.wait_label : ''));
    }
    return details.filter(Boolean).join(' · ');
  }

  function routeSteps(route) {
    const points = featureList(route.stops).map(feature => feature.properties || {})
      .filter(props => props.name && (props.stage !== 'wait' || props.boarding_role));
    const steps = (route.steps || []).map(step => {
      const label = step.exposure === 'indoor' && step.mode === 'walk' ? '역사 내 환승'
        : legLabels[step.stage] || modes[step.mode] || '이동';
      const routeName = step.route_name || step.route_label;
      return '<li><span>' + esc(routeName ? routeName + ' ' + label : label) + '</span><b>'
        + time(step.time_min) + '</b></li>';
    });
    const rides = (route.transit_legs || []).map(leg => '<li><strong>'
      + esc(leg.route_name || modes[leg.mode]) + '</strong><span>' + esc(leg.from) + ' → ' + esc(leg.to) + '</span>'
      + '<small>' + esc(rideDetails(leg)) + '</small></li>');
    const exposed = route.metrics?.outdoor_min;
    const detail = [finite(exposed) ? '실외 보행·대기 ' + time(exposed) : null,
      finite(route.metrics?.transfers) && route.id === 'transit' ? '환승 ' + route.metrics.transfers + '회' : null]
      .filter(Boolean).join(' · ');
    return '<div class="journey-detail"><strong>' + esc(routes[route.id].label) + '</strong>　'
      + esc(detail) + (rides.length ? '<ul class="journey-rides">' + rides.join('') + '</ul>' : '') + (steps.length ? '<ol class="journey-steps">' + steps.join('') + '</ol>' : '')
      + (points.length ? '<div class="journey-stops-list">' + points.map(props => '<span><b>'
        + esc(stages[props.boarding_role || props.stage]?.[1] || modes[props.mode] || '경유') + '</b> ' + esc(props.name)
        + '</span>').join('') + '</div>' : '') + '</div>';
  }

  function resultsMarkup(result) {
    const displayed = new Map((result.routes || []).map(route => [route.id, route]));
    const transit = displayed.get('transit');
    const baseline = transit?.status === 'ok' ? transit.metrics : null;
    const available = [...displayed.values()].filter(route => route.status === 'ok');
    const rows = Object.entries(routes).map(([id, mode]) => {
      const route = displayed.get(id);
      const active = route?.status === 'ok' && state.mapVisible && (state.display === 'all' || state.display === id);
      const head = '<th scope="row"><button type="button" class="journey-route-select" data-journey-mode="' + id
        + '" aria-pressed="' + active + '"' + (route?.status === 'ok' ? '' : ' disabled') + '>'
        + '<span class="journey-swatch journey-' + id + '"></span>' + mode.label + '</button></th>';
      if (route?.status !== 'ok') return '<tr>' + head + '<td class="journey-route-reason" colspan="5">'
        + '<b>' + (route?.status === 'unreachable' ? '경로 없음' : '비교 불가') + '</b>'
        + (route?.reason ? ' · ' + esc(route.reason) : '') + '</td></tr>';
      const cells = measurements.map(([key]) => {
        const compareMetric = id !== 'transit' && (key === 'total_min' || key === 'outdoor_wait_min');
        return '<td class="journey-metric journey-' + key + '"><span>' + time(route.metrics?.[key])
          + '</span>' + (compareMetric ? delta(route.metrics?.[key], baseline?.[key]) : '') + '</td>';
      }).join('');
      return '<tr>' + head + cells + '</tr>';
    }).join('');
    const title = pointName(result.origin || {}) + ' → ' + pointName(result.destination || {});
    const comparison = baseline && available.length > 1 ? '<span>증감은 기존 대중교통 대비</span>' : '';
    const direct = displayed.get('drt');
    const linked = displayed.get('hub_drt');
    const directDifference = direct?.status === 'ok' && linked?.status === 'ok'
      ? '<span><b>DRT 단독 대비 Hub·DRT</b> · 전체 ' + timeDifference(linked.metrics.total_min, direct.metrics.total_min)
        + ' · 실외 대기 ' + timeDifference(linked.metrics.outdoor_wait_min, direct.metrics.outdoor_wait_min) + '</span>' : '';
    const usedTransit = (transit?.transit_legs || []).map(leg => leg.route_name || modes[leg.mode]).filter(Boolean);
    const basis = transitModes[result.settings?.journey_transit_mode || 'combined'];
    const transitBasis = '<span>대중교통 기준 <b>' + esc(basis) + '</b>'
      + (usedTransit.length ? ' · ' + esc(usedTransit.join(' → ')) : '') + '</span>';
    const assumptions = Array.isArray(result.assumptions)
      ? result.assumptions.map(sourceLabel).filter(Boolean) : [];
    const sources = Array.isArray(result.sources) ? result.sources.map(sourceLabel).filter(Boolean) : [];
    const detail = state.mapVisible && state.display !== 'all' && displayed.get(state.display)?.status === 'ok'
      ? routeSteps(displayed.get(state.display)) : '';
    return `<div class="journey-result-bar">
      <div><strong>${esc(title)}</strong><span>${esc(conditions[result.condition] || result.condition)} · ${esc(mobility[result.mobility] || result.mobility)}</span></div>
      <div class="journey-result-actions">
        ${available.length ? '<button type="button" data-journey-mode="all" aria-pressed="' + (state.mapVisible && state.display === 'all') + '">전체 경로</button>' : ''}
        ${context.openReport ? '<button type="button" data-journey-report>여정 PDF</button>' : ''}
      </div>
    </div>
    <div class="journey-table-scroll">
      <table class="journey-table" aria-label="이동시간 및 대기시간 비교">
        <thead><tr><th scope="col">이동 대안</th>${measurements.map(([, label]) => '<th scope="col">' + label + '</th>').join('')}</tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
    <div class="journey-result-note"><span>총 이동 = 보행 + 차내 + 실외·실내 대기</span>${comparison}${transitBasis}${directDifference}</div>
    ${detail}
    ${assumptions.length || sources.length ? '<details class="journey-sources"><summary>산정 가정·자료</summary>'
      + (assumptions.length ? '<ul>' + assumptions.map(line => '<li>' + esc(line) + '</li>').join('') + '</ul>' : '')
      + (sources.length ? '<p>' + esc(sources.join(' · ')) + '</p>' : '') + '</details>' : ''}`;
  }

  function paint() {
    const running = !!state.compareController;
    const ready = !!state.catalog?.origins?.length && !!state.catalog?.destinations?.length;
    for (const name of tripFields) {
      field(name).disabled = running || (['origin_id', 'destination_id'].includes(name) && !ready);
    }
    field('bus_headway_period').disabled = running || field('bus_wait_policy').value === 'fixed';
    const submit = node('.journey-run');
    submit.disabled = running || !ready || !state.areaId;
    submit.textContent = running ? '계산 중' : '여정 비교';
    const selected = context.selectedIds?.length || 0;
    const message = !state.areaId ? '분석 지역을 불러오면 여정을 비교할 수 있습니다.'
      : state.catalogController ? '출발 표본과 목적 시설 불러오는 중'
        : state.catalogError ? '여정 자료를 불러오지 못했습니다. ' + state.catalogError
          : !ready ? '이 분석 범위의 출발 표본 또는 병원·복지시설 자료가 없습니다.'
            : running ? '세 대안의 보행·승하차·차량 이동을 계산 중'
              : state.error || (state.result ? '' : (selected ? '선정 Hub ' + selected + '곳 사용' : 'Hub 연계안은 거점 선정 후 비교 가능'));
    const status = node('.journey-message');
    if (state.statusMessage !== message) {
      status.textContent = message;
      status.hidden = !message;
      state.statusMessage = message;
      if (state.catalogError) {
        status.insertAdjacentHTML('beforeend', ' <button type="button" data-journey-retry>다시 불러오기</button>');
      }
    }
    const output = node('.journey-output');
    const markup = state.result ? resultsMarkup(state.result) : '';
    if (state.outputMarkup !== markup) {
      const focusedMode = output.contains(document.activeElement) && document.activeElement.dataset.journeyMode;
      const open = output.querySelector('.journey-sources')?.open;
      output.innerHTML = markup;
      state.outputMarkup = markup;
      if (open && output.querySelector('.journey-sources')) output.querySelector('.journey-sources').open = true;
      if (focusedMode) output.querySelector('[data-journey-mode="' + focusedMode + '"]')?.focus({preventScroll: true});
    }
  }

  function handleOutputClick(event) {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.hasAttribute('data-journey-retry')) {
      state.catalogError = null;
      void loadCatalog();
      return;
    }
    if (button.hasAttribute('data-journey-report') && state.result) context.openReport?.(state.result);
    if (!button.dataset.journeyMode || !state.result) return;
    state.display = button.dataset.journeyMode;
    state.mapVisible = true;
    drawMap(true);
    paint();
  }

  function pane(map, name, zIndex, pointerEvents) {
    const layer = map.getPane(name) || map.createPane(name);
    layer.style.zIndex = zIndex;
    layer.style.pointerEvents = pointerEvents;
    return name;
  }

  function mapGeometry(route, paneName, halo, compareAll) {
    const mode = routes[route.id];
    return window.L.geoJSON(route.segments, {
      pane: paneName, interactive: false,
      style: feature => {
        const walk = feature.properties?.mode === 'walk';
        const rail = feature.properties?.mode === 'rail';
        const schematic = sequenceOnly(feature);
        return {
          color: halo ? '#fff' : rail ? railColor : mode.color,
          weight: halo ? (walk ? 6 : 9) : walk ? 3 : 5,
          opacity: halo ? .9 : .97,
          dashArray: halo ? null : walk ? '2 6' : schematic ? (rail ? '7 5' : '5 7') : compareAll ? mode.dash : null,
          className: halo ? 'journey-path-halo' : 'journey-path journey-path-' + route.id,
        };
      },
    });
  }

  function coordinates(item) {
    const [lon, lat] = point(item) || [];
    return finite(lon) && finite(lat) && Math.abs(lon) <= 180 && Math.abs(lat) <= 90 ? [lat, lon] : null;
  }

  function addMarker(positions, item, routeId, stage, properties) {
    const latLng = coordinates(item);
    if (!latLng) return;
    const key = latLng.map(value => value.toFixed(6)).join(',');
    const previous = positions.get(key);
    const entry = {routeId, stage, label: properties.name || stages[stage]?.[1] || '경유점', time: properties.time_min};
    if (previous) {
      if (!previous.entries.some(other => other.routeId === routeId && other.stage === stage && other.label === entry.label)) previous.entries.push(entry);
    } else positions.set(key, {latLng, entries: [entry]});
  }

  function addMapStops(layer, paneName, shown, result, bounds) {
    const positions = new Map();
    addMarker(positions, result.origin, null, 'origin', {name: pointName(result.origin || {})});
    addMarker(positions, result.destination, null, 'destination', {name: pointName(result.destination || {})});
    for (const route of shown) {
      for (const stop of featureList(route.stops)) {
        const props = stop.properties || {};
        const stage = props.boarding_role || (props.wait_type === 'indoor' ? 'indoor_wait'
          : props.wait_type === 'outdoor' ? 'outdoor_wait' : props.stage);
        if (props.stage === 'origin' || props.stage === 'destination') continue;
        addMarker(positions, stop, route.id, stage, props);
      }
    }
    for (const {latLng, entries} of positions.values()) {
      const {routeId, stage, label} = entries[0];
      const marker = document.createElement('span');
      marker.textContent = stages[stage]?.[0] || '•';
      const endpoint = stage === 'origin' || stage === 'destination';
      const icon = window.L.divIcon({
        html: marker, className: 'journey-map-pin' + (endpoint ? ' journey-map-end' : '') + (routeId ? ' journey-' + routeId : ''),
        iconSize: endpoint ? [30, 24] : [20, 20], iconAnchor: endpoint ? [15, 12] : [10, 10],
      });
      const tooltip = document.createElement('div');
      tooltip.className = 'journey-stop-tooltip';
      for (const stop of entries) {
        const line = document.createElement('span');
        const labelParts = [routes[stop.routeId]?.label, stages[stop.stage]?.[1], stop.label];
        if (finite(stop.time) && stop.time > 0) labelParts.push(time(stop.time));
        line.textContent = labelParts.filter(Boolean).join(' · ');
        tooltip.append(line);
      }
      window.L.marker(latLng, {pane: paneName, icon, title: label, alt: label, keyboard: true,
        zIndexOffset: endpoint ? 100 : 0}).bindTooltip(tooltip, {direction: 'top', offset: [0, -10]}).addTo(layer);
      bounds.extend(latLng);
    }
  }

  function fitMap() {
    if (!overlay?.bounds.isValid()) return;
    const {map, bounds} = overlay;
    const mapArea = map.getContainer().parentElement;
    const legend = mapArea.querySelector('.map-legend:not([hidden])');
    const scenarios = mapArea.querySelector('.map-scenarios:not([hidden])');
    const right = legend ? Math.min(legend.offsetWidth + 28, Math.round(map.getSize().x * .38)) : 25;
    const top = scenarios ? scenarios.offsetTop + scenarios.offsetHeight + 16 : 25;
    map.fitBounds(bounds, {animate: false, maxZoom: 16, paddingTopLeft: [25, top],
      paddingBottomRight: [right, overlay.legend.offsetHeight + 35]});
  }

  function mapLegend(map, shown, result) {
    const legend = document.createElement('section');
    legend.className = 'journey-map-legend';
    legend.setAttribute('aria-label', '여정 비교 지도 범례');
    const buttons = shown.map(route => {
      const mode = routes[route.id];
      return '<span><i class="journey-swatch journey-' + route.id + '"></i>'
        + mode.label + ' <b>' + time(route.metrics?.total_min) + '</b> / 실외 대기 ' + time(route.metrics?.outdoor_wait_min) + '</span>';
    }).join('');
    const displayed = shown.flatMap(route => featureList(route.segments));
    const schematic = displayed.some(sequenceOnly);
    const hasRail = displayed.some(feature => feature.properties?.mode === 'rail');
    legend.innerHTML = '<div class="journey-map-head"><strong>' + esc(conditions[result.condition] || result.condition)
      + ' · 시설까지 여정</strong><div><button type="button" data-journey-fit>확대</button>'
      + '<button type="button" data-journey-dismiss aria-label="여정 지도 닫기">닫기</button></div></div>'
      + '<div class="journey-map-key">' + buttons + '<span class="journey-walk-key"><i></i>보행</span>'
      + (hasRail ? '<span class="journey-rail-key"><i></i>지하철</span>' : '')
      + (schematic ? '<span class="journey-schematic-key"><i></i>정류소·역 순서 연결선</span>' : '') + '</div>';
    legend.querySelector('[data-journey-fit]').addEventListener('click', fitMap);
    legend.querySelector('[data-journey-dismiss]').addEventListener('click', () => {
      state.mapVisible = false;
      clearMap();
      paint();
      node('[data-journey-mode="' + state.display + '"]')?.focus({preventScroll: true});
    });
    map.getContainer().parentElement.append(legend);
    return legend;
  }

  function drawMap(fit = false) {
    clearMap();
    const map = context.map;
    if (!state.result || !map || !state.mapVisible || !window.L || !context.active) return;
    const shown = (state.result.routes || []).filter(route =>
      Object.hasOwn(routes, route.id) && route.status === 'ok'
      && (state.display === 'all' || state.display === route.id));
    if (!shown.length) return;
    const geometryPane = pane(map, 'journey-lines', '625', 'none');
    const markerPane = pane(map, 'journey-stops', '635', 'auto');
    const layers = window.L.layerGroup().addTo(map);
    const bounds = window.L.latLngBounds();
    for (const route of shown) {
      mapGeometry(route, geometryPane, true, false).addTo(layers);
    }
    for (const route of shown) {
      const geo = mapGeometry(route, geometryPane, false, shown.length > 1).addTo(layers);
      if (geo.getBounds().isValid()) bounds.extend(geo.getBounds());
    }
    addMapStops(layers, markerPane, shown, state.result, bounds);
    const legend = mapLegend(map, shown, state.result);
    overlay = {layers, bounds, legend, map};
    if (fit) requestAnimationFrame(fitMap);
  }

  function render(element, next) {
    if (!element) return;
    const changedMount = mount !== element;
    const changedMap = context?.map !== next.map;
    context = next;
    if (changedMount) {
      mount?.removeEventListener('click', handleOutputClick);
      mount = element;
      initialize();
    }
    if (changedMount || state?.areaId !== next.areaId) replaceState(next.areaId);
    if (state.payloadKey && state.payloadKey !== JSON.stringify(payload())) discardComparison();
    if (!next.active) {
      clearMap();
      return;
    }
    if (state.result && (!overlay || changedMap)) drawMap();
    paint();
    void loadCatalog();
  }

  window.JourneyCompare = {render, clearMap, result: () => state?.result || null};
})();