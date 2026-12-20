"""Trade API endpoints."""

import asyncio
import json
from collections.abc import AsyncGenerator
from typing import Any

import helper
from controller.responses import json_response
from helper.async_completion import finish_before_cancellation
from litestar.exceptions import WebSocketDisconnect
from litestar.handlers import get, post, websocket_stream
from litestar.params import FromPath, FromQuery
from service.accumulation.csv_accounting import declared_purchase_history
from service.config import Config
from service.orders.contracts.order_persistence import (
    invalidate_analytics_overview_cache,
)
from service.orders.contracts.order_requests import normalize_order_symbol
from service.runtime_services import runtime_service_proxy
from service.websocket_fanout import WebSocketFanout

logging = helper.LoggerFactory.get_logger("logs/controller.log", "controller")
trades = runtime_service_proxy("trades")
delisting_protection = runtime_service_proxy("delisting_protection")
trading_controls = runtime_service_proxy("trading_controls")
trade_replay_indicators = runtime_service_proxy("trade_replay_indicators")


def _json_dumps(payload: Any) -> str:
    return json.dumps(payload, default=str)


@helper.async_ttl_cache(maxsize=1, ttl=2)
async def _get_open_trades_cached() -> list[dict[str, Any]]:
    return await trades.get_open_trades()


@helper.async_ttl_cache(maxsize=1, ttl=2)
async def _get_closed_trades_cached() -> list[dict[str, Any]]:
    return await trades.get_closed_trades()


@helper.async_ttl_cache(maxsize=1, ttl=2)
async def _get_unsellable_trades_cached() -> list[dict[str, Any]]:
    return await trades.get_unsellable_trades()


async def invalidate_trade_read_caches() -> None:
    """Invalidate service and controller trade caches after bulk replacement."""
    await trades.invalidate_trade_caches()
    for cached_reader in (
        _get_open_trades_cached,
        _get_closed_trades_cached,
        _get_unsellable_trades_cached,
    ):
        cache_clear = getattr(cached_reader, "cache_clear", None)
        if cache_clear is not None:
            await cache_clear()
    # ClosedTrades mutations (delete, backup/restore replacement) must not
    # leave the analytics overview serving deleted rows for the full TTL.
    await invalidate_analytics_overview_cache()


async def _build_open_trades_payload() -> str:
    """Build serialized payload for open-trades stream."""
    output = await _get_open_trades_cached()
    return _json_dumps(delisting_protection.enrich_open_trades(output))


async def _authoritative_open_trades_rows() -> list[dict[str, Any]]:
    """Read the authoritative (no-cache) open-trades state.

    The request/response round-trip makes the result provably reflect
    state committed before the read — a wall-clock feed-frame receipt
    cannot prove that (a frame the server built before a repair can be
    delivered after the repair response). Shared by the recovery
    fresh-producer and the snapshot route.
    """
    output = await finish_before_cancellation(
        trades.get_open_trades(raise_on_error=True), name="fresh-open-trades"
    )
    return delisting_protection.enrich_open_trades(output)


async def _build_open_trades_fresh_payload() -> str:
    """Build an authoritative open-trade snapshot for recovery clients."""
    return _json_dumps(await _authoritative_open_trades_rows())


async def _build_closed_trades_payload() -> str:
    """Build serialized payload for closed-trades stream."""
    output = await _get_closed_trades_cached()
    return _json_dumps(output)


async def _build_unsellable_trades_payload() -> str:
    """Build serialized payload for unsellable-trades stream."""
    output = await _get_unsellable_trades_cached()
    return _json_dumps(output)


_open_trades_fanout = WebSocketFanout(
    name="open_trades",
    interval_seconds=5,
    producer=_build_open_trades_payload,
    fresh_producer=_build_open_trades_fresh_payload,
    logger=logging,
)
_closed_trades_fanout = WebSocketFanout(
    name="closed_trades",
    interval_seconds=5,
    producer=_build_closed_trades_payload,
    logger=logging,
)
_unsellable_trades_fanout = WebSocketFanout(
    name="unsellable_trades",
    interval_seconds=5,
    producer=_build_unsellable_trades_payload,
    logger=logging,
)


