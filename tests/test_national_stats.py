"""Source integrity and explicit absence of data outside the original study area."""
from pathlib import Path
import copy
import json
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ai_engine import AIEngine, DEFAULT_WEIGHTS
from gis_engine import GISEngine
from national_stats import NationalStatsStore, lookup_region_stats


class OfficialNationalStatsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = NationalStatsStore()

    def test_observed_nationwide_cache_and_derived_rates_are_consistent(self):
        rows = self.store.records
        self.assertEqual(len(rows), 266)
        self.assertEqual(sum(len(row['age_counts']) for row in rows), 2394)
        self.assertEqual(sum(row['registered_disability_count'] is not None for row in rows), 248)
        for row in rows:
            self.assertEqual(row['year'], '2025')
            self.assertEqual(row['registered_population'], row['age_counts']['0'])
            self.assertEqual(row['older_population'], sum(value for age, value in row['age_counts'].items() if age != '0'))
            if row['registered_population'] > 0:
                self.assertAlmostEqual(row['older_rate_pct'], row['older_population'] / row['registered_population'] * 100)
            else:
                self.assertIsNone(row['older_rate_pct'])
            if row['registered_disability_count'] is not None:
                self.assertAlmostEqual(row['registered_disability_rate_pct'], row['registered_disability_count'] / row['registered_population'] * 100)

    def test_real_regions_do_not_receive_dongjak_values(self):
        youngdo = lookup_region_stats('부산광역시 영도구')
        chuncheon = lookup_region_stats('강원특별자치도 춘천시')
        self.assertEqual(youngdo['metrics']['registered_population'], 101580)
        self.assertEqual(chuncheon['metrics']['registered_population'], 285234)
        self.assertEqual(youngdo['region_code'], '26200')
        self.assertEqual(chuncheon['region_code'], '51110')
        self.assertGreater(youngdo['metrics']['price_per_m2_manwon'], 0)
        self.assertGreater(youngdo['metrics']['price_n_transactions'], 0)
        self.assertIn('price_per_m2_manwon', chuncheon['missing'])
        self.assertIsNone(chuncheon['metrics']['price_per_m2_manwon'])
        self.assertTrue(youngdo['context_only'])
        self.assertFalse(youngdo['aoi_population_known'])
        self.assertEqual(youngdo['indicators']['registered_population']['source']['tableId'], 'DT_1B04005N')
        json.dumps(youngdo, allow_nan=False)

    def test_ambiguous_or_unknown_names_are_not_guessed(self):
        ambiguous = self.store.lookup('중구')
        self.assertEqual(ambiguous['status'], 'ambiguous')
        self.assertGreater(len(ambiguous['alternatives']), 1)
        self.assertTrue(all(v is None for v in ambiguous['metrics'].values()))
        absent = self.store.lookup('통계없는 가상지역', lat=37.51, lon=126.95)
        self.assertEqual(absent['status'], 'not_collected')
        self.assertTrue(all(v is None for v in absent['metrics'].values()))
        self.assertEqual(self.store.lookup('경기도 광주시')['region_code'], '41610')

    def test_conflicting_sgis_and_mois_codes_do_not_override_region_name(self):
        result = self.store.lookup('서울특별시 동작구', '11200')
        self.assertEqual(result['region_code'], '11590')
        self.assertEqual(result['resolution'], 'verified_name')


class MissingRegionalAnalysisTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Deliberately remove observations from actual geometry/network data.
        # These checks do not generate or train on invented measurements.
        cls.context = copy.deepcopy(GISEngine(ROOT / 'data').get_candidate_context())

    def engine_with_missing(self):
        context = copy.deepcopy(self.context)
        context['area_id'] = 'missing-observation-test'
        for row in context['candidates'] + context['demand_points']:
            for key in ('older_rate_pct', 'elderly_pct', 'registered_disability_rate_pct', 'disabled_pct',
                        'recipient_rate_pct', 'welfare_pct', 'station_gap_pct', 'access_gap_pct',
                        'price_per_m2_manwon', 'price_per_m2', 'price_n_transactions'):
                row[key] = None
                row.setdefault('metrics', {})[key] = None
        class GIS:
            def get_candidate_context(self, payload):
                return copy.deepcopy(context)
        return AIEngine(GIS(), source_path=ROOT / 'data' / 'intentionally_absent.geojson')

    def test_missing_criteria_are_excluded_and_real_sample_coverage_remains(self):
        ai = self.engine_with_missing()
        prepared = ai._prepare_context({})
        np.testing.assert_array_equal(prepared['demand_weights'], np.ones(24))
        result = ai.optimize({'algorithm': 'exact', 'hub_count': 2, 'radius_m': 800})
        self.assertEqual(result['demand_mode'], 'unweighted_fallback')
        self.assertEqual(result['method']['active_criteria'], ['demand', 'slope'])
        self.assertAlmostEqual(result['effective_weights']['demand'], 2 / 3)
        self.assertAlmostEqual(result['effective_weights']['slope'], 1 / 3)
        self.assertEqual(result['effective_weights']['price'], 0)
        self.assertIsNone(result['component_scores']['price'])
        self.assertEqual(result['available_social_metrics'], [])
        for row in result['candidates']:
            self.assertIsNone(row['metrics']['older_rate_pct'])
            self.assertIsNone(row['metrics']['registered_korean_population'])
            self.assertIsNone(row['metrics']['price_n_transactions'])
            self.assertIsNone(row['normalized_scores']['price'])
            self.assertEqual(row['weighted_contributions']['price'], 0)
        self.assertAlmostEqual(result['component_scores']['demand'], result['coverage_metrics']['sample_coverage_pct'], places=3)
        json.dumps(result, allow_nan=False)

    def test_all_requested_criteria_missing_cannot_create_a_score(self):
        weights = {key: 0 for key in DEFAULT_WEIGHTS}
        weights['price'] = 1
        with self.assertRaisesRegex(ValueError, '모든 기준'):
            self.engine_with_missing().optimize({'weights': weights})

    def test_dongjak_ml_is_not_returned_for_another_region(self):
        with self.assertRaisesRegex(ValueError, '다른 지역'):
            self.engine_with_missing().clusters({'area_id': 'another-area'})


if __name__ == '__main__':
    unittest.main()
