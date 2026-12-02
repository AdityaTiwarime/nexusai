"""Prometheus scrape endpoint (served at /metrics, outside the API prefix).

Not routed by the public proxy (nginx only forwards /api), so in the bundled deployments
only Prometheus on the internal network reaches it. If NEXUS_METRICS_TOKEN is set, a
scraper must also present it as a Bearer token.
"""

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.api.deps import get_settings_dep
from app.core.config import Settings

router = APIRouter(include_in_schema=False)


@router.get("/metrics")
async def metrics(
    settings: Annotated[Settings, Depends(get_settings_dep)],
    authorization: Annotated[str | None, Header()] = None,
) -> Response:
    if not settings.metrics_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    token = settings.metrics_token.get_secret_value()
    if token:
        sent = (authorization or "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(sent.encode(), token.encode()):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Metrics token required")
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