async def start_websocket_fanout() -> None:
    """Start shared websocket fan-out workers for trades streams."""
    await _open_trades_fanout.start()
    await _closed_trades_fanout.start()
    await _unsellable_trades_fanout.start()


async def stop_websocket_fanout() -> None:
    """Stop shared websocket fan-out workers for trades streams."""
    await _open_trades_fanout.stop()
    await _closed_trades_fanout.stop()
    await _unsellable_trades_fanout.stop()


@websocket_stream(path="/trades/open", warn_on_data_discard=False)
async def open_trades(recovery: FromQuery[bool] = False) -> AsyncGenerator[str, None]:
    """WebSocket endpoint for streaming open trades data every 5 seconds."""
    try:
        async for output in _open_trades_fanout.subscribe(
            require_new_production=recovery
        ):
            yield output
    except (asyncio.CancelledError, WebSocketDisconnect):
        logging.info("Client disconnected from open trades WebSocket")
        return


@get(path="/trades/open/snapshot")
async def open_trades_snapshot() -> list[dict[str, Any]]:
    """Authoritative open-trades snapshot for post-recovery confirmation.

    The manual-buy dialog's flagged fresh-id mint consults this route to
    prove the deal's current position: the request is issued after the
    repair response, so the no-cache read provably reflects committed
    state (a stream frame's receipt time cannot prove that).
    """
    return await _authoritative_open_trades_rows()


@websocket_stream(path="/trades/closed", warn_on_data_discard=False)
async def closed_trades() -> AsyncGenerator[str, None]:
    """WebSocket endpoint for streaming closed trades data every 5 seconds."""
    try:
        async for output in _closed_trades_fanout.subscribe():
            yield output
    except (asyncio.CancelledError, WebSocketDisconnect):
        logging.info("Client disconnected from closed trades WebSocket")
        return


@websocket_stream(path="/trades/unsellable", warn_on_data_discard=False)
async def unsellable_trades() -> AsyncGenerator[str, None]:
    """WebSocket endpoint for streaming unsellable trades data every 5 seconds."""
    try:
        async for output in _unsellable_trades_fanout.subscribe():
            yield output
    except (asyncio.CancelledError, WebSocketDisconnect):
        logging.info("Client disconnected from unsellable trades WebSocket")
        return


@get(path="/trades/closed/length")
async def closed_trades_length() -> dict[str, Any]:
    """Get the count of closed trades."""
    response = await trades.get_closed_trades_length()
    return {"result": response}


@get(path="/trades/closed/{page:str}")
async def closed_trades_pagination(
    page: FromPath[str],
    sort_key: FromQuery[str | None] = None,
    sort_dir: FromQuery[str | None] = None,
) -> Any:
    """Get paginated closed trades data."""
    try:
        page_number = int(page)
    except ValueError:
        return json_response({"result": "", "error": "page must be an integer"}, 400)
    if page_number < 0:
        return json_response({"result": "", "error": "page must be non-negative"}, 400)
    # QA 2026-12-09 ISSUE-002 ruling: unknown sort parameters are rejected
    # at the boundary instead of silently falling back to default ordering.
    sort_error = trades.closed_trade_sort_error(sort_key, sort_dir)
    if sort_error:
        return json_response({"result": "", "error": sort_error}, 400)
    response = await trades.get_closed_trades(
        page_number,
        sort_key=sort_key,
        sort_direction=sort_dir,
    )
    return {"result": response}


@get(path="/trades/executions/{deal_id:str}")
async def trade_executions(
    deal_id: FromPath[str],
) -> dict[str, Any]:
    """Get execution rows for one trade deal."""
    response = await trades.get_trade_executions(
        deal_id,
    )
    return {"result": response, **await declared_purchase_history(deal_id)}


