"""Additional, explicitly parameterized time/accessibility planning scenarios.

The original distance-only optimizer remains available. This module shares its
observed social/site criteria but evaluates time in minutes, never in fields
labelled metres. Exact finite-set search is used for the small candidate sets.
"""
from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
import itertools
import json
import math
import threading
import weakref

import networkx as nx
import numpy as np
from scipy.spatial import cKDTree

from ai_engine import (DEFAULT_WEIGHTS, DEMAND_WEIGHT_OPTIONS, EXACT_COMBINATION_LIMIT, MAX_HUB_COUNT, NoObservedCriteriaError,
                       combination_batches, greedy_swap_site_sets, set_station_buffer_reach,
                       station_buffer_preference)
from climate_accessibility import build_time_graph
from urban_support_data import get_support_layers


KEYS = ('demand', 'access_gap', 'slope', 'price', 'vehicle')
NAMES = {'normal': '평상시', 'heat': '폭염 속도 조건', 'ice': '결빙 경로 조건'}
SEARCH_AUDIT_KEYS = ('algorithm', 'verified', 'combinations_total', 'combinations_checked')
ROBUST_FORMULA = '동일 거점 조합의 세 기후조건별 가중 표본 도달률 중 최솟값을 최대화'
MAX_AUDIT_ORIGIN_IDS = 64
MAX_EXPANSION_ALTERNATIVES = 3


def _features(value):
    return (value or {}).get('features', [])


def _finite(value):
    return float(value) if value is not None and math.isfinite(float(value)) else None


def _fc(features=()):
    return {'type': 'FeatureCollection', 'features': list(features)}


