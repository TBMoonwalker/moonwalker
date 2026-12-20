"""Monitoring API endpoints."""

import asyncio
from typing import Any

from controller.responses import json_response
from litestar.connection import Request
from litestar.exceptions import SerializationException
from litestar.handlers import get, post
from litestar.params import FromPath, FromQuery
from litestar.response import File
from service.config import Config
from service.config_redaction import merge_redacted_config_overrides
from service.msv import MINIMUM_SUPPORTED_VERSION, get_msv_baseline
from service.orders.monitoring import MonitoringService
from service.runtime_services import runtime_service_proxy

log_viewer_service = runtime_service_proxy("log_viewer")


@get(path="/monitoring/logs")
async def get_monitoring_log_sources() -> Any:
    """Return available log sources for the monitoring UI."""
    sources = await asyncio.to_thread(log_viewer_service.list_sources)
    return {"sources": sources}


@get(path="/monitoring/logs/{source:str}")
async def get_monitoring_log_source(
    source: FromPath[str],
    cursor: FromQuery[int | None] = None,
    before: FromQuery[int | None] = None,
    limit: FromQuery[int] = 200,
) -> Any:
    """Return tailed or backfilled lines for a monitoring log source."""
    try:
        result = await asyncio.to_thread(
            log_viewer_service.read_source,
            source,
            cursor,
            before,
            limit,
        )
    except ValueError as exc:
        message = str(exc)
        status_code = 404 if "Unknown log source" in message else 400
        return json_response({"error": message}, status_code)
    return result.to_dict()


@get(path="/monitoring/logs/{source:str}/download")
async def download_monitoring_log_source(source: FromPath[str]) -> Any:
    """Download the current file for a monitored allowlisted log source."""
    try:
        log_source, path = await asyncio.to_thread(
            log_viewer_service.get_download_path, source
        )
    except ValueError as exc:
        return json_response({"error": str(exc)}, 404)
    except FileNotFoundError as exc:
        return json_response({"error": str(exc)}, 404)

    return File(
        path=path,
        filename=f"moonwalker-{log_source.source}.log",
        content_disposition_type="attachment",
        media_type="text/plain; charset=utf-8",
    )


@post(path="/monitoring/test")
async def test_monitoring_telegram(request: Request[Any, Any, Any]) -> Any:
    """Send a monitoring test message to Telegram."""
    try:
        payload = await request.json()
    except SerializationException:
        payload = {}
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        return json_response({"error": "Payload must be a JSON object."}, 400)

    config = await Config.instance()
    effective_config = merge_redacted_config_overrides(config.snapshot(), payload)

    monitoring_service = MonitoringService()
    success, message = await monitoring_service.send_test_notification(effective_config)
    if not success:
        return json_response({"error": message}, 400)
    return {"message": message}


@get(path="/monitoring/msv")
async def get_monitoring_msv() -> Any:
    """Report the minimum-supported-version baseline recorded at startup."""
    baseline = get_msv_baseline()
    if baseline is None:
        return {
            "minimum_supported_version": MINIMUM_SUPPORTED_VERSION,
            "status": "unknown",
            "summary": "baseline not yet established",
        }
    return {
        "minimum_supported_version": baseline.minimum_supported_version,
        "floor_config_migration": baseline.floor_config_migration,
        "status": baseline.status,
        "supported": baseline.supported,
        "schema_history_present": baseline.schema_history_present,
        "summary": baseline.summary,
        "upgrade_guidance": baseline.upgrade_guidance,
    }


route_handlers = [
    get_monitoring_msv,
    get_monitoring_log_sources,
    get_monitoring_log_source,
    download_monitoring_log_source,
    test_monitoring_telegram,
]
