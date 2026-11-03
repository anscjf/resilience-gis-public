"""Check the added model through the same API used by the existing screen."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi.testclient import TestClient
from app import app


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
        response = self.client.post('/api/planning/compare', json=self.payload)
        self.assertEqual(response.status_code, 200, response.text[:200])
        result = response.json()
        self.assertEqual([r['covered_sample_points'] for r in result['scenario_comparison']], [10, 9, 8])
        self.assertEqual([r['changed_hubs'] for r in result['sensitivity']], [0, 0, 1, 1, 0])
        self.assertEqual(len(result['distance_comparison']), 3)
        self.assertNotEqual(result['scenario_comparison'][0]['selected_ids'], result['scenario_comparison'][2]['selected_ids'])
        self.assertEqual(result['scenario_comparison'][1]['settings']['heat_speed_factor'], .8)

    def test_invalid_scenario_values_are_visible(self):
        for values in ({'heat_speed_factor': 0}, {'threshold_min': 0}, {'ice_restriction': 'invented'},
                       {'wheelchair_max_slope_deg': 90}, {'transit_mode': 'fake'}):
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


if __name__ == '__main__':
    unittest.main()
