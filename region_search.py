"""Explicit nationwide geocoding with an identified client, rate limit and cache."""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any

import requests


class RegionSearch:
    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last_request = 0.0
        self._session = requests.Session()
        self._session.headers.update({'User-Agent': 'ResilienceGISResearch/3.0 (local desktop GIS)'})

    def _request(self, operation: str, params: dict) -> Any:
        params = {'format': 'jsonv2', 'accept-language': 'ko', **params}
        key = hashlib.sha256(json.dumps([operation, params], sort_keys=True).encode()).hexdigest()
        path = self.cache_dir / f'{key}.json'
        with self._lock:
            if path.exists() and time.time() - path.stat().st_mtime < 30 * 86400:
                return json.loads(path.read_text(encoding='utf-8'))
            delay = 1.05 - (time.monotonic() - self._last_request)
            if delay > 0:
                time.sleep(delay)
            self._last_request = time.monotonic()
            response = self._session.get(f'https://nominatim.openstreetmap.org/{operation}', params=params, timeout=(8, 22))
            response.raise_for_status()
            data = response.json()
            if isinstance(data, dict) and data.get('error'):
                raise ValueError('지역 없음')
            temporary = path.with_suffix('.tmp')
            temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            temporary.replace(path)
            return data

    @staticmethod
    def _record(item: dict) -> dict:
        address = item.get('address') or {}
        administrative = []
        for keys in [('province', 'state'), ('city', 'county'), ('city_district', 'borough'), ('town', 'village', 'suburb', 'quarter')]:
            value = next((address[key] for key in keys if address.get(key)), None)
            if value and value not in administrative:
                administrative.append(value)
        region_name = ' '.join(administrative) or item.get('name') or item.get('display_name', '').replace(', 대한민국', '')
        label = region_name
        place = item.get('name')
        if place and place not in label:
            label += ' ' + place
        bbox = item.get('boundingbox')
        return {
            'name': label.strip(), 'region_name': region_name,
            'lat': float(item['lat']), 'lon': float(item['lon']),
            'bbox': [[float(bbox[0]), float(bbox[2])], [float(bbox[1]), float(bbox[3])]] if bbox else None,
            'address': address, 'osm_type': item.get('osm_type'), 'osm_id': item.get('osm_id'),
            'source': 'OpenStreetMap Nominatim', 'source_url': 'https://nominatim.openstreetmap.org/',
        }

    def search(self, query: str) -> list[dict]:
        query = re.sub(r'[\x00-\x1f]', '', query).strip()
        if len(query) < 2 or len(query) > 100:
            raise ValueError('검색어 2~100자')
        data = self._request('search', {'q': query, 'countrycodes': 'kr', 'limit': 7, 'addressdetails': 1, 'namedetails': 1})
        records = []
        for item in data:
            lat, lon = float(item['lat']), float(item['lon'])
            if 32.5 <= lat <= 39.0 and 124.0 <= lon <= 132.1:
                records.append(self._record(item))
        return records

    def reverse(self, lat: float, lon: float) -> dict:
        data = self._request('reverse', {'lat': round(float(lat), 4), 'lon': round(float(lon), 4), 'zoom': 16, 'addressdetails': 1})
        if (data.get('address') or {}).get('country_code') != 'kr':
            raise ValueError('대한민국 영역 밖')
        return self._record(data)