@get(
    path="/trades/replay/indicators/{deal_id:str}/{timerange:str}/{start:str}/{end:str}"
)
async def trade_replay_indicator_series(
    deal_id: FromPath[str],
    timerange: FromPath[str],
    start: FromPath[str],
    end: FromPath[str],
) -> dict[str, Any]:
    """Get strategy indicator overlays for one trade replay chart."""
    response = await trade_replay_indicators.get_indicators(
        deal_id,
        timerange,
        start,
        end,
    )
    return {"result": response}


@post(path="/trades/closed/delete/{trade_id:str}")
async def closed_trade_delete(trade_id: FromPath[str]) -> Any:
    """Delete a closed trade by ID."""
    try:
        trade_identifier = int(trade_id)
    except ValueError:
        return json_response({"result": "", "error": "Invalid trade id."}, 400)

    deleted = await trades.delete_closed_trade(trade_identifier)
    if deleted:
        await invalidate_analytics_overview_cache()
        return {"result": "deleted"}
    return json_response({"result": "", "error": "Trade not found."}, 404)


@post(path="/trades/unsellable/delete/{trade_id:str}")
async def unsellable_trade_delete(trade_id: FromPath[str]) -> Any:
    """Delete an unsellable trade by ID after manual cleanup."""
    try:
        trade_identifier = int(trade_id)
    except ValueError:
        return json_response({"result": "", "error": "Invalid trade id."}, 400)

    deleted = await trades.delete_unsellable_trade(trade_identifier)
    if deleted:
        return {"result": "deleted"}
    return json_response({"result": "", "error": "Trade not found."}, 404)


@post(path="/trades/unsellable/delete/all")
async def unsellable_trades_delete_all() -> Any:
    """Delete all unsellable trades after manual cleanup."""
    deleted_count = await trades.delete_all_unsellable_trades()
    if deleted_count is None:
        return json_response(
            {"result": "", "error": "Failed deleting unsellable trades."},
            500,
        )
    return {"result": "deleted", "count": deleted_count}


@post(path="/trades/mission/pause/{symbol:str}")
async def mission_pause(symbol: FromPath[str]) -> Any:
    """Pause automation for one open mission."""
    try:
        normalized_symbol = normalize_order_symbol(symbol)
    except ValueError as exc:
        return json_response({"result": "", "error": str(exc)}, 400)

    config = await Config.instance()
    result = await trading_controls.pause_mission(normalized_symbol, config.snapshot())
    if result.status == "not_found":
        return json_response({"result": "", "error": result.message}, 404)
    if result.status in {"tp_cancel_failed", "lifecycle_required"}:
        return json_response(
            {
                "result": "",
                "error": result.message,
                "status": result.status,
                "symbol": result.symbol,
                "automation_paused": result.automation_paused,
            },
            409,
        )
    return {
        "result": result.status,
        "message": result.message,
        "status": result.status,
        "symbol": result.symbol,
        "automation_paused": result.automation_paused,
    }


@post(path="/trades/mission/resume/{symbol:str}")
async def mission_resume(symbol: FromPath[str]) -> Any:
    """Resume automation for one open mission."""
    try:
        normalized_symbol = normalize_order_symbol(symbol)
    except ValueError as exc:
        return json_response({"result": "", "error": str(exc)}, 400)

    result = await trading_controls.resume_mission(normalized_symbol)
    if result.status == "not_found":
        return json_response({"result": "", "error": result.message}, 404)
    if result.status == "lifecycle_required":
        return json_response({"result": "", "error": result.message}, 409)
    return {
        "result": result.status,
        "message": result.message,
        "status": result.status,
        "symbol": result.symbol,
        "automation_paused": result.automation_paused,
    }


route_handlers = [
    open_trades,
    open_trades_snapshot,
    closed_trades,
    unsellable_trades,
    closed_trades_length,
    closed_trades_pagination,
    trade_executions,
    trade_replay_indicator_series,
    unsellable_trades_delete_all,
    closed_trade_delete,
    unsellable_trade_delete,
    mission_pause,
    mission_resume,
]
