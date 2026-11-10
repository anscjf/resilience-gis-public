"""Stable run and dataset fingerprints for GIS analysis exports."""
from collections import OrderedDict
from copy import deepcopy
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
from threading import Lock
from weakref import ref

from urban_support_data import get_support_layers


SCHEMA_VERSION = 2
_DATASET_CACHE_LIMIT = 16
_DATASET_CACHE = OrderedDict()
_CACHE_LOCK = Lock()
_SOURCE_FIELDS = (
    "id", "name", "publisher", "url", "year", "reference_date",
    "reference_year", "reference_years", "retrieved", "scope", "license",
)
_EXTENT_LAYERS = ("sampling_extent", "analysis_boundary", "collection_extent")
_NATIONAL_EXTENT_DEFINITIONS = {
    "analysis_boundary": ("analysis_radius_not_administrative_boundary", "epsg5179_circle_quad_segs64_v1"),
    "collection_extent": ("collection_extent_not_administrative_boundary", "epsg5179_square_v1"),
}
_VALIDATION_FIELDS = (
    "algorithm", "verified", "combinations_total", "combinations_checked",
    "tied_best_count", "objective",
)


def _canonical(value):
    if isinstance(value, dict):
        return {str(key): _canonical(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical(item) for item in value]
    if isinstance(value, float):
        if not isfinite(value):
            return None
        return int(value) if value.is_integer() else value
    if hasattr(value, "item"):
        return _canonical(value.item())
    return value


def _canonical_bytes(value):
    return json.dumps(_canonical(value), ensure_ascii=False, allow_nan=False,
                      sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value):
    return sha256(_canonical_bytes(value)).hexdigest()


def _network_digest(gis):
    graph_path = Path(gis.data_dir) / "graphs.pkl"
    if graph_path.is_file():
        with graph_path.open("rb") as stream:
            digest = sha256()
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest(), "graphs.pkl"
    # A running engine can outlive its disk cache. Keep identifying the
    # loaded network without assuming a missing file equals an empty graph.
    walk, drive = gis.walk, gis.drive
    return _digest({
        "walk": {"nodes": list(walk.nodes(data=True)), "edges": list(walk.edges(data=True))},
        "drive": {"nodes": list(drive.nodes(data=True)), "edges": list(drive.edges(data=True))},
    }), "loaded_graph"


def _source_records(*groups):
    unique = {}
    for group in groups:
        for item in group or []:
            if isinstance(item, dict) and item:
                unique[_canonical_bytes(item)] = item
    return [unique[key] for key in sorted(unique)]


def _describe_extent(bootstrap, extents):
    sampling = extents.get("sampling_extent") or extents.get("analysis_boundary") or {}
    properties = [feature.get("properties", {}) for feature in sampling.get("features", [])]
    return {
        "center_lat_lon": bootstrap.get("center") or bootstrap.get("projectcenter"),
        "sample_radius_m": bootstrap.get("radius_m"),
        "sampling": properties[0] if len(properties) == 1 else None,
        "collection_bounds_lat_lon": bootstrap.get("collection_bounds"),
        "display_bounds_lat_lon": bootstrap.get("bounds"),
    }


def _geometry_inputs(bootstrap, layers, extents, rail):
    """Hash exact source geometry or the inputs that define projected geometry."""
    inputs = {
        name: {"scheme": "source_geojson_v1", "source": collection}
        for name, collection in extents.items()
    }
    center = bootstrap.get("center")
    radius = bootstrap.get("radius_m")
    if center and radius and str(bootstrap.get("area_id", "")).startswith("area_"):
        for name, (kind, scheme) in _NATIONAL_EXTENT_DEFINITIONS.items():
            features = (extents.get(name) or {}).get("features", [])
            properties = features[0].get("properties", {}) if len(features) == 1 else {}
            if (properties.get("kind"), properties.get("distance_crs"), properties.get("radius_m")) == (
                kind, "EPSG:5179", radius
            ):
                inputs[name] = {"scheme": scheme, "center_lat_lon": center, "radius_m": radius}

    rail_coverage = layers.get("station_buffer_coverage")
    if rail_coverage:
        collection = inputs.get("collection_extent") or {}
        district = [
            feature["geometry"] for feature in (layers.get("district") or {}).get("features", [])
            if (feature.get("geometry") or {}).get("type") in {"Polygon", "MultiPolygon"}
        ]
        if collection.get("scheme") == "epsg5179_square_v1" and rail.get("distance_crs") == "EPSG:5179":
            inputs["station_buffer_coverage"] = {"scheme": "rail_collection_extent_v1", "extent": collection}
        elif district and rail.get("distance_crs") == "EPSG:5186" and rail.get("catalog_source"):
            inputs["station_buffer_coverage"] = {
                "scheme": "epsg5186_district_buffer_quad_segs16_v1",
                "district_geometry": district,
                "radius_m": rail.get("radius_m"),
            }
        else:
            inputs["station_buffer_coverage"] = {"scheme": "source_geojson_v1", "source": rail_coverage}
    return inputs


def _dataset(gis, area_id):
    key = (ref(gis), area_id)
    with _CACHE_LOCK:
        if key in _DATASET_CACHE:
            _DATASET_CACHE.move_to_end(key)
            return _DATASET_CACHE[key]
        bootstrap = gis.bootstrap()
        context = gis.get_candidate_context()
        support = get_support_layers(area_id, bootstrap)
        layers = bootstrap.get("layers", {})
        extents = {name: layers[name] for name in _EXTENT_LAYERS if name in layers}
        rail = bootstrap.get("station_buffer_reference") or {}
        sources = _source_records(bootstrap.get("sources"), context.get("sources"), support.get("sources"),
                                  [rail.get("catalog_source")])
        network_sha256, network_basis = _network_digest(gis)
        candidates, origins = context["candidates"], context["demand_points"]
        terrain = bootstrap.get("terrain_coverage")
        status = bootstrap.get("data_status", {})
        geometry = _geometry_inputs(bootstrap, layers, extents, rail)
        support_coverage = support.get("availability", {})
        components = {
            "network": network_sha256,
            "observations": _digest({
                "candidates": candidates,
                "origins": origins,
                "legacy_distances": context.get("distance_matrix_m"),
                "legacy_wheelchair_distances": context.get("wheelchair_distance_matrix_m"),
            }),
            "geometry_inputs": _digest(geometry),
            "rail": _digest({
                "rail_points": layers.get("stations"),
                "rail_buffer_points": layers.get("station_buffer_points"),
                "rail_buffer_reference": rail,
            }),
            "sources": _digest(sources),
            # Coverage summaries and support diagnostics describe the runtime
            # display. The observations and availability below drive analysis.
            "support": _digest({"layers": support.get("layers", {}), "availability": support_coverage}),
        }
        result = {
            "dataset_id": _digest({"schema_version": SCHEMA_VERSION, "area_id": area_id, "inputs": components}),
            "fingerprint_components": components,
            "fingerprint_geometry_schemes": {name: item["scheme"] for name, item in geometry.items()},
            "network_sha256": network_sha256,
            "network_digest_basis": network_basis,
            "candidate_count": len(candidates),
            "sample_count": len(origins),
            "extent": _describe_extent(bootstrap, extents),
            "prepared_at": bootstrap.get("prepared_at"),
            "terrain_coverage": terrain,
            "data_status": status,
            "support_coverage": support_coverage,
            "station_buffer_reference": rail,
            "sources": [{field: row[field] for field in _SOURCE_FIELDS if row.get(field) is not None}
                        for row in sources],
        }
        _DATASET_CACHE[key] = result
        while len(_DATASET_CACHE) > _DATASET_CACHE_LIMIT:
            _DATASET_CACHE.popitem(last=False)
        return result


def analysis_snapshot(gis, request, result, version):
    """Describe the inputs, source observations and search audit behind a result."""
    area_id = request.get("area_id", "dongjak")
    dataset = _dataset(gis, area_id)
    settings = _canonical(request)
    effective_weights = _canonical(result.get("effective_weights") or result.get("weights") or {})
    validation = result.get("validation", {})
    demand = result.get("demand_weight_basis") or {}
    social = (demand.get("social_weights") or {}).get("effective")
    effective = {**settings, "weights": effective_weights}
    if social is not None:
        for key, value in social.items():
            effective[f"{key}_demand_weight"] = value
    run_id = _digest({
        "schema_version": SCHEMA_VERSION,
        "model_version": version,
        "dataset_id": dataset["dataset_id"],
        "settings": effective,
    })
    return {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "model_version": version,
        "area_id": area_id,
        **deepcopy(dataset),
        "settings": settings,
        "effective_weights": effective_weights,
        "validation": {key: validation[key] for key in _VALIDATION_FIELDS if key in validation},
    }
