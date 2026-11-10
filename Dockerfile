# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    PORT=7860

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN python -m pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && python -c 'import rasterio'

RUN groupadd --gid 1000 gis \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin gis

# Explicit runtime allowlist: reports, launchers and credentials are never copied.
COPY app.py ai_engine.py gis_engine.py national_gis.py national_stats.py \
     area_service.py region_search.py gis_layers.py deploy_server.py \
     climate_accessibility.py urban_support_data.py planning_service.py housing_prices.py neighborhood_layers.py analysis_snapshot.py journey_service.py journey_transit.py ./
COPY static/ ./static/
COPY --chown=1000:1000 data/ ./data/
RUN chmod -R u+rwX,go+rX /app/data

USER 1000:1000
EXPOSE 7860
STOPSIGNAL SIGTERM

HEALTHCHECK --interval=30s --timeout=8s --start-period=120s --retries=3 \
    CMD ["python", "deploy_server.py", "--healthcheck"]

ENTRYPOINT ["python", "deploy_server.py"]
