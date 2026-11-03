import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from fastapi.testclient import TestClient
from app import app, ROOT
from region_search import RegionSearch


class NationalAPIContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = TestClient(app)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls.client.__exit__(None, None, None)

    def test_unknown_area_does_not_fall_back_to_dongjak(self):
        self.assertEqual(self.client.get('/api/areas/unknown_area').status_code,404)
        self.assertEqual(self.client.post('/api/optimize',json={'area_id':'unknown_area'}).status_code,422)

    def test_region_coordinates_are_validated(self):
        for payload in [{'lat':50,'lon':129},{'lat':35,'lon':140},{'lat':35,'lon':129,'radius_m':10000}]:
            self.assertEqual(self.client.post('/api/areas/load',json=payload).status_code,422)

    @unittest.skipUnless((ROOT/'data/national/area_4c43b50925db/bootstrap.json').exists(),'Busan live-data fixture not present')
    def test_busan_context_is_isolated_and_missing_prices_are_excluded(self):
        area_id='area_4c43b50925db'
        response=self.client.get('/api/areas/'+area_id)
        self.assertEqual(response.status_code,200,response.text[:300])
        b=response.json()['bootstrap']
        self.assertGreater(len(b['layers']['roads']['features']),100)
        self.assertGreater(len(b['layers']['buildings']['features']),100)
        result=self.client.post('/api/optimize',json={'area_id':area_id,'hub_count':1})
        self.assertEqual(result.status_code,200,result.text[:300])
        data=result.json()
        self.assertEqual(data['effective_weights']['price'],0)
        self.assertEqual(data['method']['demand_mode'],'unweighted_fallback')
        selected=data['selected'][0]
        self.assertTrue(35.0<selected['lat']<35.3)
        self.assertTrue(128.9<selected['lon']<129.2)
        self.assertIsNone(selected['metrics'].get('older_rate_pct'))
        self.assertIsNone(selected['metrics'].get('price_per_m2_manwon'))


class GeocodingCacheTests(unittest.TestCase):
    def test_explicit_search_is_country_limited_and_cached(self):
        with tempfile.TemporaryDirectory() as directory:
            engine=RegionSearch(Path(directory))
            response=Mock()
            response.json.return_value=[{'lat':'37.88','lon':'127.73','name':'춘천시','address':{'province':'강원특별자치도','city':'춘천시','country_code':'kr'}}]
            engine._session.get=Mock(return_value=response)
            first=engine.search('춘천시')
            second=engine.search('춘천시')
            self.assertEqual(first,second)
            self.assertEqual(engine._session.get.call_count,1)
            self.assertEqual(engine._session.get.call_args.kwargs['params']['countrycodes'],'kr')
            self.assertEqual(first[0]['region_name'],'강원특별자치도 춘천시')


if __name__=='__main__':
    unittest.main()
