"""Check the added model through the same API used by the existing screen."""
from pathlib import Path
import math
import sys
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi.testclient import TestClient
from app import app
from planning_service import PlanningService


class PlanningAPIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client_context = TestClient(app)
        cls.client = cls.client_context.__enter__()
        cls.payload = dict(area_id='dongjak', hub_count=3, algorithm='exact',
                           travel_mode='time', threshold_min=10, transit_mode='combined',
                           ice_restriction='north_facing_steep')

    @classmethod
    def tearDownClass(cls):
        cls.client_context.__exit__(None, None, None)

    def test_public_launch_profile_and_favicon(self):
        health = self.client.get('/api/health')
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json()['ui_profile'], 'public')
        self.assertIn('multi_hub_selection', health.json()['features'])
        self.assertIn('robust_fixed_sites', health.json()['features'])
        favicon = self.client.get('/favicon.ico')
        if (ROOT / 'static/favicon.svg').is_file():
            self.assertEqual(favicon.status_code, 200)
        else:
            self.assertEqual(favicon.status_code, 204)
            self.assertEqual(favicon.content, b'')

    def test_legacy_default_remains_unchanged_and_missing_is_not_zero(self):
        legacy = self.client.post('/api/optimize', json={'hub_count': 3, 'algorithm': 'exact'}).json()
        self.assertEqual(legacy['selected_ids'], ['hub_01', 'hub_14', 'hub_16'])
        self.assertEqual(legacy['coverage_metrics']['covered_sample_points'], 5)
        self.assertEqual(self.client.get('/api/support/unknown').status_code, 404)

    def test_time_units_assignment_and_actual_route_lengths(self):
        response = self.client.post('/api/optimize', json=self.payload)
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        self.assertEqual(result['method']['unit'], 'min')
        self.assertEqual(result['validation']['combinations_checked'], 3276)
        self.assertEqual(result['coverage_metrics']['covered_sample_points'], 10)
        self.assertEqual(len(result['connections']['features']), 10)
        self.assertEqual(len({f['properties']['demand_id'] for f in result['connections']['features']}), 10)
        self.assertTrue(all(f['properties']['travel_time_min'] <= 10 for f in result['connections']['features']))
        self.assertTrue(all(f['properties']['length_m'] > 0 for f in result['connections']['features']))
        self.assertEqual(result['method']['access_gap_definition'], '역·버스정류소 5분 보행망 공백')
        self.assertIn('walking_function', result['method']['model_reference'])
        self.assertIn('vehicle', result['method']['non_discriminating_criteria'])
        self.assertTrue(all(f['properties']['population'] is None for f in result['coverage']['features']))
        self.assertGreater(result['data_quality']['excluded_arcs_by_reason']['missing_elevation'], 0)

    def test_comparison_reports_reselected_scenarios_and_real_sensitivity(self):
        response = self.client.post('/api/planning/compare', json={**self.payload, 'selection_strategy': 'robust'})
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        self.assertEqual([r['covered_sample_points'] for r in result['scenario_comparison']], [10, 9, 8])
        self.assertEqual([r['changed_hubs'] for r in result['sensitivity']], [0, 0, 1, 1, 0])
        self.assertEqual(len(result['distance_comparison']), 3)
        self.assertNotEqual(result['scenario_comparison'][0]['selected_ids'], result['scenario_comparison'][2]['selected_ids'])
        self.assertEqual(result['scenario_comparison'][1]['settings']['heat_speed_factor'], .8)
        fixed = result['fixed_site_comparison']
        self.assertEqual(fixed['combinations_checked'], 3276)
        self.assertEqual(fixed['combinations_total'], 3276)
        self.assertTrue(fixed['verified'])
        self.assertEqual(fixed['algorithm'], 'exact')
        self.assertEqual(fixed['threshold_min'], 10)
        self.assertEqual(fixed['total_sample_points'], 24)
        self.assertEqual(fixed['demand_mode'], 'social_weighted')
        self.assertAlmostEqual(fixed['weight_total'], 32.508024366347364)
        self.assertEqual(fixed['tied_best_count'], 1)
        normal, ice, robust = fixed['rows']
        self.assertEqual([r['id'] for r in fixed['rows']], ['normal_fixed', 'ice_fixed', 'robust'])
        self.assertEqual(normal['selected_ids'], ['hub_01', 'hub_13', 'hub_28'])
        self.assertEqual(ice['selected_ids'], ['hub_01', 'hub_16', 'hub_19'])
        self.assertEqual(robust['selected_ids'], ['hub_01', 'hub_13', 'hub_16'])
        counts = [[row['scenarios'][s]['covered_sample_points'] for s in ('normal', 'heat', 'ice')]
                  for row in fixed['rows']]
        self.assertEqual(counts, [[10, 9, 6], [10, 7, 8], [10, 8, 7]])
        self.assertEqual([row['worst_conditions'] for row in fixed['rows']], [['ice'], ['heat'], ['ice']])
        self.assertAlmostEqual(normal['worst_weighted_coverage_pct'], 29.60298496169611)
        self.assertAlmostEqual(ice['worst_weighted_coverage_pct'], 33.66, places=2)
        self.assertAlmostEqual(robust['worst_weighted_coverage_pct'], 35.597956, places=6)
        self.assertAlmostEqual(fixed['gain_vs_normal_pp'], 5.994971, places=6)
        cross = result['cross_comparison']
        self.assertEqual(cross['conditions'], ['normal', 'heat', 'ice'])
        self.assertEqual([row['id'] for row in cross['rows']], ['normal', 'heat', 'ice', 'robust'])
        for row in cross['rows']:
            self.assertTrue(row['selection_audit']['matches'])
            self.assertTrue(row['selection_validation']['verified'])
            self.assertEqual(row['selection_validation']['combinations_checked'], 3276)
            self.assertEqual(row['selection_evidence']['swaps_checked'], 3 * (28 - 3))
            values = [value['weighted_coverage_pct'] for value in row['scenarios'].values()]
            self.assertAlmostEqual(row['mean_weighted_coverage_pct'], sum(values) / 3)
            self.assertAlmostEqual(row['worst_weighted_coverage_pct'], min(values))
        self.assertEqual(cross['rows'][1]['scenarios']['heat']['covered_sample_points'], 9)
        outage = cross['outage']
        self.assertEqual(outage['total_sample_points'], 24)
        self.assertEqual(len(outage['portfolios']), 1)
        audit = outage['portfolios'][0]
        self.assertEqual(audit['roles'], ['robust'])
        self.assertEqual(audit['selected_ids'], robust['selected_ids'])
        self.assertEqual(len(audit['events']), 9)
        for event in audit['events']:
            baseline = robust['scenarios'][event['condition']]
            self.assertEqual(event['baseline_covered_sample_points'], baseline['covered_sample_points'])
            self.assertAlmostEqual(event['baseline_weighted_coverage_pct'], baseline['weighted_coverage_pct'])
            self.assertAlmostEqual(event['retained_weighted_coverage_pct'] + event['weighted_coverage_loss_pp'],
                                   baseline['weighted_coverage_pct'])
        expansion, = cross['expansion']['portfolios']
        self.assertEqual(expansion['roles'], ['robust'])
        self.assertEqual(expansion['candidates_examined'], 25)
        self.assertEqual(expansion['baseline']['worst_weighted_coverage_pct'], robust['worst_weighted_coverage_pct'])
        self.assertEqual(len(expansion['alternatives']), 3)
        for alternative in expansion['alternatives']:
            self.assertEqual(set(alternative['selected_ids']), {*robust['selected_ids'], alternative['added_candidate_id']})
            self.assertNotIn(alternative['added_candidate_id'], robust['selected_ids'])
            self.assertGreaterEqual(alternative['worst_weighted_coverage_gain_pp'], 0)
            self.assertEqual(alternative['worst_weighted_coverage_pct'],
                             min(row['weighted_coverage_pct'] for row in alternative['scenarios'].values()))

    def test_robust_selection_stays_fixed_and_paths_follow_display_condition(self):
        for condition, count in (('normal', 10), ('heat', 8), ('ice', 7)):
            with self.subTest(condition=condition):
                payload = {**self.payload, 'selection_strategy': 'robust', 'travel_mode': 'distance', 'condition': condition}
                response = self.client.post('/api/optimize', json=payload)
                self.assertEqual(response.status_code, 200, response.text[:200])
                result = response.json()
                self.assertEqual(result['selected_ids'], ['hub_01', 'hub_13', 'hub_16'])
                self.assertEqual(result['travel_mode'], 'time')
                self.assertEqual(result['method']['selection_strategy'], 'robust')
                self.assertEqual(result['method']['condition'], condition)
                self.assertEqual(result['validation']['combinations_checked'], 3276)
                self.assertEqual(result['validation']['objective'], 'maximin_weighted_sample_coverage')
                self.assertEqual(result['robust']['worst_conditions'], ['ice'])
                self.assertEqual(result['robust']['demand_mode'], 'social_weighted')
                self.assertAlmostEqual(result['objective_score'], 35.597956, places=6)
                self.assertEqual(result['coverage_metrics']['covered_sample_points'], count)
                self.assertEqual(len(result['connections']['features']), count)
                self.assertTrue(all(f['properties']['condition'] == condition and
                                    f['properties']['travel_time_min'] <= 10
                                    for f in result['connections']['features']))
        response = self.client.post('/api/export/geojson', json=payload)
        self.assertEqual(response.status_code, 200, response.text[:200])
        exported = response.json()
        self.assertEqual(exported['selection_conditions']['travel_mode'], 'time')
        self.assertEqual([f['properties']['id'] for f in exported['features']], ['hub_01', 'hub_13', 'hub_16'])
        self.assertEqual(exported['robust']['worst_conditions'], ['ice'])

    def test_four_hubs_still_use_exact_search(self):
        response = self.client.post('/api/optimize', json={**self.payload, 'hub_count': 4})
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        self.assertEqual(len(result['selected_ids']), 4)
        self.assertEqual(result['validation']['combinations_checked'], math.comb(28, 4))
        self.assertTrue(result['validation']['verified'])

    def test_large_sets_have_consistent_bounded_search_in_all_comparisons(self):
        for hub_count in (5, 10):
            with self.subTest(hub_count=hub_count):
                payload = {**self.payload, 'hub_count': hub_count, 'selection_strategy': 'robust'}
                response = self.client.post('/api/planning/compare', json=payload)
                self.assertEqual(response.status_code, 200, response.text[:200])
                comparison = response.json()
                fixed = comparison['fixed_site_comparison']
                self.assertFalse(fixed['verified'])
                self.assertEqual(fixed['algorithm'], 'greedy_swap')
                self.assertEqual(fixed['combinations_total'], math.comb(28, hub_count))
                self.assertGreater(fixed['combinations_checked'], 0)
                self.assertLess(fixed['combinations_checked'], fixed['combinations_total'])
                self.assertIsNone(fixed['tied_best_count'])
                for section in ('scenario_comparison', 'sensitivity', 'distance_comparison'):
                    for row in comparison[section]:
                        self.assertEqual(len(set(row['selected_ids'])), hub_count)
                        self.assertFalse(row['verified'])
                        self.assertEqual(row['algorithm'], 'greedy_swap')
                        self.assertEqual(row['combinations_total'], math.comb(28, hub_count))
                opt_response = self.client.post('/api/optimize', json={**payload, 'condition': 'heat'})
                self.assertEqual(opt_response.status_code, 200, opt_response.text[:200])
                robust = opt_response.json()
                self.assertEqual(robust['selected_ids'], fixed['rows'][-1]['selected_ids'])
                self.assertEqual(robust['validation']['combinations_checked'], fixed['combinations_checked'])
                self.assertEqual(robust['coverage_metrics']['covered_sample_points'],
                                 fixed['rows'][-1]['scenarios']['heat']['covered_sample_points'])

    @unittest.skipUnless((ROOT / 'data/national/area_766294b41fbc/bootstrap.json').exists(), 'Chuncheon fixture not present')
    def test_non_dongjak_uses_its_own_candidate_network_for_five_hubs(self):
        payload = {**self.payload, 'area_id': 'area_766294b41fbc', 'hub_count': 5, 'selection_strategy': 'robust'}
        comparison = self.client.post('/api/planning/compare', json=payload)
        self.assertEqual(comparison.status_code, 200, comparison.text[:200])
        fixed = comparison.json()['fixed_site_comparison']
        response = self.client.post('/api/optimize', json=payload)
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        self.assertEqual(len(set(result['selected_ids'])), 5)
        self.assertEqual(result['selected_ids'], fixed['rows'][-1]['selected_ids'])
        self.assertTrue(all(37.7 < row['lat'] < 38 and 127.6 < row['lon'] < 127.9 for row in result['selected']))
        self.assertEqual(fixed['demand_mode'], 'neighborhood_weighted')
        self.assertEqual(fixed['demand_weight_basis']['source_granularity'], 'administrative_dong_age')
        self.assertEqual(fixed['demand_weight_basis']['reference_date'], '2026-09')
        self.assertEqual(fixed['demand_weight_basis']['priority']['weighted_origin_count'], 0)
        self.assertTrue(fixed['demand_weight_basis']['distinguishes_origins'])

    @unittest.skipUnless((ROOT / 'data/national/area_8d1931e7ccf7/bootstrap.json').exists(), 'Gwanak fixture not present')
    def test_complete_legal_dong_prices_and_joint_priority_are_evaluated(self):
        response = self.client.post('/api/optimize', json={'area_id': 'area_8d1931e7ccf7', 'hub_count': 5})
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        basis = result['price_weight_basis']
        self.assertEqual(basis['source_granularity'], 'legal_dong')
        self.assertEqual(basis['legal_dong_observed_candidate_count'], 28)
        self.assertEqual(result['demand_weight_basis']['priority']['weighted_both_origin_count'], 14)
        self.assertTrue(basis['distinguishes_candidates'])
        self.assertGreater(result['effective_weights']['price'], 0)
        distinct_prices = {}
        for row in result['candidates']:
            official_price = row['neighborhood_context']['price']['price_per_m2_manwon']
            self.assertEqual(row['metrics']['price_per_m2_manwon'], official_price)
            score = row['normalized_scores']['price']
            self.assertEqual(distinct_prices.setdefault(official_price, score), score)
        low, *_, high = sorted(distinct_prices)
        self.assertGreater(distinct_prices[low], distinct_prices[high])

    @unittest.skipUnless((ROOT / 'data/national/area_766294b41fbc/bootstrap.json').exists(), 'Chuncheon fixture not present')
    def test_regional_time_gap_does_not_require_legacy_station_buffer_data(self):
        payload = {**self.payload, 'area_id': 'area_766294b41fbc', 'hub_count': 5,
                   'weights': dict(demand=0, access_gap=1, slope=0, price=0, vehicle=0), 'transit_walk_min': 1}
        response = self.client.post('/api/planning/compare', json=payload)
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        self.assertEqual(result['sensitivity'][0]['weights']['access_gap'], 1)
        self.assertFalse(result['distance_comparison'][0]['available'])
        self.assertEqual(result['distance_comparison'][0]['combinations_checked'], 0)
        self.assertEqual(len(result['distance_comparison'][1]['selected_ids']), 5)

    def test_invalid_scenario_values_are_visible(self):
        for values in ({'heat_speed_factor': 0}, {'threshold_min': 0}, {'ice_restriction': 'invented'},
                       {'wheelchair_max_slope_deg': 90}, {'transit_mode': 'fake'}, {'selection_strategy': 'fake'}):
            self.assertEqual(self.client.post('/api/optimize', json={**self.payload, **values}).status_code, 422)

    def test_distance_candidate_and_assignment_use_the_same_path_time(self):
        result = self.client.post('/api/optimize', json={**self.payload, 'hub_count': 1,
                                  'travel_mode': 'distance'}).json()
        selected = result['selected'][0]
        self.assertAlmostEqual(selected['mean_covered_time_min'], result['coverage_metrics']['mean_covered_time_min'])
        self.assertEqual(selected['timed_covered_sample_points'], result['coverage_metrics']['timed_covered_sample_points'])

    def test_export_preserves_new_conditions_quality_and_sources(self):
        response = self.client.post('/api/export/geojson', json={**self.payload, 'condition': 'heat'})
        self.assertEqual(response.status_code, 200)
        result = response.json()
        self.assertEqual(result['selection_conditions']['condition'], 'heat')
        self.assertEqual(result['method']['unit'], 'min')
        self.assertEqual(result['coverage_metrics']['covered_sample_points'], 9)
        self.assertTrue(result['data_quality'])
        self.assertGreater(len(result['sources']), 0)
        self.assertEqual(len(result['features']), 3)


