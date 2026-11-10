(() => {
  'use strict';

  const conditions = {normal: '평상시', heat: '폭염', ice: '결빙'};
  const criteria = {demand: '수요', access_gap: '교통 접근', slope: '경사', price: '가격', vehicle: '차량 접근'};
  const mobility = {standard: '일반 보행', slow: '느린 보행', wheelchair: '휠체어'};
  const scopeLabels = {administrative_dong: '행정동 사회지표', administrative_dong_age: '행정동 고령',
    county: '시군구 사회지표', sample: '표본 기본 가중치'};
  const rowLabels = {normal: '평상시 기준', heat: '폭염 기준', ice: '결빙 기준',
    robust: '연중 강건 고정', reference: '현재 선정 고정'};
  const listeners = new WeakSet();
  const escape = value => String(value ?? '').replace(/[&<>"']/g,
    character => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[character]));
  const numeric = value => typeof value === 'number' && Number.isFinite(value);
  const format = (value, digits = 0) => numeric(value)
    ? value.toLocaleString('ko-KR', {minimumFractionDigits: digits, maximumFractionDigits: digits})
    : '—';
  const units = (value, suffix, digits = 0) => numeric(value) ? format(value, digits) + suffix : '—';
  const fraction = (value, total) => numeric(value) && numeric(total)
    ? format(value) + ' / ' + format(total)
    : '—';
  const idOf = candidate => String(candidate?.id ?? candidate?.hub_id ?? candidate?.candidate_id ?? '');
  const siteNumber = id => String(id).replace(/^hub_/, '');
  const idList = ids => (ids || []).map(siteNumber).join(' · ') || '—';
  const pointOf = candidate => numeric(candidate?.lat) && numeric(candidate?.lon) ? [candidate.lat, candidate.lon] : null;
  const metric = (candidate, key) => candidate?.metrics?.[key] ?? candidate?.[key];
  const sign = (value, suffix, digits = 2) => numeric(value)
    ? (value > 0 ? '+' : value < 0 ? '−' : '') + units(Math.abs(value), suffix, digits)
    : '—';

  let root = null;
  let renderedHtml = '';
  let context = null;
  let view = 'selection';
  let preview = null;
  let previewLayer = null;
  let previewKey = null;
  let previewMap = null;

  function selectedIds() {
    return context.result?.selected_ids || [];
  }

  function sameIds(ids) {
    const selected = selectedIds();
    return ids?.length === selected.length && ids.every(id => selected.includes(id));
  }

  function candidateById(id) {
    return (context.candidates || []).find(candidate => idOf(candidate) === String(id))
      || (context.result?.selected || []).find(candidate => idOf(candidate) === String(id));
  }

  function siteAddress(candidate) {
    const address = context.address?.(candidate);
    return [address?.area || candidate.adm_full_name || candidate.adm_name,
      address?.street || candidate.street_name || candidate.name].filter(Boolean).join(' · ');
  }

  function assignedCounts(result) {
    const counts = new Map();
    const origins = result.analysis_layers?.origins?.features || result.coverage?.features || [];
    if (!origins.length) return counts;
    selectedIds().forEach(id => counts.set(id, 0));
    for (const {properties: origin} of origins) {
      const id = String(origin?.candidate_id ?? origin?.nearest_candidate_id ?? '');
      if (origin?.covered === true && counts.has(id)) {
        counts.set(id, counts.get(id) + 1);
      }
    }
    return counts;
  }

  function sitesMarkup(result) {
    const assigned = assignedCounts(result);
    const rows = selectedIds().map((id, index) => {
      const candidate = candidateById(id);
      if (!candidate) return '';
      const station = candidate.station_buffer_500m;
      const stationStatus = station?.status === 'outside' ? '역 500m 밖'
        : station?.status === 'inside' ? '역 500m 안' : '';
      const coverage = candidate.combination_role?.unique_covered_sample_count;
      const alone = metric(candidate, 'covered_sample_points') ?? metric(candidate, 'covered_sample_count');
      const facts = [numeric(metric(candidate, 'slope_deg')) ? '경사 ' + units(metric(candidate, 'slope_deg'), '°', 1) : '',
        stationStatus,
        numeric(coverage) ? '고유 도달 ' + units(coverage, '곳')
          : assigned.has(id) ? '배정 도달 ' + units(assigned.get(id), '곳')
          : numeric(alone) ? '단독 도달 ' + units(alone, '곳') : ''];
      const name = siteAddress(candidate) || '후보 ' + siteNumber(id);
      const label = result.robust ? siteNumber(id) : index + 1;
      return `<li><button type="button" data-evidence-focus="${escape(id)}"><span class="evidence-current-dot">${escape(label)}</span>
        <span class="evidence-site-details"><strong>${escape(name)}</strong><small>${escape(facts.filter(Boolean).join(' · '))}</small></span>
        <span class="evidence-site-id">후보 ${escape(siteNumber(id))}</span></button></li>`;
    }).join('');
    return `<section class="evidence-section"><h3>선정 지점</h3><ul class="evidence-sites">${rows || '<li class="evidence-empty">표시할 선정 지점이 없습니다.</li>'}</ul></section>`;
  }

  function pointMetric(label, value) {
    return `<div><dt>${escape(label)}</dt><dd>${escape(value)}</dd></div>`;
  }

  function validationLabel(validation) {
    if (!numeric(validation?.combinations_checked)) return '—';
    if (validation.verified) return units(validation.combinations_checked, '개 조합 전수');
    return units(validation.combinations_checked, '개 조합 탐색');
  }

  function resultStats(result, request) {
    const coverage = result.coverage_metrics || {};
    const timed = result.travel_mode === 'time' || request.travel_mode === 'time';
    const threshold = timed ? units(request.threshold_min ?? result.threshold_min, '분') : units(request.radius_m, 'm');
    const cost = timed ? units(coverage.mean_covered_time_min, '분', 1) : units(coverage.mean_covered_network_distance_m, 'm');
    const selected = result.robust ? '연중 강건 고정' : '현재 조건 선정';
    const status = [selected, conditions[request.condition], mobility[request.mobility], threshold].filter(Boolean).join(' · ');
    return `<div class="evidence-result-head"><p>${escape(status)}${context.resultStale ? '<span class="evidence-stale">이전 실행 결과</span>' : ''}</p>
      <dl>${pointMetric('도달 표본', fraction(coverage.covered_sample_points, coverage.total_sample_points))}
      ${pointMetric('도달 표본 평균', cost)}
      ${pointMetric(result.robust ? '최저 가중 도달률' : '조합 점수',
        result.robust ? units(result.robust.worst_weighted_coverage_pct, '%', 2) : units(result.objective_score, '점', 2))}
      ${pointMetric('검사 범위', validationLabel(result.validation))}</dl></div>`;
  }

  function scoreMarkup(result) {
    const demand = result.demand_weight_basis || {};
    const priority = demand.priority;
    const demandBasis = scopeLabels[demand.source_granularity];
    const applied = (result.station_buffer_preference || {}).used_in_selection;
    const eligible = result.station_buffer_preference?.selected_eligible_count;
    const metadata = [];
    if (applied && numeric(eligible)) metadata.push('역 500m 밖 우선 거점 ' + units(eligible, '곳'));
    if (demandBasis) metadata.push(demandBasis);
    const appliedSocial = [['older', '고령'], ['disability', '등록장애'], ['welfare', '수급']]
      .filter(([key]) => demand.social_weights?.effective?.[key] > 0)
      .map(([key, label]) => label + ' ' + units(demand.social_weights.effective[key] * 100, '%', 1));
    if (priority?.used_in_objective && numeric(priority.multiplier)) {
      metadata.push('우선 표본 ' + units(priority.weighted_origin_count, '곳') + ' · ' + units(priority.multiplier, '배', 1));
    }

    let details;
    if (result.robust) {
      const worst = (result.robust.worst_conditions || []).map(key => conditions[key]).filter(Boolean).join('·');
      const objective = applied
        ? '역 500m 밖 우선 거점 수를 먼저 비교한 뒤 세 기후의 최저 가중 도달률로 선정'
        : '세 기후에서 같은 거점을 평가하고 최저 가중 도달률을 기준으로 선정';
      details = `<p class="evidence-objective">${objective}</p>
        <p class="evidence-basis">최저 조건 ${escape(worst || '—')} · 평균 가중 도달률 ${escape(units(result.robust.mean_weighted_coverage_pct, '%', 2))}</p>`;
    } else {
      const contributions = result.weighted_contributions || {};
      const weights = result.effective_weights || {};
      const entries = Object.entries(criteria)
        .filter(([key]) => numeric(weights[key]) && weights[key] > 0 && numeric(contributions[key]))
        .map(([key, label]) => `<span class="evidence-criterion" title="적용 비중 ${escape(units(100 * weights[key], '%', 1))}">
          <span>${escape(label)}</span> <strong>${escape(units(contributions[key], '점', 2))}</strong></span>`).join('');
      details = entries ? `<div class="evidence-contributions" aria-label="평가 항목별 기여 점수">${entries}</div>`
        : '<p class="evidence-basis">항목별 기여 점수 미확보</p>';
    }
    return `<section class="evidence-section"><h3>${result.robust ? '강건 선정 기준' : '평가 항목별 기여'}</h3>
      ${details}${metadata.length ? `<p class="evidence-basis">${escape(metadata.join(' · '))}</p>` : ''}
      ${appliedSocial.length ? `<p class="evidence-basis">수요 세부 비중 ${escape(appliedSocial.join(' · '))}</p>` : ''}
      ${alternativeMarkup(result)}</section>`;
  }

  function decisionLabel(key, timed) {
    return ({
      eligible_outside_count: '도달 가능한 역 500m 밖 거점 수',
      worst_weighted_coverage_pct: '최저 가중 도달률',
      objective_score: '조합 점수',
      covered_sample_points: '도달 표본 수',
      mean_covered_cost: timed ? '도달 표본 평균 시간' : '도달 표본 평균 거리',
      candidate_id_tie_break: '동점 후보 번호',
      candidate_order_tie_break: '동점 후보 순서',
      score_tied: '점수 동률',
    })[key];
  }

  function alternativeEvidence(result) {
    const evidence = result.selection_evidence || result.robust?.selection_evidence;
    if (evidence?.rival?.selected_ids?.length) {
      return {
        ids: evidence.rival.selected_ids, removed: evidence.removed_candidate_id, added: evidence.added_candidate_id,
        count: evidence.swaps_checked, delta: evidence.delta || {}, decision: evidence.decision,
        preferred: evidence.selected_preferred,
      };
    }
    const older = result.combination_comparison;
    if (!older?.alternative_ids?.length) return null;
    return {ids: older.alternative_ids, removed: older.removed_ids?.length === 1 ? older.removed_ids[0] : null,
      added: older.added_ids?.length === 1 ? older.added_ids[0] : null,
      delta: {objective_score: older.objective_delta, covered_sample_points: older.covered_sample_count_delta,
        weighted_contributions: older.criterion_contribution_deltas},
      decision: older.weighted_score_tied ? 'score_tied' : 'objective_score', older: true};
  }

  function previewButton(key, label) {
    const active = preview?.key === key;
    return `<button class="evidence-action" type="button" data-evidence-preview="${escape(key)}"
      aria-pressed="${active}">${active ? '지도 비교 해제' : escape(label)}</button>`;
  }

  function alternativeMarkup(result) {
    const evidence = alternativeEvidence(result);
    if (!evidence) return '';
    const timed = result.travel_mode === 'time';
    const label = decisionLabel(evidence.decision, timed);
    const primary = result.robust ? evidence.delta.worst_weighted_coverage_pct : evidence.delta.objective_score;
    const deltaText = evidence.decision === 'eligible_outside_count' && numeric(evidence.delta.eligible_outside_count)
      ? sign(evidence.delta.eligible_outside_count, '곳', 0)
      : evidence.decision === 'covered_sample_points' && numeric(evidence.delta.covered_sample_points)
        ? sign(evidence.delta.covered_sample_points, '곳', 0)
        : evidence.decision === 'mean_covered_cost' && numeric(evidence.delta.mean_covered_cost)
          ? sign(evidence.delta.mean_covered_cost, timed ? '분' : 'm')
          : numeric(primary) ? sign(primary, result.robust ? '%p' : '점') : '';
    const swap = evidence.removed && evidence.added
      ? '후보 ' + siteNumber(evidence.removed) + ' → ' + siteNumber(evidence.added)
      : '후보 ' + idList(evidence.ids);
    const count = numeric(evidence.count) ? units(evidence.count, '개 교체 조합 비교') : '';
    const drivers = Object.entries(evidence.delta.weighted_contributions || {})
      .filter(([key, value]) => criteria[key] && numeric(value) && Math.abs(value) >= .005)
      .sort((a, b) => Math.abs(b[1]) - Math.abs(a[1])).slice(0, 2)
      .map(([key, value]) => criteria[key] + ' ' + sign(value, '점'));
    return `<div class="evidence-alternative"><div><h4>${evidence.older ? '같은 거점 수 대안' : '한 곳 교체 대안'} <small>${escape(count)}</small></h4>
      <p>${escape(swap)}${label ? ' · ' + escape(label) : ''}${deltaText ? ' <strong>' + escape(deltaText) + '</strong>' : ''}</p>
      ${drivers.length ? `<p class="evidence-basis">현재 조합 − 대안 ${escape(drivers.join(' · '))}</p>` : ''}
      ${evidence.preferred === false ? '<small class="evidence-stale">교체안 우세</small>' : ''}</div>
      ${previewButton('alternative', '지도 비교')}</div>`;
  }

  function comparisonRows() {
    return context.comparisonStale ? [] : context.comparison?.cross_comparison?.rows || [];
  }

  function comparisonCell(value, active) {
    if (!value) return '<td>—</td>';
    const cost = value.mean_covered_time_min;
    return `<td${active ? ' class="evidence-active-condition"' : ''}
      ${numeric(cost) ? ' title="도달 표본 평균 ' + escape(units(cost, '분', 1)) + '"' : ''}>
      <strong>${escape(fraction(value.covered_sample_points, value.total_sample_points))}</strong>
      <small>${escape(units(value.weighted_coverage_pct, '%', 1))}</small></td>`;
  }

  function crossMarkup() {
    const comparison = context.comparison?.cross_comparison;
    const rows = comparisonRows();
    const active = context.request?.condition;
    const action = `<button type="button" class="evidence-action" data-evidence-verify${context.busy || !context.canCompare ? ' disabled' : ''}>
      ${context.busy ? '계산 중' : context.comparisonStale ? '다시 검증' : '교차검증 실행'}</button>`;
    if (!rows.length) {
      const status = context.verificationError || (context.comparisonStale && comparison
        ? '분석 조건 변경'
        : '같은 보행시간 기준으로 평상시·폭염·결빙 선정안을 비교합니다.');
      return `<div class="evidence-cross-state"><p${context.verificationError ? ' role="alert"' : ''}>${escape(status)}</p>${action}</div>`;
    }
    const columns = Object.keys(conditions);
    const head = columns.map(key => `<th scope="col"${key === active ? ' class="evidence-active-condition"' : ''}>${conditions[key]}</th>`).join('');
    const audits = rows.map(row => row.selection_audit).filter(audit => typeof audit?.matches === 'boolean');
    const matched = audits.filter(audit => audit.matches).length;
    const auditStatus = audits.length ? ' · 재계산 일치 ' + fraction(matched, audits.length) : '';
    const body = rows.map((row, index) => {
      const rowName = rowLabels[row.id] || row.name || '비교 조합';
      const fixed = row.id === 'robust' || row.id === 'reference';
      const current = comparison.reference_row_id ? row.id === comparison.reference_row_id : sameIds(row.selected_ids);
      const audit = row.selection_audit;
      const percent = audit?.metric === 'worst_weighted_coverage_pct';
      const auditText = typeof audit?.matches === 'boolean'
        ? '선정값 ' + units(audit.selected, percent ? '%' : '곳', percent ? 2 : 0)
          + ' · 재계산 ' + units(audit.recomputed, percent ? '%' : '곳', percent ? 2 : 0)
        : '';
      const cells = columns.map(key => comparisonCell(row.scenarios?.[key], key === active)).join('');
      return `<tr class="${row.id === 'robust' ? 'evidence-robust-row' : ''}">
        <th scope="row"${auditText ? ' title="' + escape(auditText) + '"' : ''}>${escape(rowName)}
        <small>${fixed ? '고정' : '기후별 재선정'}${current ? ' · 현재 조합' : ''}${audit?.matches === false ? ' · 재계산 불일치' : ''}</small></th>
        <td class="evidence-id-list">${escape(idList(row.selected_ids))}</td>${cells}
        <td><strong>${escape(units(row.worst_weighted_coverage_pct, '%', 1))}</strong></td>
        <td>${row.selected_ids?.length ? previewButton('cross-' + index, '지도 비교') : ''}</td></tr>`;
    }).join('');
    return `<section class="evidence-cross"><div class="evidence-cross-caption"><p>보행 ${escape(units(comparison.threshold_min, '분'))}
      · 동일 후보와 출발 표본 ${escape(units(comparison.total_sample_points, '곳') + auditStatus)}</p><p>도달 표본 / 전체 · 가중 도달률</p></div>
      <div class="evidence-matrix-scroll"><table class="evidence-matrix"><thead><tr>
      <th scope="col">선정 방식</th><th scope="col">후보 번호</th>${head}<th scope="col">최저 가중률</th><th scope="col">지도</th>
      </tr></thead><tbody>${body}</tbody></table></div></section>`;
  }

  function paint() {
    if (!root || !context) return;
    const {result, request} = context;
    const nav = [['selection', '선정 근거'], ['cross', '기후 교차검증'], ['outage', '운영 중단'], ['expansion', '한 곳 추가']].map(([key, label]) =>
      `<button type="button" data-evidence-view="${key}" aria-pressed="${view === key}">${label}</button>`).join('');
    const report = context.openReport && result
      ? `<button type="button" class="evidence-action" data-evidence-report${context.busy || context.resultStale ? ' disabled' : ''}>PDF 보고서</button>`
      : '';
    const main = !result ? '<p class="evidence-empty">분석을 실행하면 선정 근거를 볼 수 있습니다.</p>'
      : view === 'cross' ? crossMarkup() : view === 'outage' ? outageMarkup() : view === 'expansion' ? expansionMarkup()
        : resultStats(result, request || {}) + '<div class="evidence-detail-grid">' + sitesMarkup(result) + scoreMarkup(result) + '</div>';
    const runId=result?.analysis_snapshot?.run_id;
    const record=runId?`<div class="evidence-record" title="${escape(runId)}">재현 ID <code>${escape(runId.slice(0,16))}</code></div>`:'';
    const html = `<div class="evidence-content"><div class="evidence-nav"><div role="group" aria-label="선정 검증 보기">
      ${nav}</div>${report}</div>${main}${record}</div>`;
    if (renderedHtml === html) return;
    const focused = root.contains(document.activeElement) ? document.activeElement : null;
    const focusKey = focused && Object.keys(focused.dataset).find(key => key.startsWith('evidence'));
    renderedHtml = html;
    root.innerHTML = html;
    if (focusKey) {
      [...root.querySelectorAll('button')].find(button => button.dataset[focusKey] === focused.dataset[focusKey])
        ?.focus({preventScroll: true});
    }
  }

  function outageMarkup(){
    const audit=!context.comparisonStale&&context.comparison?.cross_comparison?.outage;
    if(!audit?.portfolios?.length){
      const action=`<button type="button" class="evidence-action" data-evidence-verify${context.busy||!context.canCompare?' disabled':''}>${context.busy?'계산 중':'중단 분석 실행'}</button>`;
      return `<div class="evidence-cross-state"><p>${escape(context.verificationError||'선정 거점 한 곳씩이 운영을 멈출 때 나머지 거점의 도달 범위를 계산합니다.')}</p>${action}</div>`;
    }
    const climates=audit.conditions;
    const header=climates.map(key=>`<th scope="col">${escape(conditions[key])}</th>`).join('');
    const portfolios=audit.portfolios.map((portfolio,index)=>{
      const label=portfolio.roles.map(role=>role==='robust'?'연중 강건안':'현재 선정안').join(' · ');
      const worst=portfolio.worst_event;
      const summary=worst?`${conditions[worst.condition]}에 ${siteNumber(worst.candidate_id)}번 중단 · 최저 ${units(worst.retained_weighted_coverage_pct,'%',2)}`:'—';
      const byEvent=new Map(portfolio.events.map(event=>[event.candidate_id+'|'+event.condition,event]));
      const rows=portfolio.selected_ids.map(id=>{
        const cells=climates.map(key=>{
          const event=byEvent.get(id+'|'+key);
          if(!event)return '<td>—</td>';
          const lowest=worst?.condition===key&&worst?.candidate_id===id;
          const counts=format(event.baseline_covered_sample_points)+' → '+format(event.retained_covered_sample_points)+'곳';
          const change='가중 도달률 '+units(event.retained_weighted_coverage_pct,'%',1)+' · −'+units(event.weighted_coverage_loss_pp,'%p',1);
          const text=conditions[key]+' '+siteNumber(id)+'번 중단으로 도달을 잃는 표본 지도';
          return `<td${lowest?' class="evidence-outage-low"':''}>${coverageCell('outage:'+index+':'+id+':'+key,text,counts,change)}</td>`;
        }).join('');
        return `<tr><th scope="row">${escape(siteNumber(id))}번</th>${cells}</tr>`;
      }).join('');
      return `<section class="evidence-outage"><div class="evidence-outage-head"><h4>${escape(label)}</h4><p>${escape(summary)}</p></div>
        <div class="evidence-matrix-scroll"><table class="evidence-matrix evidence-outage-matrix"><thead><tr><th scope="col">중단 거점</th>${header}</tr></thead><tbody>${rows}</tbody></table></div></section>`;
    }).join('');
    return `<p class="evidence-outage-caption">${escape(units(audit.threshold_min,'분'))} 보행 기준 · 출발 표본 ${escape(units(audit.total_sample_points,'곳'))} · 중단 전 → 중단 후 도달 표본</p>${portfolios}`;
  }

  function coverageCell(key,label,counts,change){
    const active=window.CoveragePreview?.isActive(key)===true;
    return `<button class="evidence-coverage-cell" type="button" data-evidence-coverage="${escape(key)}"
      aria-label="${escape(label)}" aria-pressed="${active}"><strong>${escape(counts)}</strong><small>${escape(change)}</small></button>`;
  }

  function expansionMarkup(){
    const expansion=!context.comparisonStale&&context.comparison?.cross_comparison?.expansion;
    if(!expansion?.portfolios?.length){
      const action=`<button type="button" class="evidence-action" data-evidence-verify${context.busy||!context.canCompare?' disabled':''}>${context.busy?'계산 중':'추가 후보 비교'}</button>`;
      return `<div class="evidence-cross-state"><p>${escape(context.verificationError||'기존 거점을 유지하고 남은 후보를 한 곳씩 추가해 비교합니다.')}</p>${action}</div>`;
    }
    const keys=expansion.conditions;
    const header=keys.map(key=>`<th scope="col">${escape(conditions[key])}</th>`).join('');
    const portfolios=expansion.portfolios.map((portfolio,index)=>{
      const label=portfolio.roles.map(role=>role==='robust'?'연중 강건안':'현재 선정안').join(' · ');
      const title=`<div class="evidence-outage-head"><h4>${escape(label)}</h4><p>후보 ${escape(units(portfolio.candidates_examined,'곳'))} 비교</p></div>`;
      if(portfolio.status!=='ready'){
        const text=portfolio.status==='hub_limit_reached'?'선정 가능한 거점 수의 상한에 도달했습니다.':'추가로 검토할 후보가 없습니다.';
        return `<section class="evidence-outage">${title}<p class="evidence-empty">${escape(text)}</p></section>`;
      }
      const rows=portfolio.alternatives.map(alternative=>{
        const id=alternative.added_candidate_id;
        const cells=keys.map(key=>{
          const event=alternative.scenarios[key];
          if(!event)return '<td>—</td>';
          const counts=format(event.baseline_covered_sample_points)+' → '+format(event.covered_sample_points)+'곳';
          const change='가중 도달률 '+units(event.weighted_coverage_pct,'%',1)+' · '+sign(event.weighted_coverage_gain_pp,'%p',1);
          const text=conditions[key]+' '+siteNumber(id)+'번 추가로 새로 도달하는 표본 지도';
          return `<td>${coverageCell('expansion:'+index+':'+id+':'+key,text,counts,change)}</td>`;
        }).join('');
        const station=alternative.added_candidate_outside_eligible?' · 역 500m 밖 우선':'';
        return `<tr${alternative.rank===1?' class="evidence-expansion-best"':''}><th scope="row">${escape(siteNumber(id))}번
          <small>${escape(alternative.rank+'순위'+station)}</small></th>${cells}
          <td><strong>${escape(units(alternative.worst_weighted_coverage_pct,'%',2))}</strong><small>${escape(sign(alternative.worst_weighted_coverage_gain_pp,'%p',2))}</small></td></tr>`;
      }).join('');
      return `<section class="evidence-outage">${title}<div class="evidence-matrix-scroll">
        <table class="evidence-matrix evidence-expansion-matrix"><thead><tr><th scope="col">추가 거점</th>${header}
          <th scope="col">최저 가중 도달률</th></tr></thead><tbody>${rows}</tbody></table></div></section>`;
    }).join('');
    const summary=units(expansion.threshold_min,'분')+' 보행 기준 · 기존 거점 고정 · '+(expansion.prefer_outside_station_500m?'역 500m 밖 우선 후 최저 가중 도달률':'최저 가중 도달률 순');
    return `<p class="evidence-outage-caption">${escape(summary)}</p>${portfolios}`;
  }

  function previewCoverage(key){
    if(!window.CoveragePreview||context.comparisonStale)return;
    const [kind,index,id,condition]=key.split(':');
    const portfolio=context.comparison?.cross_comparison?.[kind]?.portfolios?.[Number(index)];
    if(!portfolio)return;
    const event=kind==='outage'
      ?portfolio.events.find(item=>item.candidate_id===id&&item.condition===condition)
      :portfolio.alternatives.find(item=>item.added_candidate_id===id)?.scenarios?.[condition];
    if(!event)return;
    const loss=kind==='outage';
    if(!window.CoveragePreview.isActive(key))clearPreview(false);
    window.CoveragePreview.toggle({
      map:context.map,key,kind,label:conditions[condition]+' · '+siteNumber(id)+'번 '+(loss?'중단':'추가'),
      origins:context.result?.analysis_layers?.origins||context.result?.coverage,
      originIds:(loss?event.lost_origin_ids:event.newly_covered_origin_ids)??null,
      expectedOriginCount:loss?event.lost_sample_points:event.newly_covered_sample_points,
      candidates:context.candidates,siteIds:[id],currentSiteIds:selectedIds(),fit:true,
      onChange:()=>paint(),
      returnFocus:()=>[...root.querySelectorAll('[data-evidence-coverage]')].find(button=>button.dataset.evidenceCoverage===key)?.focus(),
    });
    paint();
  }

  function clearPreview(repaint = true) {
    window.CoveragePreview?.clear();
    preview = null;
    previewLayer?.remove();
    previewLayer = null;
    previewKey?.remove();
    previewKey = null;
    previewMap?.off('zoomend', drawPreview);
    previewMap = null;
    if (repaint) paint();
  }

  function drawPreview() {
    if (!preview || !previewMap || !window.L) return;
    const map = previewMap;
    const paneName = 'selection-evidence';
    const pane = map.getPane(paneName) || map.createPane(paneName);
    pane.style.zIndex = '610';
    pane.style.pointerEvents = 'none';
    previewLayer?.remove();
    previewLayer = window.L.layerGroup().addTo(map);
    const diameter = Math.round(Math.max(16, Math.min(30, 24 * 2 ** ((map.getZoom() - 14) / 2.4))));
    preview.ids.forEach(id => {
      const point = pointOf(candidateById(id));
      if (!point) return;
      if (selectedIds().includes(id)) {
        window.L.circleMarker(point, {pane: paneName, interactive: false, radius: diameter / 2 + 3,
          color: '#315c7c', weight: 2, fill: false}).addTo(previewLayer);
      } else {
        const size = Math.max(17, diameter - 3);
        const icon = window.L.divIcon({className: 'evidence-preview-marker',
          html: '<span>' + escape(siteNumber(id)) + '</span>', iconSize: [size, size], iconAnchor: [size / 2, size / 2]});
        window.L.marker(point, {pane: paneName, interactive: false, keyboard: false, icon}).addTo(previewLayer);
      }
    });
  }

  function previewSites(key, ids, label) {
    if (preview?.key === key) {
      clearPreview();
      return;
    }
    if (!context.map || !window.L || !ids?.length) return;
    const map = context.map;
    const points = [...new Set([...selectedIds(), ...ids])].map(id => pointOf(candidateById(id))).filter(Boolean);
    if (!points.length) return;
    clearPreview(false);
    preview = {key, ids};
    previewMap = map;
    drawPreview();
    map.on('zoomend', drawPreview);
    const mapArea = map.getContainer().parentElement;
    const mapLegend = mapArea.querySelector('.map-legend:not([hidden])');
    const scenarioBar = mapArea.querySelector('.map-scenarios:not([hidden])');
    const right = mapLegend ? Math.min(mapLegend.offsetWidth + 26, map.getSize().x * .42) : 24;
    const top = scenarioBar ? scenarioBar.offsetTop + scenarioBar.offsetHeight + 18 : 24;
    map.fitBounds(points, {animate: false, paddingTopLeft: [28, top],
      paddingBottomRight: [right, 42], maxZoom: 16});
    previewKey = document.createElement('div');
    previewKey.className = 'evidence-map-key';
    previewKey.setAttribute('role', 'status');
    previewKey.innerHTML = '<span><i class="evidence-key-current"></i>현재 선정</span><span><i class="evidence-key-preview"></i>'
      + escape(label) + '</span><span><i class="evidence-key-shared"></i>공통</span>';
    mapArea.appendChild(previewKey);
    paint();
  }

  function onClick(event) {
    const button = event.target.closest('button');
    if (!button || button.disabled || !context) return;
    const {evidenceView, evidenceFocus, evidencePreview, evidenceCoverage} = button.dataset;
    if (evidenceView) {
      if (view !== evidenceView) clearPreview(false);
      view = evidenceView;
      paint();
    } else if (evidenceFocus) {
      context.focus?.(evidenceFocus);
    } else if (evidenceCoverage) {
      previewCoverage(evidenceCoverage);
    } else if (evidencePreview === 'alternative') {
      previewSites(evidencePreview, alternativeEvidence(context.result)?.ids, '교체 대안');
    } else if (evidencePreview?.startsWith('cross-')) {
      const row = comparisonRows()[Number(evidencePreview.slice(6))];
      if (row) previewSites(evidencePreview, row.selected_ids, rowLabels[row.id] || row.name || '비교 조합');
    } else if ('evidenceVerify' in button.dataset) {
      context.compare?.();
    } else if ('evidenceReport' in button.dataset) {
      context.openReport?.();
    }
  }

  function render(mount, state) {
    if (!mount) return;
    if (context?.result !== state.result || context?.map !== state.map
        || (state.comparisonStale||context?.comparison!==state.comparison)&&window.CoveragePreview?.isActive()
        || (preview?.key.startsWith('cross-') && (state.comparisonStale || context?.comparison !== state.comparison))) {
      clearPreview(false);
    }
    if (context?.request?.area_id !== state.request?.area_id) view = 'selection';
    if (root !== mount) renderedHtml = '';
    root = mount;
    context = {...state};
    if (!listeners.has(mount)) {
      mount.addEventListener('click', onClick);
      listeners.add(mount);
    }
    paint();
  }

  window.SiteEvidence = {render, clearPreview};
})();
