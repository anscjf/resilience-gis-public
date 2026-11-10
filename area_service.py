"""Isolated GIS areas and background loading for the nationwide map."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from region_search import RegionSearch

LOG = logging.getLogger('climategis.areas')


class AreaService:
    def __init__(self, root: Path, default_factory: Callable):
        self.root = Path(root)
        self.default_factory = default_factory
        self.searcher = RegionSearch(self.root / 'data' / 'geocoding')
        self._manager = None
        self._lock = threading.RLock()
        self._models = {}
        self._jobs = {}
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='gis-area')

    def manager(self):
        with self._lock:
            if self._manager is None:
                from national_gis import NationalGISManager
                self._manager = NationalGISManager(self.root / 'data' / 'national', self.default_factory()[0])
            return self._manager

    def engines(self, area_id: str | None = None):
        if not area_id or area_id == 'dongjak':
            return self.default_factory()
        with self._lock:
            if area_id not in self._models:
                self._models.clear()
            gis = self.manager().get_engine(area_id)
            if area_id not in self._models or self._models[area_id].gis is not gis:
                from ai_engine import AIEngine
                self._models[area_id] = AIEngine(gis)
            return gis, self._models[area_id]

    def bundle(self, area_id: str = 'dongjak') -> dict:
        gis, _ = self.engines(area_id)
        # The HTTP boundary normalizes and copies this payload for each response.
        bootstrap = gis.bootstrap()
        return {'area_id': area_id, 'bootstrap': bootstrap,
                'availability': bootstrap.get('availability', self._default_availability(bootstrap)),
                'data_status': bootstrap.get('data_status', {})}

    @staticmethod
    def _default_availability(bootstrap: dict) -> dict:
        layers = bootstrap.get('layers') or {}
        result = {}
        for key in ['roads', 'buildings', 'stations', 'terrain', 'dongs', 'prices']:
            count = len((layers.get(key) or {}).get('features', []))
            result[key] = {'available': count > 0, 'count': count}
        for key in ['older_rate_pct', 'registered_disability_rate_pct', 'recipient_rate_pct']:
            result[key] = {'available': True, 'year': 2024, 'granularity': '행정동'}
        return result

    def submit(self, payload: dict) -> dict:
        with self._lock:
            active = sum(job['status'] == 'running' for job in self._jobs.values())
            if active >= 3:
                raise ValueError('GIS 작업 3건 진행 중')
            for key in list(self._jobs):
                if self._jobs[key]['status'] != 'running' and time.time() - self._jobs[key]['started_at'] > 3600:
                    del self._jobs[key]
            job_id = uuid.uuid4().hex
            self._jobs[job_id] = {'job_id': job_id, 'status': 'running', 'stage': 'queued', 'started_at': time.time()}
            self._pool.submit(self._prepare, job_id, dict(payload))
            return {'job_id': job_id, 'status': 'running'}

    def _prepare(self, job_id: str, payload: dict):
        try:
            self._update(job_id, stage='region')
            geocoded = None
            manager = self.manager()
            cached_id = manager.cached_region_id(
                payload['lat'], payload['lon'], payload.get('radius_m', 1200), payload.get('region_code'))
            if not cached_id and not payload.get('region_name'):
                try:
                    geocoded = self.searcher.reverse(payload['lat'], payload['lon'])
                except Exception:
                    LOG.info('Reverse geocoding unavailable; retaining coordinates', exc_info=True)
            name = (geocoded or {}).get('region_name') or payload.get('region_name') or f"{payload['lat']:.4f}, {payload['lon']:.4f}"
            self._update(job_id, stage='gis')
            with self._lock:
                self._models.clear()
            prepared = manager.prepare_region(
                lat=payload['lat'], lon=payload['lon'], radius_m=payload.get('radius_m', 1200),
                region_name=name, region_code=payload.get('region_code'))
            area_id = prepared['area_id']
            # Keep completion metadata rather than retaining a copy of the
            # full bootstrap map for every finished job.
            completed = {'area_id': area_id, 'cache_hit': bool(prepared.get('cache_hit'))}
            if geocoded:
                completed['region'] = geocoded
            self._update(job_id, status='complete', stage='ready', completed=completed)
        except Exception as exc:
            LOG.exception('GIS area preparation failed')
            self._update(job_id, status='error', error=str(exc), error_code=type(exc).__name__)

    def _update(self, job_id: str, **values):
        with self._lock:
            if values.get('status') in {'complete', 'error'}:
                values['finished_at'] = time.time()
            self._jobs[job_id].update(values)

    def job(self, job_id: str) -> dict:
        with self._lock:
            if job_id not in self._jobs:
                raise KeyError(job_id)
            result = dict(self._jobs[job_id])
            finished = result.pop('finished_at', None) or time.time()
            result['elapsed_seconds'] = round(finished - result.pop('started_at'), 1)
        completed = result.pop('completed', None)
        if completed is not None:
            result['result'] = {**self.bundle(completed['area_id']), **completed}
        return result
