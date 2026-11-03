"""Reproducible application calculations for the accompanying report."""
import json
from pathlib import Path
import sys
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from gis_engine import GISEngine
from ai_engine import AIEngine
from planning_service import PlanningService
from app import OptimizeRequest, clean_json

if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    target = Path(sys.argv[1])
    target.mkdir(parents=True, exist_ok=True)
    gis = GISEngine(ROOT / 'data'); ai = AIEngine(gis); service = PlanningService()
    outputs = {}
    start = perf_counter()
    for count in (1, 2, 3):
        payload = OptimizeRequest(hub_count=count, algorithm='exact').model_dump()
        outputs[f'legacy_{count}'] = ai.optimize(payload)
    payload = OptimizeRequest(hub_count=3, algorithm='exact', travel_mode='time', transit_mode='combined').model_dump()
    outputs['comparison'] = service.compare(gis, ai, payload)
    for condition in ('normal', 'heat', 'ice'):
        outputs[condition] = service.optimize(gis, ai, {**payload, 'condition': condition})
    outputs['wheelchair'] = service.optimize(gis, ai, {**payload, 'mobility': 'wheelchair'})
    for key, value in outputs.items():
        (target / f'{key}.json').write_text(json.dumps(clean_json(value), ensure_ascii=False, allow_nan=False), encoding='utf-8')
    print(json.dumps({'seconds': round(perf_counter()-start, 2),
        'legacy': {key: {k: value[k] for k in ('selected_ids', 'coverage_metrics')} for key, value in outputs.items() if key.startswith('legacy')},
        'comparison': outputs['comparison'],
        'quality': outputs['normal']['data_quality']}, ensure_ascii=False))