class PlanningService:
    def __init__(self):
        self._cache = OrderedDict()
        self._time_cache = OrderedDict()
        self._lock = threading.RLock()

    @staticmethod
    def support(gis, area_id='dongjak'):
        return get_support_layers(area_id=area_id, bootstrap=gis.bootstrap())

    @staticmethod
    def _settings(payload):
        return {key: payload[key] for key in (
            'heat_speed_factor', 'ice_speed_factor', 'slow_speed_factor',
            'wheelchair_speed_mps', 'wheelchair_max_slope_deg',
            'ice_restriction', 'ice_slope_threshold_deg', 'ice_north_halfwidth_deg',
            'ice_missing_aspect_policy', 'max_abs_grade') if key in payload}

    def _network_key(self, gis, payload):
        return (weakref.ref(gis), payload.get('condition', 'normal'), payload.get('mobility', 'standard'),
                json.dumps(self._settings(payload), sort_keys=True))

    def _network(self, gis, payload, support, raw):
        settings = self._settings(payload)
        key = self._network_key(gis, payload)
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
            # Only one heavy directed network is retained on the public tier.
            # The small scenario matrices remain available in _time_cache.
            self._cache.clear()
            base = gis.walk.copy()
            for feature in _features(support.get('layers', {}).get('terrain_aspect')):
                p = feature.get('properties', {})
                node = p.get('node_id')
                if node not in base:
                    try:
                        node = int(node)
                    except (ValueError, TypeError):
                        continue
                if node in base:
                    base.nodes[node]['terrain_aspect_deg'] = p.get('aspect_deg', p.get('terrain_aspect_deg'))
            graph, metadata = build_time_graph(base, condition=payload.get('condition', 'normal'),
                                               mobility=payload.get('mobility', 'standard'), settings=settings)
            # Ordinary distance reach does not need DEM observations. Preserve
            # mapped links with missing elevation; report their time as missing.
            distance_graph = (gis.walk if payload.get('condition', 'normal') == 'normal'
                              and payload.get('mobility', 'standard') == 'standard' else graph)
            demands, candidates = raw['demand_points'], raw['candidates']
            time_rows, distance_rows, time_paths = [], [], {}
            distance_shortest_rows, distance_path_time_rows, distance_paths = [], [], {}
            for demand in demands:
                source = demand['node_id']
                if source not in graph:
                    times, paths, distances, short_paths = {}, {}, {}, {}
                else:
                    times, paths = nx.single_source_dijkstra(graph, source, weight='time_min')
                    distances, short_paths = nx.single_source_dijkstra(distance_graph, source, weight='length_m')
                tr, dr, sr, str_ = [], [], [], []
                for candidate in candidates:
                    target = candidate['node_id']
                    path = paths.get(target)
                    tr.append(times.get(target, math.inf))
                    dr.append(sum(graph[u][v]['length_m'] for u, v in zip(path, path[1:])) if path else math.inf)
                    sr.append(distances.get(target, math.inf))
                    short = short_paths.get(target)
                    str_.append(sum(graph[u][v]['time_min'] for u, v in zip(short, short[1:]))
                                if short and all(graph.has_edge(u, v) for u, v in zip(short, short[1:])) else math.inf)
                    if path:
                        time_paths[(demand['id'], candidate['id'])] = path
                    if target in short_paths:
                        distance_paths[(demand['id'], candidate['id'])] = short_paths[target]
                time_rows.append(tr); distance_rows.append(dr); distance_shortest_rows.append(sr)
                distance_path_time_rows.append(str_)
            # Snap facilities only within the obtained graph. A point coordinate
            # does not establish a building entrance or an accessible platform.
            nodes = list(graph)
            tree = cKDTree([(graph.nodes[n]['x'], graph.nodes[n]['y']) for n in nodes])

            def near_facilities(features):
                snapped = set()
                for feature in features:
                    if (feature.get('geometry') or {}).get('type') != 'Point':
                        continue
                    lon, lat = feature['geometry']['coordinates'][:2]
                    x, y = gis.transform.transform(lon, lat)
                    distance, i = tree.query((x, y))
                    if distance <= 200:
                        snapped.add(nodes[int(i)])
                if not snapped:
                    return {}, 0
                return nx.multi_source_dijkstra_path_length(graph.reverse(copy=False), snapped, weight='time_min'), len(snapped)

            layers = support.get('layers', {})
            station = _features(gis.bootstrap().get('layers', {}).get('stations'))
            bus = _features(layers.get('bus_stops'))
            heat = _features(layers.get('heat_shelters'))
            cold = _features(layers.get('cold_shelters'))
            transit_times, transit_n = near_facilities(station + bus)
            rail_times, rail_n = near_facilities(station)
            heat_times, heat_n = near_facilities(heat)
            cold_times, cold_n = near_facilities(cold)
            result = {'graph': graph, 'distance_graph': distance_graph, 'metadata': metadata,
                      'time': np.asarray(time_rows, dtype=float),
                      'time_path_distance': np.asarray(distance_rows, dtype=float),
                      'distance': np.asarray(distance_shortest_rows, dtype=float),
                      'distance_path_time': np.asarray(distance_path_time_rows, dtype=float),
                      'time_paths': time_paths, 'distance_paths': distance_paths,
                      'transit_times': transit_times, 'rail_times': rail_times,
                      'heat_times': heat_times, 'cold_times': cold_times,
                      'facility_nodes': {'combined': transit_n, 'rail': rail_n, 'heat': heat_n, 'cold': cold_n}}
            self._cache[key] = result
            # Keep time matrices available after a graph leaves the cache.
            self._time_cache[key] = result['time']
            self._time_cache.move_to_end(key)
            while len(self._time_cache) > 9:
                self._time_cache.popitem(last=False)
            return result

    def _scenario_times(self, gis, payload, support, raw):
        display_condition = payload.get('condition', 'normal')
        order = [condition for condition in NAMES if condition != display_condition] + [display_condition]
        matrices = {}
        for condition in order:
            scenario = {**payload, 'condition': condition}
            key = self._network_key(gis, scenario)
            matrix = self._time_cache.get(key)
            if matrix is None:
                matrix = self._network(gis, scenario, support, raw)['time']
            else:
                self._time_cache.move_to_end(key)
            matrices[condition] = matrix
        return matrices

    @staticmethod
    def _combination_count(candidate_count, hub_count):
        upper = min(MAX_HUB_COUNT, candidate_count)
        if not 1 <= hub_count <= upper:
            raise ValueError(f'이 영역의 거점 수는 실제 후보 {candidate_count}개 중 최대 {upper}개입니다.')
        return math.comb(candidate_count, hub_count)

    def _search_sets(self, ordered_columns, hub_count, score_batch, chunk_size, objective_index=0):
        total = self._combination_count(len(ordered_columns), hub_count)
        verified = total <= EXACT_COMBINATION_LIMIT
        if verified:
            batches = combination_batches(itertools.combinations(ordered_columns, hub_count), chunk_size)
            entries = ((columns, metrics) for batch in batches
                       for columns, metrics in zip(batch, score_batch(batch)))
        else:
            _, checked = greedy_swap_site_sets(ordered_columns, hub_count, score_batch, chunk_size)
            entries = checked.items()

        priority = {candidate: i for i, candidate in enumerate(ordered_columns)}
        best_rank = best_columns = None
        tied_best_count = checked_count = 0
        total_score = 0.0
        for columns, metrics in entries:
            rank = (*metrics, tuple(-priority[i] for i in columns))
            if best_rank is None or rank[:objective_index+1] > best_rank[:objective_index+1]:
                tied_best_count = 1
            elif rank[:objective_index+1] == best_rank[:objective_index+1]:
                tied_best_count += 1
            if best_rank is None or rank > best_rank:
                best_rank, best_columns = rank, columns
            checked_count += 1
            total_score += rank[objective_index]
        search = {'combinations_total': total, 'combinations_checked': checked_count,
                  'algorithm': 'exact' if verified else 'greedy_swap', 'verified': verified,
                  'tied_best_count': tied_best_count if verified else None,
                  'tied_best_checked_count': tied_best_count, 'best_objective_value': best_rank[objective_index]}
        return best_columns, search, total_score / checked_count

    @staticmethod
    def _site_swap_evidence(selected, ordered_columns, score_batch, chunk_size, rank_fields, describe, verified):
        """Check every one-site replacement using the same rank as the selection."""
        priority = {candidate: i for i, candidate in enumerate(ordered_columns)}
        unselected = set(ordered_columns).difference(selected)
        swaps = (tuple(sorted((set(selected) - {old}) | {new}, key=priority.__getitem__))
                 for old in selected for new in unselected)
        swaps_checked = 0
        rival = rival_rank = None
        for batch in combination_batches(swaps, chunk_size):
            for columns, metrics in zip(batch, score_batch(batch)):
                rank = (*metrics, tuple(-priority[i] for i in columns))
                if rival_rank is None or rank > rival_rank:
                    rival, rival_rank = columns, rank
            swaps_checked += len(batch)
        selected_metrics = describe(selected)
        result = {'scope': 'best_one_site_swap', 'selection_verified': verified, 'swaps_checked': swaps_checked,
                  'selected': selected_metrics, 'rival': None, 'decision': 'no_swap_available',
                  'selected_preferred': None, 'removed_candidate_id': None, 'added_candidate_id': None,
                  'delta': {}}
        if rival is None:
            return result
        current_metrics, = score_batch([selected])
        current_rank = (*current_metrics, tuple(-priority[i] for i in selected))
        deciding_index = next(i for i, (a, b) in enumerate(zip(current_rank, rival_rank)) if a != b)
        rival_metrics = describe(rival)
        selected_ids, rival_ids = selected_metrics['selected_ids'], rival_metrics['selected_ids']
        delta = {key: selected_metrics[key] - rival_metrics[key] for key in rank_fields
                 if selected_metrics.get(key) is not None and rival_metrics.get(key) is not None}
        if 'weighted_contributions' in selected_metrics:
            delta['weighted_contributions'] = {
                key: selected_metrics['weighted_contributions'][key] - rival_metrics['weighted_contributions'][key]
                for key in KEYS
            }
        result.update(rival=rival_metrics, decision=rank_fields[deciding_index], selected_preferred=current_rank > rival_rank,
                      removed_candidate_id=next(site for site in selected_ids if site not in rival_ids),
                      added_candidate_id=next(site for site in rival_ids if site not in selected_ids),
                      delta=delta)
        return result

    @staticmethod
    def _covered_by_sets(reach, combinations):
        covered = reach[combinations[:, 0]]
        for column in combinations.T[1:]:
            np.logical_or(covered, reach[column], out=covered)
        return covered

    @staticmethod
    def _comparison_portfolios(rows, reference_row_id):
        cross_rows = {row['id']: row for row in rows}
        portfolios = {}
        for role, row_id in (('current', reference_row_id), ('robust', 'robust')):
            if row_id is None:
                continue
            selected_ids = cross_rows[row_id]['selected_ids']
            portfolio = portfolios.setdefault(frozenset(selected_ids), {
                'row_id': row_id, 'roles': [], 'selected_ids': selected_ids,
            })
            portfolio['roles'].append(role)
        return list(portfolios.values())

    @classmethod
    def _outage_audit(cls, context, time_matrices, threshold, rows, reference_row_id):
        """Evaluate the original sets after one hub closes, with all other inputs fixed."""
        portfolios = cls._comparison_portfolios(rows, reference_row_id)
        weights = context['demand_weights']
        weight_total = float(weights.sum())
        origin_ids = [str(demand['id']) for demand in context['demands']]
        candidate_index = {candidate['id']: i for i, candidate in enumerate(context['candidates'])}
        for portfolio in portfolios:
            selected_ids = portfolio['selected_ids']
            columns = [candidate_index[site] for site in selected_ids]
            events = []
            for condition in NAMES:
                reach = time_matrices[condition][:, columns] <= threshold
                reachable_hubs = reach.sum(axis=1)
                covered = reachable_hubs > 0
                served_by_one = reachable_hubs == 1
                baseline_count = int(covered.sum())
                baseline_pct = 100 * float((weights * covered).sum()) / weight_total
                for index, site in enumerate(selected_ids):
                    lost = served_by_one & reach[:, index]
                    lost_indices = np.flatnonzero(lost)
                    retained_pct = 100 * float((weights * (covered & ~lost)).sum()) / weight_total
                    events.append({
                        'candidate_id': site, 'condition': condition,
                        'baseline_covered_sample_points': baseline_count,
                        'retained_covered_sample_points': baseline_count - len(lost_indices),
                        'lost_sample_points': len(lost_indices),
                        'baseline_weighted_coverage_pct': baseline_pct,
                        'retained_weighted_coverage_pct': retained_pct,
                        'weighted_coverage_loss_pp': 100 * float((weights * lost).sum()) / weight_total,
                        'lost_origin_ids': ([origin_ids[i] for i in lost_indices]
                                            if len(lost_indices) <= MAX_AUDIT_ORIGIN_IDS else None),
                    })
            portfolio['events'] = events
            portfolio['worst_event'] = min(events, key=lambda event: (
                event['retained_weighted_coverage_pct'], event['retained_covered_sample_points'],
                -event['weighted_coverage_loss_pp']))
            portfolio['largest_loss_event'] = max(events, key=lambda event: (
                event['weighted_coverage_loss_pp'], event['lost_sample_points'],
                -event['retained_weighted_coverage_pct']))
        return {
            'model': 'single_selected_hub_unavailable', 'conditions': list(NAMES), 'threshold_min': threshold,
            'total_sample_points': len(origin_ids), 'total_sample_weight': weight_total,
            'portfolios': portfolios,
        }

    def _expansion_audit(self, context, time_matrices, threshold, rows, reference_row_id):
        """Rank every feasible one-site addition with the original sites held fixed."""
        portfolios = self._comparison_portfolios(rows, reference_row_id)
        cross_rows = {row['id']: row for row in rows}
        candidates = context['candidates']
        candidate_index = {candidate['id']: i for i, candidate in enumerate(candidates)}
        origin_ids = [str(demand['id']) for demand in context['demands']]
        weights = context['demand_weights']
        weight_total = float(weights.sum())
        reach = {condition: time_matrices[condition].T <= threshold for condition in NAMES}
        eligible = context.get('station_buffer_eligible')

        for portfolio in portfolios:
            existing = [candidate_index[site] for site in portfolio['selected_ids']]
            remaining = [i for i in range(len(candidates)) if i not in existing]
            current = cross_rows[portfolio['row_id']]
            baseline = {key: current[key] for key in ('scenarios', 'worst_weighted_coverage_pct', 'worst_conditions')}
            portfolio.update(baseline=baseline, alternatives=[], candidates_examined=0)
            if len(existing) >= MAX_HUB_COUNT:
                portfolio['status'] = 'hub_limit_reached'
                continue
            if not remaining:
                portfolio['status'] = 'no_remaining_candidates'
                continue

            new_reach, coverage = {}, {}
            for condition, mask in reach.items():
                covered = mask[existing].any(axis=0)
                new_reach[condition] = mask[remaining] & ~covered
                coverage[condition] = 100 * ((mask[remaining] | covered) * weights).sum(axis=1) / weight_total
            worst = np.minimum.reduce(list(coverage.values()))
            ordered = sorted(range(len(remaining)), key=lambda i: (
                -int(eligible[remaining[i]]) if eligible is not None else 0,
                -worst[i], str(candidates[remaining[i]]['id'])))
            portfolio.update(status='ready', candidates_examined=len(remaining))

            for rank, i in enumerate(ordered[:MAX_EXPANSION_ALTERNATIVES], 1):
                candidate = candidates[remaining[i]]
                scenarios = {}
                for condition in NAMES:
                    base = baseline['scenarios'][condition]
                    new_indices = np.flatnonzero(new_reach[condition][i])
                    coverage_pct = float(coverage[condition][i])
                    scenarios[condition] = {
                        'baseline_covered_sample_points': base['covered_sample_points'],
                        'covered_sample_points': base['covered_sample_points'] + len(new_indices),
                        'newly_covered_sample_points': len(new_indices),
                        'baseline_weighted_coverage_pct': base['weighted_coverage_pct'],
                        'weighted_coverage_pct': coverage_pct,
                        'weighted_coverage_gain_pp': coverage_pct - base['weighted_coverage_pct'],
                        'newly_covered_origin_ids': ([origin_ids[j] for j in new_indices]
                                                    if len(new_indices) <= MAX_AUDIT_ORIGIN_IDS else None),
                    }
                worst_pct = float(worst[i])
                portfolio['alternatives'].append({
                    'rank': rank, 'added_candidate_id': candidate['id'],
                    'selected_ids': [*portfolio['selected_ids'], candidate['id']],
                    'added_candidate_station_status': candidate.get('station_buffer_500m', {}).get('status'),
                    'added_candidate_outside_eligible': bool(eligible[remaining[i]]) if eligible is not None else None,
                    'worst_weighted_coverage_pct': worst_pct,
                    'worst_weighted_coverage_gain_pp': worst_pct - baseline['worst_weighted_coverage_pct'],
                    'worst_conditions': [condition for condition in NAMES if coverage[condition][i] == worst_pct],
                    'scenarios': scenarios,
                })
        return {
            'model': 'add_one_site_keep_existing', 'conditions': list(NAMES), 'threshold_min': threshold,
            'total_sample_points': len(origin_ids), 'total_sample_weight': weight_total,
            'max_hub_count': MAX_HUB_COUNT, 'prefer_outside_station_500m': eligible is not None,
            'portfolios': portfolios,
        }

    def _fixed_site_comparison(self, context, time_matrices, threshold, hub_count, benchmarks=()):
        candidate_ids = [candidate['id'] for candidate in context['candidates']]
        weights = context['demand_weights']
        weight_total = float(weights.sum())
        reach = {condition: (time_matrices[condition].T <= threshold) for condition in NAMES}
        eligible = set_station_buffer_reach(
            context, np.logical_and.reduce([mask.any(axis=1) for mask in reach.values()]), 'all_scenarios')

        def worst_weighted_mass(combinations):
            return np.minimum.reduce([
                (self._covered_by_sets(mask, combinations) * weights).sum(axis=1)
                for mask in reach.values()
            ])

        # ID order gives equal objective values a stable tie-break even when
        # the source candidates arrive in a different order.
        ordered_columns = tuple(sorted(range(len(candidate_ids)), key=lambda i: str(candidate_ids[i])))
        chunk_size = max(1, min(2048, 262_144 // len(weights)))
        def score_batch(batch):
            columns = np.asarray(batch, dtype=int)
            mass = worst_weighted_mass(columns)
            if eligible is not None:
                return ((int(count), float(value)) for count, value in zip(eligible[columns].sum(axis=1), mass))
            return ((float(value),) for value in mass)

        best_columns, search, mean_value = self._search_sets(
            ordered_columns, hub_count, score_batch, chunk_size, int(eligible is not None))

        def row(row_id, name, columns):
            scenarios = {}
            for condition, mask in reach.items():
                covered = self._covered_by_sets(mask, np.asarray([columns], dtype=int))[0]
                covered_weight = float((covered * weights).sum())
                scenarios[condition] = {
                    'covered_sample_points': int(covered.sum()),
                    'total_sample_points': len(weights),
                    'sample_coverage_pct': 100 * float(covered.mean()),
                    'weighted_coverage_pct': 100 * covered_weight / weight_total,
                    'covered_sample_weight': covered_weight,
                    'total_sample_weight': weight_total,
                }
                if context.get('demand_weight_basis', {}).get('priority'):
                    scenarios[condition]['covered_priority_origin_count'] = int(
                        (covered & context['priority_origins']).sum())
                    scenarios[condition]['covered_qualifying_origin_count'] = int(
                        (covered & context['qualifying_origins']).sum())
            weighted_rates = [value['weighted_coverage_pct'] for value in scenarios.values()]
            sample_rates = [value['sample_coverage_pct'] for value in scenarios.values()]
            worst = min(weighted_rates)
            station = station_buffer_preference(context, columns)
            return {'id': row_id, 'name': name, 'selected_ids': [candidate_ids[i] for i in columns],
                    'scenarios': scenarios, 'worst_weighted_coverage_pct': worst,
                    'mean_weighted_coverage_pct': sum(weighted_rates) / len(weighted_rates),
                    'worst_sample_coverage_pct': min(sample_rates),
                    'mean_sample_coverage_pct': sum(sample_rates) / len(sample_rates),
                    'worst_conditions': [condition for condition, value in scenarios.items()
                                         if value['weighted_coverage_pct'] == worst],
                    **({'station_buffer_preference': station} if station else {})}

        def describe(columns):
            values = row(None, None, columns)
            return {'selected_ids': values['selected_ids'],
                    'eligible_outside_count': values.get('station_buffer_preference', {}).get('selected_eligible_count'),
                    'objective_score': values['worst_weighted_coverage_pct'],
                    **{key: values[key] for key in ('scenarios', 'worst_conditions', 'worst_weighted_coverage_pct',
                                                    'mean_weighted_coverage_pct')}}

        index = {candidate_id: i for i, candidate_id in enumerate(candidate_ids)}
        rows = [row(row_id, name, tuple(index[candidate_id] for candidate_id in selected))
                for row_id, name, selected in benchmarks]
        robust_row = row('robust', '강건 고정', best_columns)
        rows.append(robust_row)
        ranked_coverage = 100 * search.pop('best_objective_value') / weight_total
        recomputed_coverage = robust_row['worst_weighted_coverage_pct']
        station = robust_row.get('station_buffer_preference')
        rank_fields = (('eligible_outside_count',) if eligible is not None else ()) + (
            'worst_weighted_coverage_pct', 'candidate_id_tie_break')
        metadata = {
            **search, 'threshold_min': threshold,
            'total_sample_points': len(weights), 'demand_mode': context['demand_mode'],
            'demand_weight_basis': context.get('demand_weight_basis', {}),
            'available_social_metrics': context['available_social_metrics'],
            'missing_social_metrics': context['missing_social_metrics'],
            'weight_total': weight_total,
            'objective': ('verified_outside_500m_then_maximin_weighted_sample_coverage' if station
                          else 'maximin_weighted_sample_coverage'),
            'formula': ('세 기후조건에서 모두 표본에 도달할 수 있는 역 500m 밖 거점 수를 먼저 최대화. 이후 ' + ROBUST_FORMULA
                        if station else ROBUST_FORMULA), 'conditions': list(NAMES),
            'tie_break': 'lexicographic_candidate_ids',
            'selection_audit': {'metric': 'worst_weighted_coverage_pct', 'selected': ranked_coverage,
                                'recomputed': recomputed_coverage,
                                'matches': math.isclose(ranked_coverage, recomputed_coverage, rel_tol=1e-12, abs_tol=1e-12)},
            'selection_evidence': self._site_swap_evidence(
                best_columns, ordered_columns, score_batch, chunk_size, rank_fields, describe, search['verified']),
        }
        if benchmarks:
            metadata['gain_vs_normal_pp'] = (
                robust_row['worst_weighted_coverage_pct'] - rows[0]['worst_weighted_coverage_pct'])
            if station:
                metadata['gain_vs_normal_note'] = '역 500m 밖 우선순위를 적용한 결과의 도달률 차이로 음수일 수 있습니다.'
        single_scores = np.empty(len(candidate_ids), dtype=float)
        for start in range(0, len(candidate_ids), chunk_size):
            stop = min(start + chunk_size, len(candidate_ids))
            single_scores[start:stop] = worst_weighted_mass(np.arange(start, stop).reshape(-1, 1)) / weight_total
        mean_score_pct = 100 * mean_value / weight_total
        return {'rows': rows, **metadata}, single_scores, mean_score_pct

    @staticmethod
    def _score_sets(c, matrix, threshold, combinations):
        nearest = matrix[:, combinations].min(axis=2)
        covered = nearest <= threshold
        q, gap = c['demand_weights'], c['gap_weights']
        comp = {'demand': (q[:, None] * covered).sum(axis=0) / q.sum(),
                'access_gap': ((gap[:, None] * covered).sum(axis=0) / gap.sum()
                               if gap.sum() else np.zeros(len(combinations))),
                'slope': c['slope_quality'][combinations].mean(axis=1),
                'price': c['price_quality'][combinations].mean(axis=1),
                'vehicle': c['vehicle_quality'][combinations].mean(axis=1)}
        scores = sum(c['weights'][key] * value for key, value in comp.items())
        counts = covered.sum(axis=0)
        total_q = (q[:, None] * covered).sum(axis=0)
        sums = (np.where(covered, nearest, 0) * q[:, None]).sum(axis=0)
        means = np.divide(sums, total_q, out=np.full(len(combinations), np.inf), where=total_q > 0)
        return scores, counts, means, comp

    def _scenario_selection(self, context, matrix, threshold, hub_count, *, with_evidence=False):
        eligible = set_station_buffer_reach(context, np.any(matrix <= threshold, axis=0), 'current_condition')

        def score_batch(batch):
            columns = np.asarray(batch, dtype=int)
            scores, counts, means, _ = self._score_sets(context, matrix, threshold, columns)
            base = ((float(score), int(count), -float(mean)) for score, count, mean in zip(scores, counts, means))
            if eligible is not None:
                return ((int(count), *metrics) for count, metrics in zip(eligible[columns].sum(axis=1), base))
            return base

        chunk_size = max(1, min(2048, 262_144 // (matrix.shape[0] * hub_count)))
        ordered_columns = tuple(range(matrix.shape[1]))
        selected, search, mean = self._search_sets(ordered_columns, hub_count, score_batch, chunk_size,
                                                   int(eligible is not None))
        if with_evidence:
            def describe(columns):
                scores, counts, means, components = self._score_sets(context, matrix, threshold, np.asarray([columns]))
                return {'selected_ids': [context['candidates'][i]['id'] for i in columns],
                        'eligible_outside_count': int(eligible[list(columns)].sum()) if eligible is not None else None,
                        'objective_score': 100 * float(scores[0]), 'covered_sample_points': int(counts[0]),
                        'mean_covered_cost': _finite(means[0]),
                        'component_scores': {key: 100 * float(values[0]) if key not in context['excluded_criteria'] else None
                                             for key, values in components.items()},
                        'weighted_contributions': {key: 100 * context['weights'][key] * float(values[0])
                                                   for key, values in components.items()}}

            rank_fields = (('eligible_outside_count',) if eligible is not None else ()) + (
                'objective_score', 'covered_sample_points', 'mean_covered_cost', 'candidate_order_tie_break')
            search['selection_evidence'] = self._site_swap_evidence(
                selected, ordered_columns, score_batch, chunk_size, rank_fields, describe, search['verified'])
        return selected, search, mean

    def optimize(self, gis, ai, payload):
        with self._lock:
            return self._optimize(gis, ai, payload)

    def _optimize(self, gis, ai, payload, *, with_evidence=True):
        area = payload.get('area_id', 'dongjak')
        support = self.support(gis, area)
        strategy = payload.get('selection_strategy', 'scenario')
        is_robust = strategy == 'robust'
        # Reuse only observed demand and site qualities. Costs below are evaluated
        # separately in their explicit unit; no minute values enter metre fields.
        # Load observations before applying request weights. A regional area
        # may lack the legacy rail-buffer measure but have a valid time-based
        # transit gap after its bus stops have been matched to the walk graph.
        demand_only = {key: float(key == 'demand') for key in KEYS}
        requested_weights = {**DEFAULT_WEIGHTS, **(payload.get('weights') or {})}
        c = ai._prepare_context({'area_id': area, 'condition': 'normal', 'mobility': 'standard', 'weights': demand_only,
                                 **{key: payload[key] for key in DEMAND_WEIGHT_OPTIONS if key in payload},
                                 'prefer_outside_station_500m': payload.get('prefer_outside_station_500m', False)})
        raw = c['raw']; demands, candidates = c['demands'], c['candidates']
        m = len(candidates); k = int(payload.get('hub_count', 1))
        self._combination_count(m, k)
        mode = 'time' if is_robust else payload.get('travel_mode', 'time')
        threshold = float(payload.get('threshold_min', 10) if mode == 'time' else payload.get('radius_m', 500))
        robust = None
        if is_robust:
            time_matrices = self._scenario_times(gis, payload, support, raw)
            fixed, robust_single_scores, robust_mean = self._fixed_site_comparison(c, time_matrices, threshold, k)
            robust = {**fixed.pop('rows')[0], **fixed}
        network = self._network(gis, payload, support, raw)
        matrix = network['time' if mode == 'time' else 'distance']
        transit_mode = payload.get('transit_mode', 'rail')
        transit_times = network['transit_times' if transit_mode == 'combined' else 'rail_times']
        gap_label = '역 500m 면적공백'
        if transit_mode == 'combined':
            available = bool(support.get('availability', {}).get('bus_stops', {}).get('available'))
            if available:
                cutoff = float(payload.get('transit_walk_min', 5))
                gaps = np.asarray([network['transit_times'].get(d['node_id'], math.inf) > cutoff for d in demands])
                c['gap_weights'] = c['demand_weights'] * gaps
                if c['gap_weights'].sum() > 0:
                    c['excluded_criteria'].pop('access_gap', None)
                else:
                    c['excluded_criteria']['access_gap'] = '현재 표본에 설정 시간 밖의 역·정류장 공백이 없음'
                gap_label = f'역·버스정류소 {cutoff:g}분 보행망 공백'
            else:
                c['excluded_criteria']['access_gap'] = '해당 지역 버스정류소 자료 미확보'
        configured_weights = demand_only if is_robust else requested_weights
        active = {key: (0 if key in c['excluded_criteria'] else configured_weights[key]) for key in KEYS}
        total = sum(active.values())
        if total <= 0:
            raise NoObservedCriteriaError('확보된 자료의 평가 비중을 한 항목 이상 설정하세요.')
        c['weights'] = {key: value / total for key, value in active.items()}
        priority = c['demand_weight_basis'].get('priority')
        if priority:
            priority['used_in_objective'] = bool(priority['weighted_origin_count'] and (active['demand'] or active['access_gap']))
        for key in KEYS:
            c['criterion_availability'][key].update(available=key not in c['excluded_criteria'],
                used=active[key] > 0, effective_weight=c['weights'][key], requested_weight=requested_weights[key],
                reason=c['excluded_criteria'].get(key))
        c['criterion_availability']['access_gap']['label'] = gap_label
        if robust is not None:
            columns = {candidate['id']: i for i, candidate in enumerate(candidates)}
            selected_columns = tuple(columns[candidate_id] for candidate_id in robust['selected_ids'])
            search = {key: robust[key] for key in ('algorithm', 'verified', 'combinations_total', 'combinations_checked',
                                                  'tied_best_count', 'tied_best_checked_count')}
            mean_score = robust_mean
        else:
            selected_columns, search, mean_value = self._scenario_selection(
                c, matrix, threshold, k, with_evidence=with_evidence)
            mean_score = 100 * mean_value
        chosen = np.asarray(selected_columns, dtype=int)
        chosen_ids = [candidates[j]['id'] for j in chosen]
        station = station_buffer_preference(c, chosen)
        eligible = c.get('station_buffer_eligible', np.zeros(m, dtype=bool))
        scores, _, _, components = self._score_sets(c, matrix, threshold, chosen.reshape(1, -1))
        best_score = robust['worst_weighted_coverage_pct'] if robust is not None else 100 * float(scores[0])
        objective_score = best_score if robust is not None else round(best_score, 6)
        nearest = matrix[:, chosen].min(axis=1); covered = nearest <= threshold
        assignment = np.argmin(matrix[:, chosen], axis=1)
        if robust is not None:
            single_scores = robust_single_scores
            ranking = sorted(range(m), key=lambda j: (-int(eligible[j]), -single_scores[j], str(candidates[j]['id'])))
        else:
            singles = np.arange(m).reshape(-1, 1)
            single_scores, single_counts, _, _ = self._score_sets(c, matrix, threshold, singles)
            ranking = sorted(range(m), key=lambda j: (-int(eligible[j]), -single_scores[j], -single_counts[j], j))
        ranks = {j: i + 1 for i, j in enumerate(ranking)}
        all_candidates = []
        for j, candidate in enumerate(candidates):
            item = deepcopy(candidate); inside = matrix[:, j] <= threshold
            times = network['time' if mode == 'time' else 'distance_path_time'][:, j][inside]
            times = times[np.isfinite(times)]
            item.update(single_score=round(100 * float(single_scores[j]), 6), single_rank=ranks[j], rank=ranks[j],
                        covered_sample_points=int(inside.sum()), covered_sample_count=int(inside.sum()),
                        timed_covered_sample_points=len(times),
                        mean_covered_time_min=_finite(times.mean()) if len(times) else None)
            item.setdefault('metrics', {}).update(
                nearest_transit_time_min=_finite(transit_times.get(candidate['node_id'])),
                nearest_heat_shelter_time_min=_finite(network['heat_times'].get(candidate['node_id'])),
                nearest_cold_shelter_time_min=_finite(network['cold_times'].get(candidate['node_id'])),
                covered_sample_points=item['covered_sample_points'], mean_covered_time_min=item['mean_covered_time_min'])
            all_candidates.append(item)
        connections, origin_features, assigned_times, assigned_lengths = [], [], [], []
        paths = network['time_paths' if mode == 'time' else 'distance_paths']
        graph = network['graph']
        distance_graph = network['distance_graph']
        for i, demand in enumerate(demands):
            j = int(chosen[int(assignment[i])]); candidate = candidates[j]
            path = paths.get((demand['id'], candidate['id']))
            time_min = (sum(graph[u][v]['time_min'] for u, v in zip(path, path[1:]))
                        if path and all(graph.has_edge(u, v) for u, v in zip(path, path[1:])) else None)
            distance_m = sum(distance_graph[u][v]['length_m'] for u, v in zip(path, path[1:])) if path else None
            properties = {'id': demand['id'], 'name': demand.get('name'), 'covered': bool(covered[i]),
                          'candidate_id': candidate['id'] if path else None, 'travel_time_min': time_min,
                          'network_distance_m': distance_m, 'population': None,
                          'sample_weight': float(c['demand_weights'][i]),
                          'transit_time_min': _finite(transit_times.get(demand['node_id']))}
            if priority:
                properties.update(priority_weighted=bool(c['priority_origins'][i]),
                                  priority_qualifying=bool(c['qualifying_origins'][i]))
            origin_features.append({'type': 'Feature', 'geometry': {'type': 'Point',
                'coordinates': [demand['lon'], demand['lat']]}, 'properties': properties})
            if covered[i] and path:
                if time_min is not None:
                    assigned_times.append(time_min)
                assigned_lengths.append(distance_m)
                coords = [[graph.nodes[n]['lon'], graph.nodes[n]['lat']] for n in path]
                if len(coords) == 1:
                    coords.append(coords[0].copy())
                connections.append({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates': coords},
                    'properties': {'demand_id': demand['id'], 'candidate_id': candidate['id'],
                                   'travel_time_min': time_min, 'length_m': distance_m, 'condition': payload.get('condition', 'normal')}})
        blocked = []
        for u, v, a in gis.walk.edges(data=True):
            if graph.has_edge(u, v) or graph.has_edge(v, u):
                continue
            z1, z2 = gis.walk.nodes[u].get('elevation_m'), gis.walk.nodes[v].get('elevation_m')
            if z1 is None or z2 is None:
                continue
            n1, n2 = gis.walk.nodes[u], gis.walk.nodes[v]
            blocked.append({'type': 'Feature', 'geometry': {'type': 'LineString', 'coordinates':
                [[n1['lon'], n1['lat']], [n2['lon'], n2['lat']]]}, 'properties': {'reason': '설정한 이동·기후 경로 조건'}})
        unit = 'min' if mode == 'time' else 'm'
        price_scope = {'county': '시군구', 'legal_dong': '법정동'}.get(c['price_weight_basis']['source_granularity'], '지역')
        validation = {**search, 'requested_algorithm': payload.get('algorithm', 'exact')}
        validation.pop('best_objective_value', None)
        selection_evidence = robust['selection_evidence'] if robust is not None else validation.pop('selection_evidence', None)
        assumptions = list(network['metadata'].get('assumptions', [])) + [
            '시설 접근시간은 표본 도로노드에서 시설 대표좌표의 최근접 보행노드까지 계산한다(스냅 200m 이내).',
            '시설 대표좌표와 스냅된 도로노드 사이의 접속시간은 포함하지 않으므로 실제 출입구까지의 도착시간이 아니다.',
            '버스·쉼터 위치는 공개 자료의 지정 위치이며 실제 운행 간격·잔여좌석·당일 개방 및 이용자격을 보장하지 않는다.',
            '쉼터 최근접 시간은 지정 위치까지의 거리 참고이며 누구나 입실할 수 있는 보호권역으로 해석하지 않는다.',
            '도달률의 분모는 주거도로 출발 표본점이며 실제 주민 수나 인구 도달률이 아니다.',
            f'가격은 {price_scope} 아파트 매매 중위 단위가격의 역방향 상대점수이며 실제 유휴공간 임대료·소득을 뜻하지 않는다.']
        assumptions.extend(support.get('metadata', {}).get('limitations', []))
        if not search['verified']:
            assumptions.append('조합이 50,000개를 넘어 순차 추가 후 한 자리씩 교체하여 개선한 탐색 결과다.')
        if c['demand_mode'] == 'county_weighted':
            assumptions.append('같은 연도와 출처의 시군구 지표로 기본 사회가중치를 계산한다.')
        if priority and priority['used_in_objective']:
            assumptions.append(f'관측된 행정동 사회지표가 높고 관측된 법정동 가격이 낮은 구역의 출발점에는 표본 가중치를 {priority["multiplier"]:g}배 적용한다. 행정동에 고령자료만 있는 곳의 사회지표는 고령 비율이다.')
        if station:
            assumptions.append('표본에 도달할 수 있고 역 대표좌표에서 직선거리 500m 밖임이 확인된 거점 수를 먼저 최대화한다. 그 수가 같은 조합끼리 기존 평가점수를 비교한다.')
            if is_robust:
                assumptions.append('강건 모형의 역 500m 밖 우선 후보는 평상시·폭염·결빙 모두에서 표본에 도달할 수 있는 지점이다.')
        if robust is not None:
            validation.update(objective=robust['objective'], conditions=robust['conditions'],
                              tied_best_count=robust['tied_best_count'])
            assumptions.append('거점은 세 기후조건에 고정한다. 지도와 경로의 도달수는 현재 표시 기후조건에서 계산한다.')
            assumptions.append('강건 목적함수에는 복합평가 비중을 적용하지 않으며, 도달률에 동일한 출발 표본 가중치를 사용한다.')
        return {
            'selected': [all_candidates[j] for j in chosen], 'candidates': all_candidates, 'selected_ids': chosen_ids,
            'objective_score': objective_score,
            'component_scores': {key: round(100 * float(values[0]), 6) if key not in c['excluded_criteria'] else None for key, values in components.items()},
            'weighted_contributions': {key: 100 * c['weights'][key] * float(components[key][0]) for key in KEYS},
            'weights': c['weights'], 'effective_weights': c['weights'], 'requested_weights': requested_weights,
            'criterion_availability': c['criterion_availability'], 'excluded_criteria': c['excluded_criteria'],
            'demand_mode': c['demand_mode'], 'demand_weight_basis': c['demand_weight_basis'],
            **({'station_buffer_preference': station} if station else {}),
            'price_weight_basis': c['price_weight_basis'], 'validation': validation,
            **({'selection_evidence': selection_evidence} if selection_evidence else {}),
            'history': [{'generation': 0, 'best': best_score, 'mean': mean_score}],
            **({'robust': robust} if robust is not None else {}),
            'travel_mode': mode, 'threshold_min': payload.get('threshold_min', 10),
            'coverage': _fc(origin_features), 'connections': _fc(connections),
            'analysis_layers': {'origins': _fc(origin_features), 'restricted_edges': _fc(blocked)},
            'coverage_metrics': {'covered_sample_points': int(covered.sum()), 'total_sample_points': len(demands),
                'sample_coverage_pct': round(100 * covered.mean(), 4),
                'unreachable_sample_points': int((~np.isfinite(nearest)).sum()),
                'outside_threshold_sample_points': int((np.isfinite(nearest) & ~covered).sum()),
                'timed_covered_sample_points': len(assigned_times),
                'mean_covered_time_min': float(np.mean(assigned_times)) if assigned_times else None,
                'mean_covered_network_distance_m': float(np.mean(assigned_lengths)) if assigned_lengths else None,
                **({'covered_priority_origin_count': int((covered & c['priority_origins']).sum()),
                    'covered_qualifying_origin_count': int((covered & c['qualifying_origins']).sum())}
                   if priority else {})},
            'summary': f'{m}개 후보 중 {k}개 · 출발 표본 {len(demands)}개 중 {int(covered.sum())}개 · {threshold:g}{"분" if unit == "min" else "m"}',
            'method': {'algorithm': search['algorithm'], 'unit': unit, 'selection_strategy': strategy,
                'scope': ('세 기후조건을 고려한 연중 고정 강건입지' if is_robust
                          else '현재 후보집합의 복합가중 최대커버링형 입지–배분'),
                'reach_threshold': threshold, 'condition': payload.get('condition', 'normal'),
                'demand_weight_basis': c['demand_weight_basis'],
                'price_weight_basis': c['price_weight_basis'],
                'mobility': payload.get('mobility', 'standard'), 'settings': network['metadata'].get('settings', self._settings(payload)),
                'transit_mode': transit_mode, 'access_gap_definition': gap_label,
                'facility_reference': 'nearest_graph_node_within_200m_without_connector_time',
                'formula': (robust['formula'] if is_robust
                            else '표본별 가장 가까운 선정 거점에 한 번 배분한 도달편익과 거점 적합도의 가중합'),
                **({'component_score_scope': 'current_display_condition_diagnostics'} if is_robust else {}),
                'sampling': '주거도로 노드의 공간분산 출발 표본, 기본 가중치 1; 개인·가구 인구배분 없음',
                'model_reference': network['metadata'].get('method', {}),
                'non_discriminating_criteria': [key for key, values in (
                    ('slope', c['slope_quality']), ('price', c['price_quality']),
                    ('vehicle', c['vehicle_quality'])) if np.ptp(values) == 0],
                'price_direction': f'관측된 {price_scope} 아파트 단위가격이 낮을수록 상대점수가 높음'},
            'data_quality': network['metadata'].get('data_quality', {}),
            'network_stats': raw.get('network_stats', {}), 'assumptions': assumptions,
            'sources': list(raw.get('sources', [])) + list(support.get('sources', []))}

    @staticmethod
    def _row(name, result, **extra):
        m = result['coverage_metrics']
        search = {key: result['validation'][key] for key in SEARCH_AUDIT_KEYS}
        return {'name': name, 'selected_ids': result['selected_ids'], 'objective_score': result['objective_score'],
                'covered_sample_points': m['covered_sample_points'], 'total_sample_points': m['total_sample_points'],
                'coverage_pct': m['sample_coverage_pct'], 'mean_covered_time_min': m.get('mean_covered_time_min'),
                'unreachable_sample_points': m.get('unreachable_sample_points'),
                **({'station_buffer_preference': result['station_buffer_preference']}
                   if result.get('station_buffer_preference') else {}), **search, **extra}

    def compare(self, gis, ai, payload, *, verification_only=False):
        with self._lock:
            base = {**payload, 'travel_mode': 'time', 'selection_strategy': 'scenario'}
            area = base.get('area_id', 'dongjak')
            demand_options = {key: payload[key] for key in DEMAND_WEIGHT_OPTIONS if key in payload}
            context = ai._prepare_context({'area_id': area, 'condition': 'normal', 'mobility': 'standard',
                                           'weights': dict(demand=1, access_gap=0, slope=0, price=0, vehicle=0),
                                           **demand_options,
                                           'prefer_outside_station_500m': payload.get('prefer_outside_station_500m', False)})
            candidate_ids = {candidate['id'] for candidate in context['candidates']}
            hub_count = int(base.get('hub_count', 1))
            threshold = float(base.get('threshold_min', 10))
            reference = payload.get('reference_candidate_ids')
            if reference is not None and (
                    not isinstance(reference, (list, tuple)) or len(reference) != hub_count
                    or any(not isinstance(site, str) or site not in candidate_ids for site in reference)
                    or len(set(reference)) != hub_count):
                raise ValueError('비교할 현재 선정지는 같은 영역의 중복 없는 후보 ID여야 하며 설정한 거점 수와 같아야 합니다.')
            scenarios, scenario_evidence = [], {}
            for condition in NAMES:
                result = self._optimize(gis, ai, {**base, 'condition': condition})
                scenarios.append(self._row(NAMES[condition], result, condition=condition,
                                           settings=result['method']['settings']))
                scenario_evidence[condition] = result['selection_evidence']
                if condition == base.get('condition', 'normal'):
                    baseline = result
            time_matrices = self._scenario_times(gis, base, self.support(gis, area), context['raw'])
            benchmarks = [(f"{scenario['condition']}_fixed", scenario['name'] + ' 선정 고정', scenario['selected_ids'])
                          for scenario in scenarios]
            if reference is not None:
                benchmarks.append(('reference', '현재 선정 고정', reference))
            fixed, _, _ = self._fixed_site_comparison(context, time_matrices, threshold, hub_count, benchmarks)
            scenario_lookup = {scenario['condition']: scenario for scenario in scenarios}
            row_lookup = {row['id']: row for row in fixed['rows']}
            rows = []
            reference_matching_row_id = None
            for row_id in (*NAMES, 'robust'):
                scenario = scenario_lookup.get(row_id)
                measured = row_lookup[f'{row_id}_fixed' if scenario else row_id]
                selection = scenario if scenario else fixed
                if scenario:
                    selected_count = scenario['covered_sample_points']
                    recomputed_count = measured['scenarios'][row_id]['covered_sample_points']
                    audit = {'metric': 'covered_sample_points', 'selected': selected_count,
                             'recomputed': recomputed_count, 'matches': selected_count == recomputed_count}
                else:
                    audit = fixed['selection_audit']
                row = {**measured, 'id': row_id,
                       'selection_validation': {key: selection[key] for key in SEARCH_AUDIT_KEYS},
                       'selection_audit': audit,
                       'selection_evidence': scenario_evidence[row_id] if scenario else fixed['selection_evidence']}
                if scenario and scenario.get('station_buffer_preference'):
                    row['selection_station_buffer_preference'] = scenario['station_buffer_preference']
                rows.append(row)
                if reference is not None and set(reference) == set(row['selected_ids']) and reference_matching_row_id is None:
                    reference_matching_row_id = row_id
            reference_row_id = reference_matching_row_id
            if reference is not None and reference_matching_row_id is None:
                rows.append({**row_lookup['reference'], 'selection_validation': None})
                reference_row_id = 'reference'
            cross = {
                'conditions': list(NAMES), 'threshold_min': threshold, 'unit': 'min',
                'hub_count': hub_count, 'candidate_count': len(candidate_ids),
                'total_sample_points': fixed['total_sample_points'], 'weight_total': fixed['weight_total'],
                'demand_weight_basis': fixed['demand_weight_basis'],
                'mobility': base.get('mobility', 'standard'), 'transit_mode': base.get('transit_mode', 'rail'),
                'scenario_settings': {scenario['condition']: scenario['settings'] for scenario in scenarios},
                'reference_row_id': reference_row_id, 'reference_matching_row_id': reference_matching_row_id,
                'rows': rows,
                'outage': self._outage_audit(context, time_matrices, threshold, rows, reference_row_id),
                'expansion': self._expansion_audit(context, time_matrices, threshold, rows, reference_row_id),
            }
            fixed['rows'] = [row_lookup[key] for key in ('normal_fixed', 'ice_fixed', 'robust')]
            # Preserve labels consumed by existing comparisons.
            fixed['rows'][0]['name'] = '평상시 선정 고정'
            fixed['rows'][1]['name'] = '결빙 선정 고정'
            comparison = {'scenario_comparison': scenarios, 'cross_comparison': cross, 'fixed_site_comparison': fixed,
                          'method': baseline['method'], 'conditions': payload}
            if verification_only:
                return {**comparison, 'assumptions': baseline['assumptions']}
            presets = [('현재 비중', payload.get('weights') or dict(demand=.4, access_gap=.3, slope=.2, price=.1, vehicle=0)),
                       ('수요 우선', dict(demand=.7, access_gap=.15, slope=.1, price=.05, vehicle=0)),
                       ('교통 공백 우선', dict(demand=.3, access_gap=.5, slope=.15, price=.05, vehicle=0)),
                       ('저경사 우선', dict(demand=.3, access_gap=.2, slope=.45, price=.05, vehicle=0)),
                       ('거점 가격 항목 제외', dict(demand=.4, access_gap=.3, slope=.2, price=0, vehicle=0))]
            sensitivity = []
            for name, weights in presets:
                result = self._optimize(gis, ai, {**base, 'weights': weights}, with_evidence=False)
                sensitivity.append(self._row(name, result, weights=result['effective_weights'],
                    changed_hubs=len(set(baseline['selected_ids']) - set(result['selected_ids']))))
            legacy_name = f'기존 거리 {payload.get("radius_m", 500):g}m · 역 면적공백'
            try:
                legacy = ai.optimize({key: payload[key] for key in
                                      ('area_id', 'hub_count', 'radius_m', 'weights', 'prefer_outside_station_500m')
                                      if key in payload} | demand_options | {'algorithm': 'exact'})
                legacy_row = self._row(legacy_name, legacy)
            except NoObservedCriteriaError:
                legacy_row = {'name': legacy_name + ' · 자료 미확보', 'available': False, 'selected_ids': [],
                              'objective_score': None, 'covered_sample_points': None,
                              'total_sample_points': fixed['total_sample_points'], 'coverage_pct': None,
                              'mean_covered_time_min': None, 'unreachable_sample_points': None,
                              'algorithm': None, 'verified': False, 'combinations_total': fixed['combinations_total'],
                              'combinations_checked': 0}
            matched_distance = self._optimize(gis, ai, {**base, 'travel_mode': 'distance'}, with_evidence=False)
            distance_comparison = [legacy_row,
                                   self._row(f'현재 조건 거리 {payload.get("radius_m", 500):g}m', matched_distance),
                                   self._row(f'현재 조건 경사 보정 {payload.get("threshold_min", 10):g}분', baseline)]
            return {**comparison, 'sensitivity': sensitivity, 'distance_comparison': distance_comparison,
                    'assumptions': baseline['assumptions'] + ['거리 기준과 시간 기준은 서로 다른 임계조건의 비교이며 정확도 향상률이 아니다.',
                        '기존 거리 행은 종전 역 500m 면적공백 기준이다. 현재 조건 두 행은 교통공백·비중을 고정해 비교한다.',
                        '비중이 다른 행의 자체 점수를 개선효과로 비교하지 않으며 선정 위치와 동일 표본의 도달수를 비교한다.']}
