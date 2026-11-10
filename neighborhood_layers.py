"""Observed administrative-dong and legal-dong layers for map display."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from functools import lru_cache
import json
from pathlib import Path
from statistics import quantiles
from zipfile import ZipFile

from shapely import make_valid
from shapely.geometry import Point, mapping, shape
from shapely.ops import unary_union


SOCIAL_FILE = "seoul_dong_social_2025.json"
AGE_FILE = "kr_dong_age_2026.json"
PRICE_FILE = "kr_legal_prices_2025.zip"
PRICE_BREAKS = [1400, 1800]


@lru_cache(maxsize=4)
def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _read_prices(path, county_codes):
    if not path.is_file():
        return {}, {}
    with ZipFile(path) as bundle:
        names = set(bundle.namelist())
        return json.loads(bundle.read("metadata.json")), {
            code: json.loads(bundle.read(f"{code}.geojson")) for code in county_codes if f"{code}.geojson" in names
        }


def _rank(values, value):
    return (bisect_left(values, value) + bisect_right(values, value)) / (2 * len(values))


def _social_by_code(records, codes, year, *, reference_period=None, age_only=False):
    fields = ("elderly_pct",) if age_only else ("elderly_pct", "disability_pct")
    matches = {str(row["adm_code"]): row for row in records if str(row.get("adm_code")) in codes
               and all(row.get(field) is not None for field in fields)}
    if len(matches) < 3:
        return {}
    values = {field: sorted(row[field] for row in matches.values()) for field in fields}
    scores = {code: sum(_rank(values[field], row[field]) for field in fields) / len(fields)
              for code, row in matches.items()}
    low, high = quantiles(scores.values(), n=3, method="inclusive")
    unit = "administrative_dong_age" if age_only else "administrative_dong"
    return {
        code: {**{field: row[field] for field in fields},
               "social_class": bisect_left([low, high], scores[code]),
               "social_year": year, "social_reference_period": reference_period, "social_unit": unit}
        for code, row in matches.items()
    }


def _polygon(geometry):
    if not geometry.is_valid:
        geometry = make_valid(geometry)
    if geometry.geom_type == "GeometryCollection":
        geometry = unary_union([part for part in geometry.geoms if part.area])
    return geometry


def _clipped(geometry, mask):
    return _polygon(_polygon(geometry).intersection(mask))


def _feature_collection(pairs):
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "geometry": mapping(geometry), "properties": properties}
        for geometry, properties in pairs if geometry.area
    ]}


def _price_properties(properties, county_code, unit, year, local_breaks=None):
    value = properties.get("price_per_m2_manwon")
    n = properties.get("price_n_transactions")
    price_class = None
    if value is not None and n and n >= 30:
        price_class = bisect_left(local_breaks, value) if local_breaks else bisect_right(PRICE_BREAKS, value)
    return {"price_class": price_class, "price_per_m2_manwon": value if price_class is not None else None,
            "price_n_transactions": n, "price_year": year, "price_unit": unit, "county_code": county_code,
            "legal_name": properties.get("legal_dong_name"), "legal_dong_code": properties.get("legal_dong_code"),
            "price_source_id": properties.get("price_source_id"),
            "price_rank_scope": "within_county" if local_breaks else "fixed"}


def enrich_neighborhood_map(layers, mask, admin, data_dir: Path):
    """Add cartographic layers while keeping scoring data at its original scale."""
    districts = layers.get("district", {}).get("features", [])
    if admin is None or not districts:
        return None
    social = _read(data_dir / SOCIAL_FILE)
    ages = _read(data_dir / AGE_FILE)
    mask = _polygon(mask)
    social_metadata, age_metadata = social.get("metadata", {}), ages.get("metadata", {})
    social_year = social_metadata.get("reference_year")
    age_year = age_metadata.get("reference_year")
    admin_codes = defaultdict(set)
    district_codes = {str(feature["properties"]["county_code"]) for feature in districts}
    for row in admin.loc[admin["sgg"].astype(str).isin(district_codes), ["sgg", "adm_cd2"]].itertuples(index=False):
        admin_codes[str(row.sgg)].add(str(row.adm_cd2))
    # Cross between code systems only through verified boundary attributes.
    mois_by_code = {}
    for code, codes in admin_codes.items():
        mois_codes = {value[:5] for value in codes if len(value) == 10 and value.isdigit()}
        if len(mois_codes) == 1:
            mois_by_code[code] = next(iter(mois_codes))
    price_metadata, prices_by_code = _read_prices(data_dir / PRICE_FILE, set(mois_by_code.values()))
    price_year = price_metadata.get("reference_year", 2025)
    dongs_by_code = defaultdict(list)
    for feature in layers.get("dongs", {}).get("features", []):
        dongs_by_code[str(feature["properties"]["county_code"])].append(feature)
    district_prices = {str(feature["properties"]["county_code"]): feature["properties"]
                       for feature in layers.get("prices", {}).get("features", [])}
    all_social, all_prices, bivariate = [], [], []
    social_reference_counts = {}
    price_breaks_by_county = {}
    fine_data = False
    for feature in districts:
        props = feature["properties"]
        code = str(props["county_code"])
        codes = admin_codes[code]
        mois = mois_by_code.get(code)
        region = props.get("regional_context") or {}
        metrics = region.get("metrics", {})
        district = _clipped(shape(feature["geometry"]), mask)
        if not district.area:
            continue
        social_rows = _social_by_code(social.get("records", []), codes, social_year,
                                      reference_period=social_metadata.get("reference_period"))
        if not social_rows:
            social_rows = _social_by_code(ages.get("records", []), codes, age_year,
                                          reference_period=age_metadata.get("reference_period"), age_only=True)
        legal_features = prices_by_code.get(mois, [])
        price_rows = [f["properties"] for f in legal_features]
        values = [p["price_per_m2_manwon"] for p in price_rows if p.get("price_per_m2_manwon") is not None
                  and (p.get("price_n_transactions") or 0) >= 30]
        local_breaks = quantiles(values, n=3, method="inclusive") if len(set(values)) >= 3 else None
        if local_breaks and local_breaks[0] == local_breaks[1]:
            # If a repeated value occupies both percentile cuts, use distinct
            # observed medians to retain two meaningful dividing values.
            local_breaks = quantiles(set(values), n=3, method="inclusive")
        if local_breaks:
            price_breaks_by_county[mois] = local_breaks
        legal_prices = [(shape(f["geometry"]), _price_properties(p, code, "legal_dong", price_year, local_breaks))
                        for f, p in zip(legal_features, price_rows)]
        local_prices = any(p["price_class"] is not None for _, p in legal_prices)
        fine_data |= bool(social_rows) or local_prices

        if social_rows:
            social_reference_counts[code] = {"observed": len(social_rows), "total": len(codes)}
            social_shapes = []
            for dong in dongs_by_code[code]:
                dp = dong["properties"]
                row = social_rows.get(str(dp.get("adm_cd2")))
                if row:
                    reference = {}
                    if row["social_unit"] == "administrative_dong_age":
                        reference = {"county_disability_pct": metrics.get("registered_disability_rate_pct"),
                                     "county_disability_year": region.get("year")}
                    social_shapes.append((_clipped(shape(dong["geometry"]), district),
                                          {**row, **reference, "county_code": code, "adm_code": str(dp["adm_cd2"]),
                                           "adm_name": dp.get("name")}))
        elif region.get("map_social_class") is not None:
            social_shapes = [(district, {"social_class": region["map_social_class"], "social_unit": "county",
                                         "county_code": code, "social_year": region.get("year"),
                                         "elderly_pct": metrics.get("older_rate_pct"),
                                         "disability_pct": metrics.get("registered_disability_rate_pct")})]
        else:
            social_shapes = []
        county_price = district_prices.get(code)
        if local_prices:
            price_shapes = [(_clipped(geometry, district), p) for geometry, p in legal_prices]
        elif county_price:
            price_shapes = [(district, _price_properties(county_price, code, "county",
                                                         county_price.get("price_reference_date")))]
        else:
            price_shapes = []
        all_social.extend(social_shapes)
        all_prices.extend(price_shapes)
        for social_geom, social_props in social_shapes:
            for price_geom, price_props in price_shapes:
                if social_geom.intersects(price_geom):
                    bivariate.append((_clipped(social_geom, price_geom), {**social_props, **price_props}))

    if not fine_data:
        return None
    layers.update(map_social=_feature_collection(all_social), map_prices=_feature_collection(all_prices),
                  map_bivariate=_feature_collection(bivariate))
    social_props = [f["properties"] for f in layers["map_social"]["features"]]
    price_props = [f["properties"] for f in layers["map_prices"]["features"] if f["properties"]["price_class"] is not None]
    social_units = {p["social_unit"] for p in social_props}
    price_scopes = {p["price_rank_scope"] for p in price_props}
    return {
        "social_units": sorted(social_units),
        "price_units": sorted({p["price_unit"] for p in price_props}),
        "social_years": sorted({str(p["social_year"]) for p in social_props if p["social_year"]}),
        "price_years": sorted({str(p["price_year"]) for p in price_props if p["price_year"]}),
        "social_scope": "within_county" if social_reference_counts else "national_counties",
        "social_reference_counts": social_reference_counts,
        "social_dong_count": sum(p["social_unit"] != "county" for p in social_props),
        "legal_dong_count": sum(p["price_unit"] == "legal_dong" for p in price_props),
        "price_scope": next(iter(price_scopes)) if len(price_scopes) == 1 else "mixed" if price_scopes else "fixed",
        "price_breaks_by_county": price_breaks_by_county,
        "price_breaks_manwon_per_m2": PRICE_BREAKS,
        "social_source": social_metadata if "administrative_dong" in social_units else None,
        "age_sources": [age_metadata] if "administrative_dong_age" in social_units else [],
        "price_source": price_metadata if any(p["price_unit"] == "legal_dong" for p in price_props) else None,
    }


def link_neighborhood_points(layers, *collections):
    """Link observed map units to exact point locations, leaving overlaps unknown."""
    social = [(shape(feature["geometry"]), feature["properties"])
              for feature in layers.get("map_social", {}).get("features", [])
              if feature["properties"]["social_unit"] in {"administrative_dong", "administrative_dong_age"}]
    prices = [(shape(feature["geometry"]), feature["properties"])
              for feature in layers.get("map_prices", {}).get("features", [])
              if feature["properties"]["price_unit"] == "legal_dong"]
    for collection in collections:
        for point in collection:
            location = Point(point["lon"], point["lat"])
            local = {"assignment": "unique_polygon_covers"}
            matched_social = [props for polygon, props in social if polygon.covers(location)]
            if len(matched_social) == 1 and matched_social[0]["adm_code"] == point.get("adm_cd2"):
                local["social"] = matched_social[0]
            matched_prices = [props for polygon, props in prices if polygon.covers(location)]
            if len(matched_prices) == 1 and matched_prices[0]["price_class"] is not None:
                local["price"] = matched_prices[0]
            if len(local) > 1:
                point["neighborhood_context"] = local
