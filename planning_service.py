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
from pathlib import Path
import threading

import networkx as nx
import numpy as np
from scipy.spatial import cKDTree

from climate_accessibility import build_time_graph
from urban_support_data import get_support_layers


KEYS = ('demand', 'access_gap', 'slope', 'price', 'vehicle')
NAMES = {'normal': '평상시', 'heat': '폭염 속도 조건', 'ice': '결빙 경로 조건'}


def _features(value):
    return (value or {}).get('features', [])


def _finite(value):
    return float(value) if value is not None and math.isfinite(float(value)) else None


def _fc(features=()):
    return {'type': 'FeatureCollection', 'features': list(features)}


class PlanningService:
    def __init__(self):
        self._cache = OrderedDict()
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

    def _network(self, gis, payload, support, raw):
        settings = self._settings(payload)
        key = (id(gis), payload.get('condition', 'normal'), payload.get('mobility', 'standard'),
               json.dumps(settings, sort_keys=True))
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                return self._cache[key]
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
            distance_graph = (base if payload.get('condition', 'normal') == 'normal'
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
            while len(self._cache) > 2:
                self._cache.popitem(last=False)
            return result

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
        best = max(range(len(combinations)), key=lambda i: (float(scores[i]), int(counts[i]),
                   -float(means[i]), tuple(-int(j) for j in combinations[i])))
        return best, scores, counts, comp

    def optimize(self, gis, ai, payload):
        with self._lock:
            return self._optimize(gis, ai, payload)

    def _optimize(self, gis, ai, payload):
        area = payload.get('area_id', 'dongjak')
        support = self.support(gis, area)
        # Reuse only observed demand and site qualities. Costs below are evaluated
        # separately in their explicit unit; no minute values enter metre fields.
        base_payload = {key: payload[key] for key in ('area_id', 'weights') if key in payload}
        base_payload['condition'] = 'normal'; base_payload['mobility'] = 'standard'
        c = ai._prepare_context(base_payload)
        raw = c['raw']; demands, candidates = c['demands'], c['candidates']
        network = self._network(gis, payload, support, raw)
        mode = payload.get('travel_mode', 'time')
        threshold = float(payload.get('threshold_min', 10) if mode == 'time' else payload.get('radius_m', 500))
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
        active = {key: (0 if key in c['excluded_criteria'] else c['requested_weights'][key]) for key in KEYS}
        total = sum(active.values())
        if total <= 0:
            raise ValueError('확보된 자료의 평가 비중을 한 항목 이상 설정하세요.')
        c['weights'] = {key: value / total for key, value in active.items()}
        for key in KEYS:
            c['criterion_availability'][key].update(available=key not in c['excluded_criteria'],
                used=active[key] > 0, effective_weight=c['weights'][key], reason=c['excluded_criteria'].get(key))
        c['criterion_availability']['access_gap']['label'] = gap_label
        m = len(candidates); k = int(payload.get('hub_count', 1))
        if not 1 <= k <= min(3, m):
            raise ValueError('거점 수를 확인하세요.')
        if math.comb(m, k) > 50000:
            raise ValueError('시간 기반 전수 비교는 50,000조합 이하에서 지원합니다.')
        combinations = np.asarray(list(itertools.combinations(range(m), k)), dtype=int)
        best, scores, _, components = self._score_sets(c, matrix, threshold, combinations)
        chosen = combinations[best]; chosen_ids = [candidates[j]['id'] for j in chosen]
        nearest = matrix[:, chosen].min(axis=1); covered = nearest <= threshold
        assignment = np.argmin(matrix[:, chosen], axis=1)
        singles = np.arange(m).reshape(-1, 1)
        _, single_scores, single_counts, _ = self._score_sets(c, matrix, threshold, singles)
        ranking = sorted(range(m), key=lambda j: (-single_scores[j], -single_counts[j], j))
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
                          'transit_time_min': _finite(transit_times.get(demand['node_id']))}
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
        validation = {'verified': True, 'combinations_total': len(combinations), 'combinations_checked': len(combinations),
                      'algorithm': 'exact', 'requested_algorithm': payload.get('algorithm', 'exact')}
        assumptions = list(network['metadata'].get('assumptions', [])) + [
            '시설 접근시간은 표본 도로노드에서 시설 대표좌표의 최근접 보행노드까지 계산한다(스냅 200m 이내).',
            '시설 대표좌표와 스냅된 도로노드 사이의 접속시간은 포함하지 않으므로 실제 출입구까지의 도착시간이 아니다.',
            '버스·쉼터 위치는 공개 자료의 지정 위치이며 실제 운행 간격·잔여좌석·당일 개방 및 이용자격을 보장하지 않는다.',
            '쉼터 최근접 시간은 지정 위치까지의 거리 참고이며 누구나 입실할 수 있는 보호권역으로 해석하지 않는다.',
            '도달률의 분모는 주거도로 출발 표본점이며 실제 주민 수나 인구 도달률이 아니다.',
            '가격은 법정동 아파트 매매 중위 단위가격의 역방향 상대점수이며 실제 유휴공간 임대료·소득을 뜻하지 않는다.']
        assumptions.extend(support.get('metadata', {}).get('limitations', []))
        return {
            'selected': [all_candidates[j] for j in chosen], 'candidates': all_candidates, 'selected_ids': chosen_ids,
            'objective_score': round(100 * float(scores[best]), 6),
            'component_scores': {key: round(100 * float(values[best]), 6) if key not in c['excluded_criteria'] else None for key, values in components.items()},
            'weighted_contributions': {key: 100 * c['weights'][key] * float(components[key][best]) for key in KEYS},
            'weights': c['weights'], 'effective_weights': c['weights'], 'requested_weights': c['requested_weights'],
            'criterion_availability': c['criterion_availability'], 'excluded_criteria': c['excluded_criteria'],
            'demand_mode': c['demand_mode'], 'validation': validation,
            'history': [{'generation': 0, 'best': 100 * float(scores[best]), 'mean': 100 * float(scores.mean())}],
            'travel_mode': mode, 'threshold_min': payload.get('threshold_min', 10),
            'coverage': _fc(origin_features), 'connections': _fc(connections),
            'analysis_layers': {'origins': _fc(origin_features), 'restricted_edges': _fc(blocked)},
            'coverage_metrics': {'covered_sample_points': int(covered.sum()), 'total_sample_points': len(demands),
                'sample_coverage_pct': round(100 * covered.mean(), 4),
                'unreachable_sample_points': int((~np.isfinite(nearest)).sum()),
                'outside_threshold_sample_points': int((np.isfinite(nearest) & ~covered).sum()),
                'timed_covered_sample_points': len(assigned_times),
                'mean_covered_time_min': float(np.mean(assigned_times)) if assigned_times else None,
                'mean_covered_network_distance_m': float(np.mean(assigned_lengths)) if assigned_lengths else None},
            'summary': f'{m}개 후보 중 {k}개 · 출발 표본 {len(demands)}개 중 {int(covered.sum())}개 · {threshold:g}{"분" if unit == "min" else "m"}',
            'method': {'algorithm': 'exact', 'unit': unit, 'scope': '현재 후보집합의 복합가중 최대커버링형 입지–배분',
                'reach_threshold': threshold, 'condition': payload.get('condition', 'normal'),
                'mobility': payload.get('mobility', 'standard'), 'settings': network['metadata'].get('settings', self._settings(payload)),
                'transit_mode': transit_mode, 'access_gap_definition': gap_label,
                'facility_reference': 'nearest_graph_node_within_200m_without_connector_time',
                'formula': '표본별 가장 가까운 선정 거점에 한 번 배분한 도달편익과 거점 적합도의 가중합',
                'sampling': '주거도로 노드의 공간분산 출발 표본, 기본 가중치 1; 개인·가구 인구배분 없음',
                'model_reference': network['metadata'].get('method', {}),
                'non_discriminating_criteria': [key for key, values in (
                    ('slope', c['slope_quality']), ('price', c['price_quality']),
                    ('vehicle', c['vehicle_quality'])) if np.ptp(values) == 0],
                'price_direction': '관측된 법정동 아파트 단위가격이 낮을수록 상대점수 높음; 임대료 추정 아님'},
            'data_quality': network['metadata'].get('data_quality', {}),
            'network_stats': raw.get('network_stats', {}), 'assumptions': assumptions,
            'sources': list(raw.get('sources', [])) + list(support.get('sources', []))}

    @staticmethod
    def _row(name, result, **extra):
        m = result['coverage_metrics']
        return {'name': name, 'selected_ids': result['selected_ids'], 'objective_score': result['objective_score'],
                'covered_sample_points': m['covered_sample_points'], 'total_sample_points': m['total_sample_points'],
                'coverage_pct': m['sample_coverage_pct'], 'mean_covered_time_min': m.get('mean_covered_time_min'),
                'unreachable_sample_points': m.get('unreachable_sample_points'), **extra}

    def compare(self, gis, ai, payload):
        with self._lock:
            base = {**payload, 'travel_mode': 'time'}
            scenarios = []
            for condition in ['normal', 'heat', 'ice']:
                result = self._optimize(gis, ai, {**base, 'condition': condition})
                scenarios.append(self._row(NAMES[condition], result, condition=condition,
                                           settings=result['method']['settings']))
            baseline = self._optimize(gis, ai, base)
            presets = [('현재 비중', payload.get('weights') or dict(demand=.4, access_gap=.3, slope=.2, price=.1, vehicle=0)),
                       ('수요 우선', dict(demand=.7, access_gap=.15, slope=.1, price=.05, vehicle=0)),
                       ('교통 공백 우선', dict(demand=.3, access_gap=.5, slope=.15, price=.05, vehicle=0)),
                       ('저경사 우선', dict(demand=.3, access_gap=.2, slope=.45, price=.05, vehicle=0)),
                       ('가격 제외', dict(demand=.4, access_gap=.3, slope=.2, price=0, vehicle=0))]
            sensitivity = []
            for name, weights in presets:
                result = self._optimize(gis, ai, {**base, 'weights': weights})
                sensitivity.append(self._row(name, result, weights=result['effective_weights'],
                    changed_hubs=len(set(baseline['selected_ids']) - set(result['selected_ids']))))
            legacy = ai.optimize({key: payload[key] for key in ('area_id', 'hub_count', 'radius_m', 'weights') if key in payload} | {'algorithm': 'exact'})
            matched_distance = self._optimize(gis, ai, {**base, 'travel_mode': 'distance'})
            distance_comparison = [self._row(f'기존 거리 {payload.get("radius_m", 500):g}m · 역 면적공백', legacy),
                                   self._row(f'현재 조건 거리 {payload.get("radius_m", 500):g}m', matched_distance),
                                   self._row(f'현재 조건 경사 보정 {payload.get("threshold_min", 10):g}분', baseline)]
            return {'scenario_comparison': scenarios, 'sensitivity': sensitivity, 'distance_comparison': distance_comparison,
                    'method': baseline['method'], 'conditions': payload,
                    'assumptions': baseline['assumptions'] + ['거리 기준과 시간 기준은 서로 다른 임계조건의 비교이며 정확도 향상률이 아니다.',
                        '기존 거리 행은 종전 역 500m 면적공백 기준이다. 현재 조건 두 행은 교통공백·비중을 고정해 비교한다.',
                        '비중이 다른 행의 자체 점수를 개선효과로 비교하지 않으며 선정 위치와 동일 표본의 도달수를 비교한다.']}
