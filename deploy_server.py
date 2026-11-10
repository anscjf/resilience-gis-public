"""Fail-closed container entrypoint and JSON readiness probe.

The GIS app keeps jobs and models in process memory, so this launcher always
uses one Uvicorn worker. No external AI credentials or extra Python packages
are required beyond requirements.txt.
"""
from __future__ import annotations

import argparse
import importlib
import json
import logging
import os
from pathlib import Path
import tempfile
from typing import Any, Mapping
import urllib.request


ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger("climategis.deploy")

# Set before importing NumPy/scikit-learn via app.engines(). Docker also sets
# these explicitly; setdefault preserves an operator's deliberate overrides.
for _name in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_name, "1")


def configured_port(environ: Mapping[str, str] | None = None) -> int:
    values = os.environ if environ is None else environ
    try:
        port = int(values.get("PORT", "7860"))
    except (TypeError, ValueError) as exc:
        raise ValueError("PORT must be an integer from 1 to 65535.") from exc
    if not 1 <= port <= 65535:
        raise ValueError("PORT must be an integer from 1 to 65535.")
    return port


def preflight() -> Any:
    """Load the real engines before binding a public port; never swallow errors."""
    application = importlib.import_module("app")
    gis, ai = application.engines()
    if gis is None or ai is None:
        raise RuntimeError("GIS and analysis engines must both initialize.")
    application.planning()
    importlib.import_module("national_stats")
    # National GIS and geocoding caches are written below this directory.
    # The temporary probe is removed immediately, including on failure.
    with tempfile.TemporaryFile(prefix=".deploy-write-check-", dir=ROOT / "data") as probe:
        probe.write(b"ready")
        probe.flush()
    return application


def healthcheck(port: int) -> int:
    """A 200 response alone is insufficient: the original app can return 200
    while reporting engine initialization failure in its JSON body.
    """
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/api/health", timeout=5) as response:
            body = json.load(response)
            if (response.status != 200 or body.get("status") != "ok"
                    or body.get("app_id") != "climategis-studio"
                    or body.get("ui_profile") != "public"
                    or body.get("engine_error") is not None):
                return 1
    except Exception:
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--healthcheck", action="store_true")
    modes.add_argument("--preflight-only", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        port = configured_port()
    except ValueError as exc:
        LOGGER.error("%s", exc)
        return 2
    if args.healthcheck:
        return healthcheck(port)
    try:
        application = preflight()
    except Exception:
        LOGGER.exception("Engine/data preflight failed; server will not start.")
        return 1
    LOGGER.info("Engine/data preflight passed.")
    if args.preflight_only:
        return 0
    import uvicorn

    uvicorn.run(application.app, host="0.0.0.0", port=port, workers=1, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
