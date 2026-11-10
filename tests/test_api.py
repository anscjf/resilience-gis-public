"""Validate the API contract and prevent fabricated success on invalid inputs."""
import unittest
from fastapi.testclient import TestClient
from app import app


class APIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_bootstrap_uses_packaged_real_layers_and_no_photos(self):
        health = self.client.get('/api/health').json()
        self.assertEqual(health['status'], 'ok')
        self.assertFalse(health['photo_feature'])
        data = self.client.get('/api/bootstrap').json()
        self.assertEqual(len(data['candidates']), 28)
        self.assertEqual(len(data['layers']['dongs']['features']), 15)
        self.assertEqual(len(data['layers']['prices']['features']), 9)
        self.assertTrue(all(c.get('nearest_station_name') for c in data['candidates']))
        self.assertGreater(len(data['layers']['roads']['features']), 100)
        self.assertFalse(data['project']['vacancy_verified'])
        self.assertEqual(self.client.post('/api/photos').status_code, 404)

    def test_exact_and_ga_return_same_finite_candidate_optimum(self):
        ga = self.client.post('/api/optimize', json={'hub_count':2,'algorithm':'genetic'}).json()
        exact = self.client.post('/api/optimize', json={'hub_count':2,'algorithm':'exact'}).json()
        self.assertEqual(ga['selected_ids'], exact['selected_ids'])
        self.assertAlmostEqual(ga['objective_score'], exact['objective_score'], places=5)
        self.assertTrue(ga['validation']['verified'])
        self.assertEqual(len(set(ga['selected_ids'])),2)
        metrics = ga['coverage_metrics']
        self.assertLessEqual(metrics['covered_sample_points'],metrics['total_sample_points'])

    def test_request_errors_are_visible(self):
        for payload in [{'hub_count':11},{'radius_m':0},{'algorithm':'invented'},
                        {'weights':dict.fromkeys(['demand','access_gap','slope','price','vehicle'],0)}]:
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post('/api/optimize',json=payload).status_code,422)

    def test_geojson_export_contains_actual_selected_coordinates(self):
        response=self.client.post('/api/export/geojson',json={'hub_count':1})
        self.assertEqual(response.status_code,200)
        data=response.json()
        self.assertEqual(data['type'],'FeatureCollection')
        self.assertEqual(len(data['features']),1)
        x,y=data['features'][0]['geometry']['coordinates']
        self.assertTrue(126.9 < x < 127.0)
        self.assertTrue(37.4 < y < 37.6)


if __name__ == '__main__':
    unittest.main()
