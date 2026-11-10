(() => {
  'use strict';

  const conditions = {normal: '평상시', heat: '폭염', ice: '결빙'};
  const mobilityNames = {standard: '일반 보행', slow: '저속 보행', wheelchair: '휠체어'};
  const criteria = {demand: '수요 도달', access_gap: '교통 공백', slope: '경사 적합도', price: '가격 적합도', vehicle: '차량 접근'};
  const stationStatus = {inside: '역 500m 안', outside: '역 500m 밖', unknown: '역 500m 판정 미확보'};
  const socialMetrics = {older: '고령', disability: '등록장애', welfare: '기초생활보장'};
  const escape = value => String(value ?? '').replace(/[&<>"']/g, character => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[character]);
  const list = value => Array.isArray(value) ? value : [];
  const number = value => value === null || value === '' || value === undefined || !Number.isFinite(Number(value))
    ? null : Number(value);
  const format = (value, digits = 0, suffix = '') => {
    const n = number(value);
    return n === null ? '—' : n.toLocaleString('ko-KR', {
      minimumFractionDigits: digits, maximumFractionDigits: digits
    }) + suffix;
  };
  const percent = (value, digits = 1) => format(value, digits, '%');
  const weight = value => number(value) === null ? '—' : percent(Number(value) * 100, 0);
  const count = data => number(data?.covered_sample_points) === null
    ? '—' : format(data.covered_sample_points) + ' / ' + format(data.total_sample_points);
  const metric = (candidate, ...keys) => {
    for (const key of keys) {
      const value = candidate?.metrics?.[key] ?? candidate?.raw_values?.[key] ?? candidate?.[key];
      if (number(value) !== null) return Number(value);
    }
    return null;
  };
  const pointId = item => String(item?.id ?? item?.candidate_id ?? '');
  const shortId = id => String(id ?? '').replace(/^hub_/, '');

  function mapMarkup(svg) {
    if (!svg) return '<p class="map-empty">저장할 지도 없음</p>';
    const doc = new DOMParser().parseFromString(svg, 'image/svg+xml');
    const root = doc.documentElement;
    if (root.localName !== 'svg' || root.namespaceURI !== 'http://www.w3.org/2000/svg') {
      return '<p class="map-empty">지도를 읽을 수 없습니다.</p>';
    }
    const tags = new Set(['svg', 'defs', 'clipPath', 'g', 'path', 'rect', 'circle', 'text', 'line', 'polyline', 'polygon']);
    const attributes = new Set([
      'xmlns', 'id', 'width', 'height', 'viewBox', 'x', 'y', 'x1', 'x2', 'y1', 'y2', 'cx', 'cy', 'r', 'd',
      'points', 'fill', 'fill-opacity', 'fill-rule', 'stroke', 'stroke-opacity', 'stroke-width', 'stroke-dasharray',
      'stroke-linecap', 'stroke-linejoin', 'opacity', 'clip-path', 'clip-rule', 'text-anchor', 'font-family',
      'font-size', 'font-weight', 'paint-order', 'textLength', 'lengthAdjust', 'data-map-layer', 'data-map-view'
    ]);
    const sanitize = node => {
      if (node.nodeType !== 1) {
        if (node.nodeType !== 3) node.remove();
        return;
      }
      if (node.namespaceURI !== root.namespaceURI || !tags.has(node.localName)) {
        node.remove();
        return;
      }
      for (const attribute of [...node.attributes]) {
        const localReference = /^url\(#[-\w]+\)$/.test(attribute.value);
        if (!attributes.has(attribute.name) || (/url\s*\(/i.test(attribute.value) && !localReference)) {
          node.removeAttributeNode(attribute);
        }
      }
      [...node.childNodes].forEach(sanitize);
    };
    sanitize(root);
    root.setAttribute('role', 'img');
    root.setAttribute('aria-label', '입지 분석 지도와 선정 거점');
    return new XMLSerializer().serializeToString(root);
  }

  function table(headers, rows, className = '') {
    if (!rows.length) return '';
    return '<table class="report-table ' + className + '"><thead><tr>'
      + headers.map(label => '<th scope="col">' + escape(label) + '</th>').join('')
      + '</tr></thead><tbody>' + rows.join('') + '</tbody></table>';
  }

  function row(cells, emphasized = false) {
    return (emphasized ? '<tr class="emphasis">' : '<tr>')
      + cells.map(value => '<td>' + escape(value) + '</td>').join('') + '</tr>';
  }

  function header(index, label, title, subtitle = '') {
    const tag = index === 1 ? 'h1' : 'h2';
    return `<header class="sheet-header"><span class="section-label">0${index} &nbsp; ${escape(label)}</span>
      <${tag}>${escape(title)}</${tag}>${subtitle ? '<p class="subtitle">' + escape(subtitle) + '</p>' : ''}</header>`;
  }

  function page(index, area, body, count = 3, label = 'Resilience Hub 입지 분석', variant = '') {
    return `<article class="sheet ${variant}">${body}<footer class="sheet-footer"><span>${escape(area)} · ${escape(label)}</span>
      <span>${index} / ${count}</span></footer></article>`;
  }

  function specs(entries) {
    return '<dl class="specs">' + entries.filter(([, value]) => value).map(([label, value]) =>
      `<div><dt>${escape(label)}</dt><dd>${escape(value)}</dd></div>`).join('') + '</dl>';
  }

  function summaries(entries) {
    return '<dl class="metrics">' + entries.map(([label, value]) =>
      `<div class="metric"><dt>${escape(label)}</dt><dd>${escape(value)}</dd></div>`).join('') + '</dl>';
  }

  function siteDetails(candidate, area) {
    const district = candidate.adm_full_name
      || [candidate.county_name || area, candidate.adm_name].filter(Boolean).join(' ');
    const street = candidate.road_address || candidate.street_name || candidate.name || '도로명 미확인';
    const coords = candidate.geometry?.coordinates || [candidate.lon, candidate.lat];
    const location = coords.length >= 2 && coords.slice(0, 2).every(value => number(value) !== null)
      ? [coords[1], coords[0]].map(value => Number(value).toFixed(5)).join(', ') : '';
    return {district, street, location};
  }

  function observation(candidate, key) {
    const local = candidate.neighborhood_context;
    const price = key === 'price', older = key === 'older';
    const [indicator, alias] = price ? ['price_per_m2_manwon', 'price_per_m2']
      : older ? ['older_rate_pct', 'elderly_pct'] : ['registered_disability_rate_pct', 'disabled_pct'];
    const neighborhood = number(price ? local?.price?.price_per_m2_manwon
      : older ? local?.social?.elderly_pct : local?.social?.disability_pct);
    if (neighborhood !== null) return {value: neighborhood, unit: price ? '법정동' : '행정동'};
    const recorded = metric(candidate, indicator, alias);
    if (recorded !== null) return {
      value: recorded, unit: price && candidate.price_granularity === 'county' ? '시·군·구' : ''
    };
    const regional = candidate.regional_context?.indicators?.[indicator];
    const value = !regional?.status || regional.status === 'observed' ? number(regional?.value) : null;
    return {value, unit: value === null ? '' : '시·군·구'};
  }

  function sourceUnit(unit) {
    return ({administrative_dong: '행정동', administrative_dong_age: '행정동 고령 비율',
      legal_dong: '법정동', county: '시·군·구', sample: '출발 표본'})[unit] || '';
  }

  function sourceRecords(payload, result) {
    const catalog = result.station_buffer_preference?.reference?.catalog_source;
    const records = new Map();
    for (const source of [...list(result.analysis_snapshot?.sources), ...list(result.sources),
      ...list(payload.sources), ...(catalog ? [catalog] : [])]) {
      if (!source || typeof source !== 'object') continue;
      const name = source.name || source.title || source.publisher;
      if (!name) continue;
      const key = [name, source.publisher].join('|');
      if (!records.has(key)) records.set(key, {
        name, meta: [source.publisher === name ? null : source.publisher,
          source.year || source.reference_date || source.retrieved, source.scope].filter(Boolean).join(' · ')
      });
    }
    return [...records.values()];
  }

  function constraints(settings, result) {
    const time = (result.travel_mode || settings.travel_mode) === 'time' || !!result.robust;
    const threshold = time ? format(result.method?.reach_threshold ?? settings.threshold_min, 0, '분')
      : format(settings.radius_m ?? result.method?.reach_threshold, 0, 'm');
    const mode = result.robust ? '연중 고정 거점' : '기후조건별 거점 선정';
    const algorithm = result.validation?.verified ? '전수 비교'
      : result.validation?.algorithm === 'greedy_swap' ? '탐욕·교환 탐색'
        : result.validation?.algorithm === 'genetic' ? '유전 탐색' : '조합 탐색';
    return {time, threshold, mode, algorithm};
  }

  function stationNote(result) {
    const station = result.station_buffer_preference;
    if (!station) return '';
    const candidates = station.candidate_counts || {}, selected = station.selected_counts || {};
    return '철도역 500m 밖 우선 · 확인 후보 ' + format(candidates.outside, 0, '곳')
      + ' 중 기준 내 출발 표본과 연결되는 후보 ' + format(station.eligible_candidate_count, 0, '곳')
      + ' · 선정 ' + format(selected.outside, 0, '곳') + ' 밖 / '
      + format(selected.inside, 0, '곳') + ' 안 / ' + format(selected.unknown, 0, '곳') + ' 판정 미확보';
  }

  function evidenceText(result) {
    const robust = result.robust;
    const station = result.station_buffer_preference;
    const comparison = result.selection_evidence ?? robust?.selection_evidence;
    const sentences = [];
    if (station?.used_in_selection) {
      sentences.push('기준 내에 출발 표본과 연결되는 역 500m 밖 거점 수를 우선 비교하였다.');
    }
    if (robust) {
      const worst = list(robust.worst_conditions).map(key => conditions[key] || key).join('·');
      sentences.push((station?.used_in_selection ? '우선 거점 수가 같은 조합에서 ' : '')
        + '평상시·폭염·결빙의 최저 가중 도달률이 높은 고정 조합을 선정하였다.'
        + (worst ? ' 이 조합의 최저 도달 조건은 ' + worst + '이다.' : ''));
    } else {
      sentences.push('출발 표본의 중복 도달을 제거한 조합 도달 범위와 적용 평가 항목의 가중점수로 거점을 선정하였다.');
    }
    if (comparison?.rival) {
      const tests = format(comparison.swaps_checked, 0, '개');
      const swap = '선정 ' + shortId(comparison.removed_candidate_id) + ' → 후보 '
        + shortId(comparison.added_candidate_id);
      const delta = comparison.delta || {};
      const decisions = {
        eligible_outside_count: ['연결 가능한 500m 밖 거점 수', delta.eligible_outside_count, 0, '곳'],
        worst_weighted_coverage_pct: ['최저 가중 도달률', delta.worst_weighted_coverage_pct, 2, '%p'],
        objective_score: ['조합 평가점수', delta.objective_score, 2, '점'],
        covered_sample_points: ['도달 표본', delta.covered_sample_points, 0, '개'],
        mean_covered_cost: ['도달 표본의 평균 보행 비용', delta.mean_covered_cost, 2,
          result.travel_mode === 'time' ? '분' : 'm'],
        candidate_order_tie_break: ['후보 순서'],
        candidate_id_tie_break: ['후보 ID 순서']
      };
      const [name, value, digits, suffix] = decisions[comparison.decision] || [];
      if (name) sentences.push('한 자리 교체 ' + tests + '를 검토하였다. 가장 높은 대안은 '
        + swap + '이며, 판단 기준은 ' + name + (number(value) === null ? '' : ' 차이 '
          + (Number(value) > 0 ? '+' : '') + format(value, digits, suffix)) + '이다.');
    }
    return sentences.join(' ');
  }

  function selectedTable(selected, payload, condition, evidence) {
    const selectedEvidence = list(evidence?.sites || evidence?.selected_sites || evidence?.candidate_evidence);
    const body = selected.map((candidate, index) => {
      const id = pointId(candidate);
      const address = siteDetails(candidate, payload.areaName);
      const station = candidate.station_buffer_500m || {};
      const stationDistance = number(station.distance_m) === null ? '' : format(station.distance_m, 0, 'm');
      const cover = metric(candidate, 'covered_sample_points', 'covered_sample_count');
      const candidateEvidence = selectedEvidence.find(item => String(item.candidate_id ?? item.id) === id);
      const unique = number(candidateEvidence?.unique_covered_sample_points ?? candidateEvidence?.unique_covered_sample_count
        ?? candidate.combination_role?.unique_covered_sample_count);
      const price = observation(candidate, 'price'), older = observation(candidate, 'older');
      const disability = observation(candidate, 'disabled');
      const descriptors = [
        unique !== null && '단독 추가 연결 ' + format(unique, 0, '개'),
        number(metric(candidate, 'slope_deg')) !== null && '경사 ' + format(metric(candidate, 'slope_deg'), 1, '°'),
        price.value !== null && (price.unit ? price.unit + ' ' : '') + '가격 ' + format(price.value, 0, '만원/㎡')
      ].filter(Boolean);
      const socialUnit = older.unit && older.unit === disability.unit ? older.unit + ' ' : '';
      const social = [
        older.value !== null && (older.unit && !socialUnit ? older.unit + ' ' : '') + '고령 ' + percent(older.value),
        disability.value !== null && (disability.unit && !socialUnit ? disability.unit + ' ' : '') + '장애 ' + percent(disability.value)
      ].filter(Boolean).join(' · ');
      const label = payload.result.robust && /^hub_\d{1,3}$/.test(id) ? shortId(id) : String(index + 1);
      return `<tr><td>${escape(label)}</td><td><b>${escape(address.street)}</b>
        <small>${escape(address.district)}${address.location ? '<br>' + escape(address.location) : ''}</small></td>
        <td>${escape(stationStatus[station.status] || '—')}<small>${escape(stationDistance)}</small></td>
        <td>${escape(format(cover, 0, '개'))}</td>
        <td>${escape(descriptors.join(' · ') || '—')}${social ? '<small>' + escape(socialUnit + social) + '</small>' : ''}</td></tr>`;
    });
    return table(['지도', '위치', '역 직선거리', condition + ' 도달', '관측 및 기여'], body, 'site-table');
  }

  function weightsBlock(result, settings) {
    const availability = result.criterion_availability || {};
    const used = result.effective_weights || result.weights || {};
    const requested = result.requested_weights || settings.weights || {};
    const excluded = result.excluded_criteria || {};
    const score = result.component_scores || {};
    const criteriaRows = Object.entries(criteria).map(([key, label]) => {
      const reason = excluded[key] || availability[key]?.reason;
      return row([label, weight(requested[key]), weight(used[key]),
        reason || (number(score[key]) !== null && number(used[key]) > 0 ? '항목 ' + format(score[key], 1, '점') : '—')]);
    });
    const basis = result.demand_weight_basis || result.method?.demand_weight_basis || {};
    const mix = basis.social_weights;
    const mixDetails = Object.entries(mix?.effective || {}).map(([key, value]) =>
      (socialMetrics[key] || key) + ' ' + weight(value)).join(' · ');
    const priority = basis.priority;
    const details = [
      mixDetails && ['수요 구성', mixDetails + (sourceUnit(basis.source_granularity)
        ? ' · ' + sourceUnit(basis.source_granularity) : '')],
      priority && ['우선 표본', '고사회지표·저가격 관측 표본 ' + format(priority.qualifying_origin_count, 0, '개')
        + ' · 가중 적용 ' + format(priority.weighted_origin_count, 0, '개')
        + ' · ' + format(priority.multiplier, 1, '배')],
      result.price_weight_basis?.source_granularity
        && ['가격 단위', sourceUnit(result.price_weight_basis.source_granularity) || '자료의 집계 단위 적용']
    ].filter(Boolean);
    return '<section class="block"><h3>평가 비중과 수요 구성</h3>'
      + (result.robust ? '<p class="fine note">고정 조합의 목적값은 세 기후조건 중 최저 수요가중 도달률이다.</p>' : '')
      + table(['항목', '입력', '적용', '항목 점수 / 제외 사유'], criteriaRows, 'mix-table')
      + (details.length ? specs(details) : '') + '</section>';
  }

  function matchesComparison(comparisonSettings, settings, collection, comparedCollection) {
    if (!comparisonSettings) return true;
    const fields = ['area_id', 'hub_count', 'threshold_min', 'mobility', 'heat_speed_factor',
      'ice_speed_factor', 'slow_speed_factor', 'wheelchair_speed_mps',
      'ice_restriction', 'ice_slope_threshold_deg', 'wheelchair_max_slope_deg', 'transit_mode',
      'prefer_outside_station_500m', 'older_demand_weight', 'disability_demand_weight',
      'welfare_demand_weight', 'priority_demand_multiplier'];
    const defaults = {ice_speed_factor: 1, slow_speed_factor: .6, wheelchair_speed_mps: .85};
    if (fields.some(key => (comparisonSettings[key] ?? defaults[key]) !== (settings[key] ?? defaults[key]))) return false;
    if (Object.keys(criteria).some(key => Math.abs((Number(comparisonSettings.weights?.[key]) || 0)
      - (Number(settings.weights?.[key]) || 0)) > 1e-6)) return false;
    return !collection || !comparedCollection || ['lat', 'lon', 'radius_m'].every(key =>
      Math.abs((Number(collection[key]) || 0) - (Number(comparedCollection[key]) || 0)) <= 1e-6);
  }

  function crossTable(comparison, result, settings) {
    const fixed = comparison?.fixed_site_comparison;
    const cross = comparison?.cross_comparison;
    const rows = list(cross?.rows).length ? cross.rows : list(fixed?.rows).length ? fixed.rows
      : result.robust?.scenarios ? [{...result.robust, id: 'robust', name: '강건 고정'}] : [];
    if (!rows.length) return '';
    const keys = Object.keys(conditions);
    const decision = rows.map(entry => {
      const title = entry.name || conditions[entry.condition || entry.id] || '선정 조합';
      const ids = list(entry.selected_ids).map(shortId).join(' · ') || '—';
      const cells = keys.map(key => count(entry.scenarios?.[key]));
      return row([title, ids, ...cells, percent(entry.worst_weighted_coverage_pct, 2)], entry.id === 'robust');
    });
    const threshold = cross?.threshold_min ?? fixed?.threshold_min ?? result.robust?.threshold_min ?? settings.threshold_min;
    const note = '각 조합의 위치를 고정하고 평상시·폭염·결빙에서 동일한 ' + format(threshold, 0, '분')
      + ' 도달 기준을 적용하였다. 기후별 열은 도달 표본 / 전체 표본이다.';
    const audits = rows.map(entry => entry.selection_audit).filter(audit => typeof audit?.matches === 'boolean');
    const auditNote = audits.length
      ? '도달 수·목적값 재계산 · ' + format(audits.filter(audit => audit.matches).length) + ' / '
        + format(audits.length, 0, '개 조합') + ' 일치' : '';
    const normal = rows.find(entry => ['normal', 'normal_fixed'].includes(entry.id));
    const robust = rows.find(entry => entry.id === 'robust');
    const gain = number(fixed?.gain_vs_normal_pp) ?? (
      number(normal?.worst_weighted_coverage_pct) !== null && number(robust?.worst_weighted_coverage_pct) !== null
        ? Number(robust.worst_weighted_coverage_pct) - Number(normal.worst_weighted_coverage_pct) : null);
    return '<section class="block"><h3>조합 고정 후 기후조건별 도달 범위</h3>'
      + table(['선정 방식', '후보 ID', ...Object.values(conditions), '최저 가중 도달률'], decision, 'matrix-table')
      + '<p class="fine note">' + escape(note) + '</p>'
      + (auditNote ? '<p class="fine note">' + escape(auditNote) + '</p>' : '')
      + (gain !== null ? '<p class="fine note">강건 고정과 평상시 고정의 최저 가중 도달률 차이 '
        + escape((gain >= 0 ? '+' : '') + format(gain, 2, '%p')) + '</p>' : '') + '</section>';
  }

  function sensitivityTable(comparison) {
    const rows = list(comparison?.sensitivity).map(item => row([
      item.name, list(item.selected_ids).map(shortId).join(' · '),
      format(Array.isArray(item.changed_hubs) ? item.changed_hubs.length : item.changed_hubs),
      count(item), percent(item.coverage_pct)
    ]));
    return rows.length ? '<section class="block"><h3>가중치 변화에 따른 선정 위치</h3>'
      + table(['가중치 설정', '후보 ID', '교체 거점', '도달 표본', '도달률'], rows) + '</section>' : '';
  }

  function render(payload, stylesheet) {
    const result = payload.result || {};
    const settings = payload.settings || {};
    const area = payload.areaName || '선택 지역';
    const title = payload.title || 'Resilience Hub 입지 분석';
    const selected = list(result.selected);
    const lookup = new Map([...list(payload.candidates), ...selected].map(candidate => [pointId(candidate), candidate]));
    const selectedSites = list(result.selected_ids).length
      ? result.selected_ids.map(id => lookup.get(String(id))).filter(Boolean) : selected;
    const coverage = result.coverage_metrics || {};
    const validation = result.validation || {};
    const condition = conditions[settings.condition] || '평상시';
    const mapCondition = conditions[payload.mapCondition] || condition;
    const measure = constraints(settings, result);
    const reach = coverage.total_sample_points != null ? count(coverage) + '개' : '—';
    const totalCandidates = list(result.candidates).length || lookup.size;
    const comparison = matchesComparison(payload.comparisonSettings, settings, payload.collection, payload.comparisonCollection)
      ? payload.comparison : null;
    const checked = number(validation.combinations_checked), total = number(validation.combinations_total);
    const comparisons = checked === null ? measure.algorithm : measure.algorithm + ' · '
      + (total !== null && total !== checked ? format(checked) + ' / ' + format(total) : format(checked)) + '개 조합';
    const mapScope = payload.mapScope === 'collection' ? '표본 범위' : payload.mapScope === 'district' ? '지역 전반' : '기본 지도';
    const source = sourceRecords(payload, result);
    const pointEvidence = result.selection_evidence || result.robust?.selection_evidence
      || comparison?.fixed_site_comparison?.selection_evidence;

    const runId=result.analysis_snapshot?.run_id;
    const overview = header(1, '분석 현황', title, area + ' · ' + measure.mode)
      + summaries([
        ['후보 중 선정', format(selectedSites.length) + ' / ' + format(totalCandidates) + '곳'],
        [condition + ' 도달 표본', reach],
        result.robust ? ['최저 가중 도달률', percent(result.robust.worst_weighted_coverage_pct, 2)]
          : [condition + ' 표본 도달률', percent(coverage.sample_coverage_pct)]
      ])
      + specs([
        ['도달 기준', (measure.time ? '보행시간 ' : '보행망 거리 ') + measure.threshold],
        ['이용 조건', condition + ' · ' + (mobilityNames[settings.mobility] || '일반 보행')],
        ['표본 범위', payload.sampling ? payload.sampling.detail
          : number(payload.collection?.radius_m) !== null ? '반경 ' + format(payload.collection.radius_m, 0, 'm') : '저장된 연구 범위'],
        ['계산 방식', comparisons],
        ['교통시설', settings.transit_mode === 'combined' ? '철도역·버스정류소' : '철도역'],
        ['평균 도달', number(coverage.mean_covered_time_min) !== null
          ? format(coverage.mean_covered_time_min, 1, '분')
          : number(coverage.mean_covered_network_distance_m) !== null
            ? format(coverage.mean_covered_network_distance_m, 0, 'm') : '—'],
        ...(runId?[['재현 ID',runId.slice(0,16)]]:[])
      ])
      + '<figure class="map-figure"><div class="map-frame">' + mapMarkup(payload.mapSvg)
      + '</div><figcaption class="fine">그림 1. ' + escape([area, mapScope, mapCondition + ' 분석도와 선정 위치']
        .filter(Boolean).join(' · ')) + '</figcaption></figure>';

    const rationale = header(2, '선정 근거', '거점별 입지와 평가 기준', area + ' · ' + measure.threshold + ' 도달 기준')
      + '<p class="lede">' + escape(evidenceText(result)) + '</p>'
      + (stationNote(result) ? '<p class="fine note">' + escape(stationNote(result)) + '</p>' : '')
      + '<section class="block"><h3>선정 거점과 관측값</h3>'
      + selectedTable(selectedSites, {...payload, result}, condition, pointEvidence)
      + '<p class="fine note">거점별 도달은 각 위치를 단독으로 검토한 표본 수다. 선정 위치는 유휴공간 현장 조사 대상이다.</p></section>'
      + weightsBlock(result, settings);

    const test = crossTable(comparison, result, settings);
    const sources = source.length ? '<section class="block"><h3>자료 출처</h3><ul class="source-list">'
      + source.map(item => '<li><b>' + escape(item.name) + '</b>'
        + (item.meta ? '<span>' + escape(item.meta) + '</span>' : '') + '</li>').join('')
      + '</ul></section>' : '';
    const climate = [
      measure.time && number(settings.heat_speed_factor) !== null
        && ['폭염', '보행 속도 ' + percent(Number(settings.heat_speed_factor) * 100, 0)],
      measure.time && settings.ice_restriction && ['결빙', settings.ice_restriction === 'none'
        ? '별도 경사 제외 없음' : (settings.ice_restriction === 'north_facing_steep' ? '북향 ' : '')
          + format(settings.ice_slope_threshold_deg, 0, '°') + ' 이상 구간 제외'],
      number(settings.wheelchair_max_slope_deg) !== null && settings.mobility === 'wheelchair'
        && ['휠체어', '최대 경사 ' + format(settings.wheelchair_max_slope_deg, 1, '°')],
      result.station_buffer_preference?.reference?.coverage_scope
        && ['역 수집 범위', result.station_buffer_preference.reference.coverage_scope]
    ].filter(Boolean);
    const comparisonAvailable = list(comparison?.cross_comparison?.rows).length > 0
      || list(comparison?.fixed_site_comparison?.rows).length > 0;
    const outage = comparison?.cross_comparison?.outage;
    const event = outage?.portfolios?.find(portfolio=>portfolio.roles.includes('robust'))?.worst_event;
    const outageNote = event ? '<p class="fine note"><b>거점 운영 중단 검토</b> · '
      + escape(conditions[event.condition]+'에 '+shortId(event.candidate_id)+'번 중단 시 '
        + format(event.retained_covered_sample_points,0,'곳')+' 도달 · 가중 도달률 '
        + percent(event.retained_weighted_coverage_pct,2))+'</p>' : '';
    const expansion = comparison?.cross_comparison?.expansion?.portfolios?.find(portfolio=>portfolio.roles.includes('robust'));
    const next = expansion?.alternatives?.[0];
    const expansionNote = next ? '<p class="fine note"><b>거점 한 곳 추가</b> · '
      + escape('강건안 유지 · 후보 '+shortId(next.added_candidate_id)+' 추가 · 최저 가중 도달률 '
        + percent(expansion.baseline.worst_weighted_coverage_pct,2)+' → '+percent(next.worst_weighted_coverage_pct,2))
      + '</p>' : '';
    const audit = header(3, '조건 비교와 자료', '기후조건별 결과 확인',
      area + (comparisonAvailable ? '' : ' · 현재 선정 결과'))
      + (test || '<p class="lede">' + escape(condition + ' 결과 · 도달 표본 ' + reach
        + ' · 도달률 ' + percent(coverage.sample_coverage_pct)) + '</p>')
      + (!comparisonAvailable ? '<p class="fine note">다른 선정 조합과의 교차 비교 자료 미확보</p>' : '')
      + outageNote + expansionNote + sensitivityTable(comparison)
      + (climate.length ? '<section class="block"><h3>시나리오 적용 조건</h3>' + specs(climate) + '</section>' : '')
      + sources;

    return documentMarkup(title, area, stylesheet, page(1, area, overview) + page(2, area, rationale) + page(3, area, audit));
  }

  const journeyNames = {transit: '기존 대중교통', drt: 'DRT 단독', hub_drt: 'Hub·DRT 연계'};
  const transitChoices = {combined: '버스·지하철 통합', bus: '버스', rail: '지하철', mixed: '버스·지하철 환승'};
  const busHeadwayPeriods = {weekday_offpeak: '평일 비첨두', weekday_peak: '평일 첨두', holiday: '휴일'};
  const transitVehicleNames = {bus: '버스', rail: '지하철'};
  const schematicJourneyLine = props => props.schematic || ['stop_sequence', 'station_sequence'].includes(props.geometry_basis);
  const journeyColors = {transit: '#3b6589', drt: '#96533a', hub_drt: '#176d65'};
  const journeyPoint = point => Array.isArray(point) && point.length >= 2
    && Number.isFinite(point[0]) && Number.isFinite(point[1]);
  const journeyFeatures = value => list(value?.features);
  const journeyLines = value => journeyFeatures(value).flatMap(({geometry, properties}) => {
    const coordinates = geometry?.type === 'LineString' ? [geometry.coordinates]
      : geometry?.type === 'MultiLineString' ? geometry.coordinates : [];
    return list(coordinates).map(points => ({points: list(points).filter(journeyPoint), properties: properties || {}}))
      .filter(line => line.points.length > 1);
  });

  function journeyMaps(result, roadLayer) {
    const start = [result.origin?.lon, result.origin?.lat], finish = [result.destination?.lon, result.destination?.lat];
    const routes = list(result.routes);
    const lines = routes.map(route => journeyLines(route.segments));
    const stops = routes.map(route => journeyFeatures(route.stops).filter(feature =>
      feature.geometry?.type === 'Point' && journeyPoint(feature.geometry.coordinates)));
    const points = [start, finish, ...lines.flatMap(items => items.flatMap(item => item.points)),
      ...stops.flatMap(items => items.map(item => item.geometry.coordinates))].filter(journeyPoint);
    if (!points.length) return '';
    let west = Infinity, east = -Infinity, south = Infinity, north = -Infinity;
    for (const [lon, lat] of points) {
      west = Math.min(west, lon); east = Math.max(east, lon);
      south = Math.min(south, lat); north = Math.max(north, lat);
    }
    const lon = (west + east) / 2, lat = (south + north) / 2;
    const cosLat = Math.cos(lat * Math.PI / 180);
    const scale = Math.min(190 / Math.max((east - west) * cosLat, .00065), 114 / Math.max(north - south, .00065));
    const project = ([x, y]) => [(110 + (x - lon) * cosLat * scale).toFixed(1), (76 - (y - lat) * scale).toFixed(1)];
    const path = points => points.map((point, index) => (index ? 'L' : 'M') + project(point).join(' ')).join('');
    const plotPadding = 18 / scale;
    const background = journeyLines(roadLayer).filter(line => line.points.some(([x, y]) =>
      x >= west - plotPadding / cosLat && x <= east + plotPadding / cosLat
      && y >= south - plotPadding && y <= north + plotPadding)).slice(0, 850)
      .map(line => path(line.points)).join('');
    const pin = (point, label, color) => {
      if (!journeyPoint(point)) return '';
      const [x, y] = project(point);
      return '<circle cx="' + x + '" cy="' + y + '" r="' + (label ? 6.2 : 3.2) + '" fill="' + color
        + '" stroke="#fff" stroke-width="1.3"/>' + (label
          ? '<text x="' + x + '" y="' + y + '" dy="2.5" text-anchor="middle" fill="#fff" font-size="7.5" font-weight="700">' + label + '</text>'
          : '');
    };
    const scaleM = [2000, 1000, 500, 200, 100, 50, 25].find(m => m * scale / 111195 <= 43);
    const scalePx = scaleM ? (scaleM * scale / 111195).toFixed(2) : null;
    const scaleBar = scalePx
      ? '<path d="M10 151h' + scalePx + '" stroke="#465762" stroke-width="1.6"/>'
        + '<text x="10" y="146" fill="#465762" font-size="7">' + scaleM + ' m</text>' : '';
    const maps = routes.map((route, index) => {
      const segments = lines[index].map(line => {
        const {mode} = line.properties;
        const indicative = schematicJourneyLine(line.properties);
        const color = mode === 'walk' ? '#526775' : mode === 'rail' ? '#69568e' : journeyColors[route.id] || '#526775';
        const dash = mode === 'walk' ? '3 2.5' : indicative ? '6 3' : '';
        return '<path d="' + path(line.points) + '" stroke="' + color
          + '" stroke-width="' + (mode === 'walk' ? '2.4' : '3.6') + '"' + (dash ? ' stroke-dasharray="' + dash + '"' : '') + '/>';
      }).join('');
      const roleOf = stop => stop.properties?.boarding_role || stop.properties?.role || stop.properties?.stage;
      const transfer = stops[index].filter(stop => ['pickup', 'dropoff', 'hub', 'board', 'alight', 'transfer']
        .includes(roleOf(stop))).sort((a,b) => Number(roleOf(a) === 'hub') - Number(roleOf(b) === 'hub')).map(stop => {
          const role = roleOf(stop);
          return pin(stop.geometry.coordinates, role === 'hub' ? 'H' : '', '#526775');
        }).join('');
      return '<figure><figcaption>' + escape(journeyNames[route.id] || route.id) + (route.status === 'ok' ? '' : '<small>경로 미확보</small>') + '</figcaption>'
        + '<svg class="journey-report-map" viewBox="0 0 220 162" role="img" aria-label="' + escape(journeyNames[route.id]) + ' 경로">'
        + '<rect width="220" height="162" fill="#f5f7f8"/><g fill="none" stroke-linecap="round" stroke-linejoin="round">'
        + (background ? '<path d="' + background + '" stroke="#d6dde0" stroke-width=".7"/>' : '')
        + segments + '</g>' + transfer + pin(start, 'S', '#354956') + pin(finish, 'D', '#354956') + scaleBar
        + '</svg></figure>';
    }).join('');
    const schematic = lines.some(items => items.some(item => schematicJourneyLine(item.properties)));
    const rail = lines.some(items => items.some(item => item.properties.mode === 'rail'));
    return '<section class="block"><h3>대안별 이동 경로</h3><div class="journey-report-maps">' + maps + '</div>'
      + '<div class="journey-report-key"><span>S 출발</span><span>D 도착</span><span>H Resilience Hub</span><span>● 승하차</span>'
      + '<span><i class="journey-walk"></i>보행</span><span><i class="journey-transit"></i>버스</span>'
      + (rail ? '<span><i class="journey-rail"></i>지하철</span>' : '')
      + '<span><i class="journey-drt"></i>DRT 단독</span><span><i class="journey-hub"></i>Hub 연계</span></div>'
      + (schematic ? '<p class="fine">대중교통 점선은 정류소 또는 역 순서를 연결한 선입니다.</p>' : '')
      + '</section>';
  }

  function journeySources(records) {
    const bimsTopics = {
      busan_bims_route_stops: '정류소', busan_bims_route_shapes: '운행선형',
      busan_bims_route_headways: '배차', busan_bims_stop_first_last: '첫·막차 시각',
    };
    const bims = records.filter(source => Object.hasOwn(bimsTopics, source?.id));
    if (bims.length < 2) return records;
    const primary = bims.find(source => source.id === 'busan_bims_route_shapes') || bims[0];
    const grouped = {...primary, name: '부산 BIMS ' + bims.map(source => bimsTopics[source.id]).join('·')};
    return records.flatMap(source => source === bims[0] ? [grouped] : bims.includes(source) ? [] : [source]);
  }

  function renderJourney({result, areaName, roads}, stylesheet) {
    const area = areaName || result.area_id;
    const settings = result.settings || {};
    const pointLabel = item => item?.name || item?.label || item?.id || '—';
    const title = '생활인프라 여정 비교';
    const routes = list(result.routes);
    const transit = routes.find(route => route.id === 'transit');
    const base = transit?.status === 'ok' ? transit.metrics : null;
    const legs = list(transit?.transit_legs);
    const usedRail = legs.some(leg => leg.mode === 'rail');
    const modeledBus = legs.some(leg => leg.mode === 'bus' && leg.timing_basis === 'segment_distance_model');
    const criterion = transitChoices[settings.journey_transit_mode || 'combined'];
    const fixedBusWait = settings.bus_wait_policy === 'fixed';
    const usesBus = legs.some(leg => leg.mode === 'bus');
    const usesFixedBusWait = legs.some(leg => leg.mode === 'bus' && leg.wait_basis !== 'published_headway_half');
    const busanBoarding = legs.find(leg => leg.city === 'busan' && leg.wait_basis === 'published_headway_half' && leg.headway_period);
    const appliedBusanPeriod = busHeadwayPeriods[busanBoarding?.headway_period];
    const lines = legs.map(leg => {
      const name = leg.route_name || transitVehicleNames[leg.mode] || '대중교통';
      const from = leg.from || '—', to = leg.to || '—';
      const detail = [format(leg.time_min, 1, '분'), leg.timing_label];
      if (leg.mode === 'bus') {
        if (number(leg.distance_m) > 0) detail.push(leg.distance_m < 1000 ? format(leg.distance_m, 0, 'm') : format(leg.distance_m / 1000, 2, 'km'));
        const range = list(leg.headway_range_min);
        if (range.length === 2 && range.every(value => number(value) !== null) && range[0] !== range[1]) {
          detail.push('배차 ' + range.map(value => format(value, 1)).join('–') + '분');
        } else if (number(leg.headway_min) !== null) detail.push('배차 ' + format(leg.headway_min, 1, '분'));
        if (number(leg.board_wait_min) !== null) detail.push('대기 ' + format(leg.board_wait_min, 1, '분'));
      }
      return '<li><strong>' + escape(name) + '</strong> <span>' + escape(from + ' → ' + to)
        + '</span> <span class="fine">' + escape(detail.filter(Boolean).join(' · ')) + '</span></li>';
    }).join('');
    const min = value => format(value, 1);
    const delta = (value, reference) => {
      if (number(value) === null || number(reference) === null) return '—';
      const raw = value - reference;
      const difference = Math.sign(raw) * Math.round(Math.abs(raw) * 10) / 10;
      return (difference > 0 ? '+' : '') + min(difference);
    };
    const rows = routes.map(route => {
      const metrics = route.status === 'ok' ? route.metrics : null;
      const label = journeyNames[route.id] || route.id;
      return row([label, min(metrics?.total_min), min(metrics?.walk_min), min(metrics?.in_vehicle_min),
        min(metrics?.outdoor_wait_min), min(metrics?.indoor_wait_min), route.id === 'transit' && base ? '기준' : delta(metrics?.total_min, base?.total_min),
        route.id === 'transit' && base ? '기준' : delta(metrics?.outdoor_wait_min, base?.outdoor_wait_min)], route.id === 'hub_drt');
    });
    const direct = routes.find(route => route.id === 'drt' && route.status === 'ok')?.metrics;
    const linked = routes.find(route => route.id === 'hub_drt' && route.status === 'ok')?.metrics;
    const directDifference = direct && linked ? '<p class="fine note"><b>DRT 단독 대비 Hub·DRT</b> · '
      + escape('전체 ' + delta(linked.total_min, direct.total_min) + '분 · 실외 대기 '
        + delta(linked.outdoor_wait_min, direct.outdoor_wait_min) + '분') + '</p>' : '';
    const notes = routes.flatMap(route => {
      const label = journeyNames[route.id] || route.id;
      if (route.status !== 'ok') return [[label, route.reason || '경로 미확보']];
      if (route.hub_id) return [[label, '거점 ' + shortId(route.hub_id) + '번 · ' + (settings.hub_open ? '실내 대기' : '실외 대기')]];
      return [];
    });
    const sources = journeySources(list(result.sources)).map(source => {
      const label = typeof source === 'string' ? source : source.name || source.title;
      const attribution = /ODbL/i.test(source?.license || '') ? 'ODbL · www.openstreetmap.org/copyright' : null;
      const detail = typeof source === 'object' && source
        ? [source.publisher, source.reference_date || source.reference_year || source.year, attribution].filter(Boolean).join(' · ') : '';
      const url = typeof source?.url === 'string' && /^https?:\/\//i.test(source.url) ? source.url : null;
      const title = url ? '<a href="' + escape(url) + '">' + escape(label) + '</a>' : escape(label);
      return label ? '<li><b>' + title + '</b>' + (detail ? '<span>' + escape(detail) + '</span>' : '') + '</li>' : '';
    }).filter(Boolean);
    const transitNotes = list(transit?.assumptions);
    const assumptions = [
      ...transitNotes.slice(0, 2),
      'DRT 차내시간은 차량망 거리와 설정 속도로 산정. 목적지는 시설 인근 보행망 접속점.',
    ].filter(Boolean);
    const detail = [area, conditions[result.condition], mobilityNames[result.mobility]].filter(Boolean).join(' · ');
    const body = header(1, '접근성 시나리오', title, detail)
      + '<p class="journey-report-od">' + escape(pointLabel(result.origin)) + ' <span>→</span> ' + escape(pointLabel(result.destination)) + '</p>'
      + journeyMaps(result, roads)
      + '<section class="block"><h3>구간별 소요 시간 <small>분</small></h3>'
      + table(['대안', '전체', '보행', '차내', '실외 대기', '실내 대기', '전체 차이', '실외 대기 차이'], rows, 'journey-report-times')
      + (base ? '<p class="fine note">표의 차이는 기존 대중교통 기준. 음수는 시간 감소.</p>' : '')
      + directDifference
      + '<p class="fine note"><b>대중교통 기준</b> · ' + escape(criterion) + '</p>'
      + (lines ? '<ul class="journey-report-rides">' + lines + '</ul>' : '')
      + notes.map(([label, value]) => '<p class="fine note"><b>' + escape(label) + '</b> · ' + escape(value) + '</p>').join('')
      + '</section><section class="block"><h3>운영 가정</h3>'
      + '<div class="journey-report-settings">' + specs([
        ...(usesFixedBusWait ? [[fixedBusWait ? '버스 고정 대기' : '버스 기본 대기',
          format(settings.transit_wait_min, 1, '분 / 탑승')]] : []),
        ['DRT 속도', format(settings.drt_speed_kmh, 1, ' km/h')],
        ['DRT 단독 대기', format(settings.drt_wait_min, 1, '분')],
        ['Hub 대기', format(settings.hub_drt_wait_min, 1, '분')],
        ...(appliedBusanPeriod ? [['부산 배차 시간대', appliedBusanPeriod]] : []),
        ...(usedRail ? [['지하철 실내 대기', format(settings.rail_wait_min, 1, '분 / 탑승')]] : []),
        ...(modeledBus ? [['버스 추정 속도', format(settings.regional_bus_speed_kmh, 1, ' km/h')]] : []),
      ]) + '</div>'
      + (usesBus && !fixedBusWait ? '<p class="fine note">공개 배차간격의 절반을 대기로 적용. 범위는 중간값 사용.</p>' : '')
      + assumptions.map(value => '<p class="fine note">' + escape(value) + '</p>').join('') + '</section>'
      + (sources.length ? '<section class="block"><h3>자료 출처</h3><ul class="source-list">' + sources.join('') + '</ul></section>' : '');
    return documentMarkup(title, area, stylesheet, page(1, area, body, 1, title, 'journey-sheet'));
  }

  const reportCss = '/static/analysis-report.css?v=studio-4.4.0';

  function documentMarkup(title, area, stylesheet, pages) {
    const css = new URL(reportCss, window.location.href);
    const styles = stylesheet ? '<style>' + stylesheet + '</style>' : `<link rel="stylesheet" href="${escape(css.href)}">`;
    return `<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
      <meta name="color-scheme" content="light"><title>${escape(area + ' · ' + title)}</title>
      ${styles}</head><body>
      <header class="report-controls"><strong>${escape(title)}</strong><button id="report-print" type="button">인쇄 / PDF 저장</button></header>
      <main class="report-pages">${pages}</main></body></html>`;
  }

  async function open(payload, preview, renderer = render) {
    const target = preview || window.open('', '_blank');
    if (!target) throw new Error('팝업을 허용한 뒤 PDF 보고서를 다시 열어 주세요.');
    const response = await fetch(reportCss);
    if (!response.ok) throw new Error('보고서 서식을 불러올 수 없습니다.');
    const stylesheet = await response.text();
    if (target.closed) return null;
    target.document.open();
    target.document.write(renderer(payload, stylesheet));
    target.document.close();
    target.document.getElementById('report-print')?.addEventListener('click', () => target.print());
    try { target.opener = null; } catch {}
    target.focus();
    return target;
  }

  window.AnalysisReport = {open, render, openJourney: (payload, preview) => open(payload, preview, renderJourney)};
})();