class RobustSearchTests(unittest.TestCase):
    @staticmethod
    def context(candidate_ids, weights, mode='social_weighted'):
        return {'candidates': [{'id': candidate_id} for candidate_id in candidate_ids],
                'demand_weights': np.asarray(weights), 'demand_mode': mode,
                'available_social_metrics': [], 'missing_social_metrics': {}}

    def test_equal_objectives_use_id_order_and_count_all_chunks(self):
        ids = [f'hub_{i:02d}' for i in reversed(range(75))]
        context = self.context(ids, [1., 1.], 'unweighted_fallback')
        times = {s: np.full((2, 75), 8.) for s in ('normal', 'heat', 'ice')}
        fixed, _, _ = PlanningService()._fixed_site_comparison(context, times, 10, 2)
        self.assertEqual(fixed['rows'][0]['selected_ids'], ['hub_00', 'hub_01'])
        self.assertEqual(fixed['tied_best_count'], 2775)
        self.assertEqual(fixed['demand_mode'], 'unweighted_fallback')
        self.assertEqual(fixed['rows'][0]['worst_conditions'], ['normal', 'heat', 'ice'])
        self.assertEqual(fixed['rows'][0]['worst_weighted_coverage_pct'], 100)
        evidence = fixed['selection_evidence']
        self.assertEqual(evidence['rival']['selected_ids'], ['hub_00', 'hub_02'])
        self.assertEqual(evidence['decision'], 'candidate_id_tie_break')
        self.assertTrue(evidence['selected_preferred'])
        self.assertEqual(evidence['swaps_checked'], 2 * (75 - 2))

    def test_tiny_objective_difference_is_not_rounded_into_tie(self):
        context = self.context(['a', 'b'], [1., 1.000000001])
        times = {s: np.array([[5., 15.], [15., 5.]]) for s in ('normal', 'heat', 'ice')}
        fixed, _, _ = PlanningService()._fixed_site_comparison(context, times, 10, 1)
        self.assertEqual(fixed['rows'][0]['selected_ids'], ['b'])
        self.assertEqual(fixed['tied_best_count'], 1)
        self.assertEqual(fixed['selection_evidence']['decision'], 'worst_weighted_coverage_pct')
        self.assertTrue(fixed['selection_audit']['matches'])

    def test_outage_counts_only_origins_exclusive_to_the_closed_hub(self):
        context = self.context(['a', 'b', 'c'], [1, 2, 3, 4])
        context['demands'] = [{'id': key} for key in ('s1', 's2', 's3', 's4')]
        normal = np.array([[5, 6, np.inf], [5, np.inf, np.inf], [np.inf, 5, np.inf], [np.inf, np.inf, 5]])
        ice = np.array([[5, np.inf, np.inf], [5, 6, np.inf], [np.inf, 5, np.inf], [np.inf, np.inf, 5]])
        matrices = {'normal': normal, 'heat': normal, 'ice': ice}
        rows = [{'id': 'reference', 'selected_ids': ['a', 'c']}, {'id': 'robust', 'selected_ids': ['a', 'b']}]
        current, robust = PlanningService._outage_audit(context, matrices, 6, rows, 'reference')['portfolios']
        self.assertEqual(current['roles'], ['current'])
        self.assertEqual(robust['roles'], ['robust'])
        self.assertEqual(len(robust['events']), 6)
        closure = next(event for event in robust['events'] if event['candidate_id'] == 'a' and event['condition'] == 'normal')
        self.assertEqual(closure['lost_origin_ids'], ['s2'])
        self.assertEqual(closure['baseline_covered_sample_points'], 3)
        self.assertEqual(closure['retained_covered_sample_points'], 2)
        self.assertEqual(closure['baseline_weighted_coverage_pct'], 60)
        self.assertEqual(closure['retained_weighted_coverage_pct'], 40)
        self.assertEqual(closure['weighted_coverage_loss_pp'], 20)
        self.assertEqual(robust['worst_event']['candidate_id'], 'b')

        rows[0]['selected_ids'] = ['b', 'a']
        deduped = PlanningService._outage_audit(context, matrices, 6, rows, 'reference')['portfolios']
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0]['roles'], ['current', 'robust'])

    def test_single_hub_outage_retains_no_coverage(self):
        context = self.context(['a'], [2, 1])
        context['demands'] = [{'id': 's1'}, {'id': 's2'}]
        times = {s: np.array([[5], [np.inf]]) for s in ('normal', 'heat', 'ice')}
        rows = [{'id': 'robust', 'selected_ids': ['a']}]
        portfolio, = PlanningService._outage_audit(context, times, 10, rows, 'robust')['portfolios']
        self.assertEqual(portfolio['roles'], ['current', 'robust'])
        self.assertEqual(len(portfolio['events']), 3)
        for closure in portfolio['events']:
            self.assertEqual(closure['lost_origin_ids'], ['s1'])
            self.assertEqual(closure['retained_covered_sample_points'], 0)
            self.assertEqual(closure['retained_weighted_coverage_pct'], 0)
            self.assertAlmostEqual(closure['weighted_coverage_loss_pp'], 200 / 3)

    def test_expansion_uses_outside_priority_then_worst_gain_and_keeps_sites(self):
        context = self.context(['a', 'b', 'c', 'd'], [1, 2, 5])
        context['demands'] = [{'id': key} for key in ('s1', 's2', 's3')]
        context['station_buffer_eligible'] = np.array([False, False, True, False])
        for candidate, status in zip(context['candidates'], ('inside', 'inside', 'outside', 'outside')):
            candidate['station_buffer_500m'] = {'status': status}
        normal = np.array([[5, np.inf, 5, np.inf], [np.inf, 5, np.inf, 5], [np.inf, 5, np.inf, np.inf]])
        ice = normal.copy()
        ice[:, 3] = np.inf
        matrices = {'normal': normal, 'heat': normal, 'ice': ice}
        baseline = {condition: {'covered_sample_points': 1, 'weighted_coverage_pct': 12.5}
                    for condition in matrices}
        robust = {'id': 'robust', 'selected_ids': ['a'], 'scenarios': baseline,
                  'worst_weighted_coverage_pct': 12.5, 'worst_conditions': list(matrices)}
        rows = [{**robust, 'id': 'reference'}, robust]
        service = PlanningService()
        portfolio, = service._expansion_audit(context, matrices, 5, rows, 'reference')['portfolios']
        self.assertEqual(portfolio['roles'], ['current', 'robust'])
        self.assertEqual(portfolio['status'], 'ready')
        self.assertEqual(portfolio['candidates_examined'], 3)
        outside, high_coverage, seasonal = portfolio['alternatives']
        self.assertEqual([row['added_candidate_id'] for row in portfolio['alternatives']], ['c', 'b', 'd'])
        self.assertTrue(outside['added_candidate_outside_eligible'])
        self.assertEqual(outside['worst_weighted_coverage_gain_pp'], 0)
        self.assertEqual(high_coverage['selected_ids'], ['a', 'b'])
        self.assertEqual(high_coverage['worst_weighted_coverage_gain_pp'], 87.5)
        self.assertEqual(high_coverage['scenarios']['ice']['newly_covered_origin_ids'], ['s2', 's3'])
        self.assertEqual(high_coverage['scenarios']['ice']['covered_sample_points'], 3)
        self.assertFalse(seasonal['added_candidate_outside_eligible'])
        self.assertEqual(seasonal['scenarios']['normal']['newly_covered_origin_ids'], ['s2'])
        self.assertEqual(seasonal['scenarios']['ice']['newly_covered_origin_ids'], [])

        context.pop('station_buffer_eligible')
        portfolio, = service._expansion_audit(context, matrices, 5, rows, None)['portfolios']
        self.assertEqual([row['added_candidate_id'] for row in portfolio['alternatives']], ['b', 'c', 'd'])

    def test_expansion_reports_capacity_and_exhausted_candidates(self):
        context = self.context(['a', 'b'], [1])
        context['demands'] = [{'id': 's1'}]
        matrices = {key: np.full((1, 2), 5) for key in ('normal', 'heat', 'ice')}
        baseline = {condition: {'covered_sample_points': 1, 'weighted_coverage_pct': 100}
                    for condition in matrices}
        robust = {'id': 'robust', 'selected_ids': ['a'], 'scenarios': baseline,
                  'worst_weighted_coverage_pct': 100, 'worst_conditions': list(matrices)}
        service = PlanningService()
        with patch('planning_service.MAX_HUB_COUNT', 1):
            portfolio, = service._expansion_audit(context, matrices, 5, [robust], None)['portfolios']
        self.assertEqual(portfolio['status'], 'hub_limit_reached')
        self.assertEqual(portfolio['candidates_examined'], 0)
        self.assertEqual(portfolio['alternatives'], [])

        robust['selected_ids'] = ['a', 'b']
        portfolio, = service._expansion_audit(context, matrices, 5, [robust], None)['portfolios']
        self.assertEqual(portfolio['status'], 'no_remaining_candidates')
        self.assertEqual(portfolio['candidates_examined'], 0)
        self.assertEqual(portfolio['alternatives'], [])


if __name__ == '__main__':
    unittest.main()
