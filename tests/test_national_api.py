import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from fastapi.testclient import TestClient
from app import app, ROOT, areas
from national_gis import NationalGISManager, TO_XY, terrain_cells
from region_search import RegionSearch
from urban_support_data import dem_gradients, get_support_layers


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
        self.assertEqual(self.client.get('/api/areas/unknown_area/overview').status_code,404)
        self.assertEqual(self.client.post('/api/optimize',json={'area_id':'unknown_area'}).status_code,422)

    def test_offline_district_overview_preserves_local_analysis_extent(self):
        area_id = 'area_9c21b603a533'
        with patch('national_gis._download', side_effect=AssertionError('offline county required network')):
            before = self.client.get(f'/api/areas/{area_id}').json()['bootstrap']
            response = self.client.get(f'/api/areas/{area_id}/overview')
            self.assertEqual(response.status_code, 200, response.text[:300])
            after = self.client.get(f'/api/areas/{area_id}').json()['bootstrap']
        display = response.json()
        self.assertEqual(display['scope'], 'district')
        self.assertEqual(display['terrain_grid_m'], 200)
        self.assertEqual(display['terrain_coverage']['coverage_pct'], 100)
        self.assertEqual(len(display['layers']['dongs']['features']), 16)
        self.assertGreater(len(display['layers']['terrain']['features']), 3_000)
        self.assertLess(display['bounds'][0][0], before['collection_bounds'][0][0])
        self.assertEqual(after['collection_bounds'], before['collection_bounds'])
        self.assertEqual(after['terrain_coverage'], before['terrain_coverage'])
        self.assertEqual(after['candidates'], before['candidates'])

    def test_region_coordinates_are_validated(self):
        for payload in [{'lat':50,'lon':129},{'lat':35,'lon':140},{'lat':35,'lon':129,'radius_m':10000}]:
            self.assertEqual(self.client.post('/api/areas/load',json=payload).status_code,422)

    def test_completed_job_retains_metadata_and_returns_its_own_region(self):
        area_id = 'area_766294b41fbc'
        service = areas()
        with patch.object(service.manager(), 'prepare_region', return_value={'area_id': area_id, 'cache_hit': True}):
            submission = self.client.post('/api/areas/load', json={'lat': 37.88, 'lon': 127.73, 'region_name': '춘천시'})
            self.assertEqual(submission.status_code, 200)
            job_id = submission.json()['job_id']
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                response = self.client.get(f'/api/jobs/{job_id}')
                self.assertEqual(response.status_code, 200, response.text[:200])
                job = response.json()
                if job['status'] != 'running':
                    break
                time.sleep(.05)
        self.assertEqual(job['status'], 'complete', job)
        self.assertEqual(job['result']['bootstrap']['area_id'], area_id)
        self.assertTrue(job['result']['cache_hit'])
        self.assertNotIn('result', service._jobs[job_id])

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
        self.assertEqual(data['method']['demand_mode'],'neighborhood_priority')
        self.assertEqual(data['demand_weight_basis']['priority']['weighted_age_only_origin_count'], 2)
        self.assertEqual(data['price_weight_basis']['legal_dong_observed_candidate_count'], 25)
        selected=data['selected'][0]
        self.assertTrue(35.0<selected['lat']<35.3)
        self.assertTrue(128.9<selected['lon']<129.2)
        self.assertIsNone(selected['metrics'].get('registered_disability_rate_pct'))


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


class CachedNationalLayersTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data_dir = ROOT / 'data' / 'national'
        cls.manager = NationalGISManager(cls.data_dir)

    def test_actual_boundaries_and_terrain_in_existing_region_caches(self):
        from shapely.geometry import shape
        from shapely.ops import transform

        regions = {
            'area_4c43b50925db': '부산광역시',
            'area_766294b41fbc': '춘천시',
            'area_9c21b603a533': '대전광역시',
        }
        for area_id, name in regions.items():
            with self.subTest(area=area_id):
                folder = self.manager._cache_folder(area_id)
                self.assertIsNotNone(folder, f'공개 저장지역 자료 누락: {area_id}')
                with patch('national_gis._download', side_effect=AssertionError('cache lookup attempted network')):
                    engine = self.manager.get_engine(area_id)
                bootstrap = engine.bootstrap()
                layers = bootstrap['layers']
                self.assertEqual(bootstrap['bounds'], bootstrap['collection_bounds'])
                self.assertTrue(bootstrap['availability']['administrative_boundary'])
                self.assertTrue(all(f['properties']['kind'] == 'administrative_boundary'
                                    for f in layers['district']['features']))
                self.assertTrue(any(name in f['properties']['name'] for f in layers['district']['features']))
                self.assertTrue(all('label_lon' in f['properties'] for f in layers['dongs']['features']))
                extent = transform(TO_XY.transform, shape(layers['collection_extent']['features'][0]['geometry']))
                circle = transform(TO_XY.transform, shape(layers['analysis_boundary']['features'][0]['geometry']))
                self.assertAlmostEqual(extent.area, (2*bootstrap['radius_m'])**2, delta=0.1)
                self.assertLess(circle.area, extent.area)
                candidate = engine.get_candidate_context()['candidates'][0]
                self.assertIsNone(candidate['metrics']['older_rate_pct'])
                self.assertTrue(candidate['regional_context']['context_only'])
                self.assertIsNotNone(candidate['regional_context']['metrics']['older_rate_pct'])
                support = get_support_layers(area_id, bootstrap)
                self.assertFalse(support['availability']['heat_shelters']['available'])
                self.assertFalse(support['availability']['cold_shelters']['available'])
                if (folder/'terrain_slope_30m_epsg5179.tif').is_file():
                    coverage = bootstrap['terrain_coverage']
                    self.assertEqual(coverage['coverage_pct'], 100.0)
                    self.assertEqual(coverage['total_grid_cells'], coverage['observed_grid_cells'])
                    self.assertTrue(support['availability']['terrain_aspect']['available'])
                if (folder/'regional_bus_stops.geojson').is_file() or (folder/'raw').is_dir():
                    self.assertTrue(support['availability']['bus_stops']['available'])
                    self.assertTrue(all(f['properties']['source'] == 'OpenStreetMap contributors'
                                        for f in support['layers']['bus_stops']['features']))
                wrong_area = get_support_layers('area_different', bootstrap)
                self.assertFalse(any(entry['available'] for entry in wrong_area['availability'].values()))

    def test_portable_bus_snapshot_checks_region_boundary_source_and_unique_osm_ids(self):
        from shapely.geometry import box

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory) / 'area_123456789abc'
            folder.mkdir()
            cx, cy = TO_XY.transform(127.73, 37.88)
            extent = box(cx-500, cy-500, cx+500, cy+500)

            def stop(osm_id, coordinates, source='OpenStreetMap contributors'):
                return {'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': coordinates},
                        'properties': {'osm_node_id': osm_id, 'kind': 'bus_stop', 'source': source}}

            snapshot = {'type': 'FeatureCollection', 'area_id': folder.name,
                        'source_xml': {'cached_xml_parts': 1, 'parsed_xml_parts': 1},
                        'features': [stop('1', [127.73, 37.88]), stop('1', [127.73, 37.88]),
                                     stop('2', [129.04, 35.12]), stop('3', [127.73, 37.88], 'Unknown')]}
            path = folder / 'regional_bus_stops.geojson'
            path.write_text(json.dumps(snapshot), encoding='utf-8')
            features, metadata = self.manager._osm_bus_stops(folder, extent)
            self.assertEqual([f['properties']['id'] for f in features['features']], ['osm_bus_stop_1'])
            self.assertEqual(metadata['source_cache'], path.name)
            snapshot['area_id'] = 'area_000000000000'
            path.write_text(json.dumps(snapshot), encoding='utf-8')
            features, _ = self.manager._osm_bus_stops(folder, extent)
            self.assertEqual(features['features'], [])

    def test_grid_counts_missing_raster_samples_without_treating_them_as_flat(self):
        import numpy as np
        from rasterio.transform import from_origin
        from shapely.geometry import box, shape
        from shapely.ops import transform, unary_union

        extent = box(950000, 1950000, 950200, 1950100)
        slope = np.array([[0., 0., np.nan, np.nan], [0., 0., np.nan, np.nan]])
        observed, missing, coverage = terrain_cells(extent, slope, from_origin(950000, 1950100, 50, 50))
        self.assertEqual(coverage['status'], 'partial')
        self.assertEqual(coverage['coverage_pct'], 50.0)
        self.assertEqual(coverage['observed_grid_cells'], 1)
        self.assertEqual(coverage['missing_grid_cells'], 1)
        self.assertEqual(observed['features'][0]['properties']['slope_deg'], 0.0)
        self.assertIsNone(missing['features'][0]['properties']['slope_deg'])
        cells = observed['features'] + missing['features']
        covered = unary_union([transform(TO_XY.transform, shape(f['geometry'])) for f in cells])
        self.assertAlmostEqual(covered.area, extent.area, delta=0.1)

    def test_downslope_bearing_is_not_road_orientation_or_flat_value(self):
        import numpy as np

        elevation = np.tile(np.arange(5)[:, None], (1, 5)).astype(float)*3
        slope, bearing = dem_gradients(elevation, 30, 30)
        self.assertAlmostEqual(slope[2, 2], 5.710593, places=4)
        self.assertEqual(bearing[2, 2], 0.0)
        elevation[1, 1] = np.nan
        slope, bearing = dem_gradients(elevation, 30, 30)
        self.assertTrue(np.isnan(slope[2, 2]))
        self.assertTrue(np.isnan(bearing[2, 2]))
        slope, bearing = dem_gradients(np.zeros((5, 5)), 30, 30)
        self.assertEqual(slope[2, 2], 0.0)
        self.assertTrue(np.isnan(bearing[2, 2]))

    def test_one_failed_elevation_tile_keeps_the_other_tile(self):
        import io
        from PIL import Image
        from shapely.geometry import box
        from shapely.ops import transform
        from national_gis import TO_LL

        tile_boundary = 3490
        lon = tile_boundary * 360 / 4096 - 180
        x, y = TO_XY.transform(lon, 37.55)
        extent = box(x-600, y-600, x+600, y+600)
        bounds = transform(TO_LL.transform, extent).bounds
        tile = io.BytesIO()
        Image.new('RGB', (256, 256), (128, 100, 0)).save(tile, format='PNG')

        def cached_tile(url, path, **kwargs):
            if int(url.split('/')[-2]) >= tile_boundary:
                raise RuntimeError('test tile unavailable')
            return tile.getvalue(), True

        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)
            manager = NationalGISManager(folder)
            with patch('national_gis._download', side_effect=cached_tile):
                _, _, _, terrain, missing, coverage, hillshade = manager._terrain(folder, bounds, extent)
        self.assertEqual(coverage['status'], 'partial')
        self.assertEqual(coverage['requested_tiles'], 2)
        self.assertEqual(len(coverage['failed_tiles']), 1)
        self.assertGreater(coverage['coverage_pct'], 40)
        self.assertLess(coverage['coverage_pct'], 60)
        self.assertTrue(terrain['features'])
        self.assertTrue(missing['features'])
        self.assertIsNotNone(hillshade)


if __name__=='__main__':
    unittest.main()
