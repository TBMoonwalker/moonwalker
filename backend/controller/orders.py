"""Order API endpoints."""

import re
from typing import Any

from controller.responses import json_response
from litestar.connection import Request
from litestar.exceptions import SerializationException
from litestar.handlers import get, post
from litestar.params import FromPath
from service.config import Config
from service.orders import manual_orders
from service.orders.placement import intents
from service.orders.placement.repair import (
    PlacementRepairConflict,
    PlacementRepairError,
    PlacementRepairNotFound,
)
from service.runtime_services import runtime_service_proxy

order_lifecycle = runtime_service_proxy("order_lifecycle")
placement_repair = runtime_service_proxy("placement_repair")
OPERATION_ID_HEADER = "x-moonwalker-operation-id"
OPERATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def _operation_id_from_request(request: Request[Any, Any, Any]) -> str | None:
    """Validate an optional client identity for one confirmed operator action."""
    operation_id = str(request.headers.get(OPERATION_ID_HEADER) or "").strip()
    if not operation_id:
        return None
    if not OPERATION_ID_PATTERN.fullmatch(operation_id):
        raise ValueError(
            "X-Moonwalker-Operation-Id must be 1-64 letters, numbers, or ._:-"
        )
    return operation_id


async def _requested_manual_order_type(
    request: Request[Any, Any, Any],
) -> str | None:
    """Read the optional manual order type from query parameters or body.

    An absent type keeps the historical market behavior. The shared
    manual-order service validates the value.
    """
    raw_type = request.query_params.get("type")
    if raw_type is not None:
        return str(raw_type)
    try:
        payload = await request.json()
    except SerializationException:
        return None
    if isinstance(payload, dict):
        raw_type = payload.get("type")
        if raw_type is not None:
            return str(raw_type)
    return None


async def _requested_manual_limit_price(
    request: Request[Any, Any, Any],
) -> Any | None:
    """Read the manual limit price from query parameters or body.

    The raw value is passed to the lifecycle untouched; a manual limit buy
    without a price is a typed rejection there, never a silent fallback.
    """
    raw_price = request.query_params.get("price")
    if raw_price is not None:
        return raw_price
    try:
        payload = await request.json()
    except SerializationException:
        return None
    if isinstance(payload, dict):
        raw_price = payload.get("price")
        if raw_price is not None:
            return raw_price
    return None


@post(path="/orders/sell/{symbol:str}", status_code=200)
async def sell_order(
    symbol: FromPath[str],
    request: Request[Any, Any, Any],
) -> Any:
    """Create a sell order for the specified symbol.

    Args:
        symbol: Trading pair symbol (e.g., "BTCUSDT").
        request: HTTP request carrying an optional durable operation ID.

    Returns:
        Legacy result status plus the typed mutation result.

    Example:
        {"result": "sell", "mutation": {"status": "applied", ...}}
    """
    config = await Config.instance()
    try:
        operation_id = _operation_id_from_request(request)
    except ValueError as exc:
        return json_response({"result": "", "error": str(exc)}, 400)
    mutation = await order_lifecycle.receive_sell_signal_result(
        symbol,
        config,
        operation_id=operation_id,
    )
    return {
        "result": "sell" if mutation.applied else "",
        "mutation": mutation.to_dict(),
    }


@post(path="/orders/buy/{symbol:str}/{ordersize:str}", status_code=200)
async def buy_order(
    symbol: FromPath[str],
    ordersize: FromPath[str],
    request: Request[Any, Any, Any],
) -> Any:
    """Create a buy order for the specified symbol and size.

    The optional ``type`` selects the manual order type: an absent type or
    ``market`` places the market buy; ``limit`` arms a resting manual limit
    buy whose ``price`` (query or body) must conform to exchange precision.
    The lifecycle receives a plain config snapshot, so the capital-admission
    contract sees a mapping rather than the Config singleton.

    Args:
        symbol: Trading pair symbol (e.g., "BTCUSDT").
        ordersize: Order size in quote currency.
        request: HTTP request carrying an optional durable operation ID,
            optional manual order type, and the limit price for type=limit.

    Returns:
        Legacy result status plus the typed mutation result.

    Example:
        {"result": "new_so", "mutation": {"status": "applied", ...}}
    """
    config_service = await Config.instance()
    try:
        operation_id = _operation_id_from_request(request)
    except ValueError as exc:
        return json_response({"result": "", "error": str(exc)}, 400)
    requested_type = await _requested_manual_order_type(request)
    order_type = manual_orders.resolve_manual_order_type(requested_type)
    if order_type is None:
        return json_response(
            {"result": "", "error": f"Unsupported manual order type: {requested_type}"},
            400,
        )
    try:
        if order_type == manual_orders.MANUAL_ORDER_TYPE_LIMIT:
            price_raw = await _requested_manual_limit_price(request)
            mutation = await order_lifecycle.receive_manual_limit_buy_result(
                symbol,
                ordersize,
                config_service.snapshot(),
                price_raw=price_raw,
                operation_id=operation_id,
            )
        else:
            mutation = await order_lifecycle.receive_buy_signal_result(
                symbol,
                ordersize,
                config_service.snapshot(),
                operation_id=operation_id,
            )
    except ValueError as exc:
        # Documented input contract: numeric coercion failures (e.g. a
        # non-numeric order size reaching float(ordersize)) are 400s, not
        # unhandled 500s.
        return json_response({"result": "", "error": str(exc)}, 400)
    return {
        "result": "new_so" if mutation.applied else "",
        "mutation": mutation.to_dict(),
    }


@post(path="/orders/stop/{symbol:str}", status_code=200)
async def stop_order(symbol: FromPath[str]) -> dict[str, Any]:
    """Stop an active order for the specified symbol.

    Args:
        symbol: Trading pair symbol (e.g., "BTCUSDT").

    Returns:
        Dictionary with result status.

    Example:
        {"result": "stop"} or {"result": ""}
    """
    config = await Config.instance()
    mutation = await order_lifecycle.receive_stop_signal_result(symbol, config)
    return {
        "result": "stop" if mutation.applied else "",
        "mutation": mutation.to_dict(),
    }


@post(path="/orders/cancel-manual-limit/{symbol:str}", status_code=200)
async def cancel_manual_limit_order(
    symbol: FromPath[str],
    request: Request[Any, Any, Any],
) -> Any:
    """Cancel the deal's armed manual limit buy (explicit operator command).

    The cancel runs through the lifecycle's confirmed-cancel path: a
    confirmed cancel clears the armed slot and releases the reserved quote;
    an uncertain outcome stays indeterminate or quarantined (fail-closed).
    The optional durable operation id deduplicates replays of the same
    cancel request; a different payload under one id is a typed mismatch.

    Args:
        symbol: Trading pair symbol (e.g., "BTCUSDT").
        request: HTTP request carrying an optional durable operation ID.

    Returns:
        Legacy result status plus the typed mutation result.

    Example:
        {"result": "cancel", "mutation": {"status": "applied", ...}}
    """
    config_service = await Config.instance()
    try:
        operation_id = _operation_id_from_request(request)
    except ValueError as exc:
        return json_response({"result": "", "error": str(exc)}, 400)
    mutation = await order_lifecycle.cancel_manual_limit_order(
        symbol,
        config_service.snapshot(),
        operation_id=operation_id,
    )
    return {
        "result": "cancel" if mutation.applied else "",
        "mutation": mutation.to_dict(),
    }


@post(path="/orders/buy/manual")
async def add_manual_buy(request: Request[Any, Any, Any]) -> Any:
    """Append a manual buy row without placing an exchange order."""
    try:
        payload = await request.json()
    except SerializationException:
        return json_response(
            {"result": "", "error": "Payload must be a JSON object"}, 400
        )

    if not isinstance(payload, dict):
        return json_response(
            {"result": "", "error": "Payload must be a JSON object"}, 400
        )

    required_keys = ("symbol", "date", "price", "amount")
    missing = [key for key in required_keys if key not in payload]
    if missing:
        return json_response(
            {"result": "", "error": f"Missing required fields: {', '.join(missing)}"},
            400,
        )

    config = await Config.instance()
    try:
        result = await order_lifecycle.receive_manual_buy_add(
            symbol=str(payload.get("symbol", "")),
            date_input=payload.get("date"),
            price_raw=payload.get("price"),
            amount_raw=payload.get("amount"),
            config=config.snapshot(),
        )
    except ValueError as exc:
        return json_response({"result": "", "error": str(exc)}, 400)

    return {"result": "manual_so", "data": result}


def _placement_repair_error_response(exc: PlacementRepairError) -> Any:
    """Map one repair-service error to its HTTP contract."""
    if isinstance(exc, PlacementRepairNotFound):
        return json_response({"error": str(exc), "code": "not_found"}, 404)
    if isinstance(exc, PlacementRepairConflict):
        return json_response({"error": str(exc), "code": "conflict"}, 409)
    return json_response({"error": str(exc), "code": "invalid_request"}, 400)


@get(path="/orders/placement-recovery")
async def list_placement_recovery(request: Request[Any, Any, Any]) -> Any:
    """List quarantined placement intents that keep the startup gate closed.

    Returns:
        The quarantined intents with the operator-facing details needed to
        repair or dismiss each one.

    Example:
        {"intents": [{"operation_id": "limit_sell-...", "state":
        "quarantined", "reason_code": "...", ...}]}
    """
    intents = await placement_repair.list_quarantined()
    return {
        "intents": intents,
        "recovery_mode": request.scope.get("state", {}).get("moonwalker_recovery_mode"),
    }


@post(path="/orders/placement-recovery/{operation_id:str}/repair", status_code=200)
async def repair_placement_intent(operation_id: FromPath[str]) -> Any:
    """Look up one quarantined intent and apply its terminal evidence.

    Lookup-only: this never submits, cancels, or otherwise changes exchange
    state. Confirmed evidence is persisted through the shared recovery path;
    inconclusive evidence leaves the intent quarantined.

    Args:
        operation_id: Durable identity of the quarantined placement.

    Returns:
        The repair outcome: completed, rejected, or unchanged with the
        operator-facing next step.
    """
    config_service = await Config.instance()
    try:
        return await placement_repair.repair(
            operation_id,
            config_service.snapshot(),
            config_provider=config_service.snapshot,
        )
    except PlacementRepairError as exc:
        return _placement_repair_error_response(exc)
    except ValueError as exc:
        # release_quarantine reports a row that left quarantine underfoot
        # with a bare ValueError; surface it as the same conflict contract.
        return _placement_repair_error_response(PlacementRepairConflict(str(exc)))


@post(
    path="/orders/placement-recovery/{operation_id:str}/dismiss",
    status_code=200,
)
async def dismiss_placement_intent(
    operation_id: FromPath[str],
    request: Request[Any, Any, Any],
) -> Any:
    """Record one explicit operator dismissal of a quarantined intent.

    The dismissal note is stored on the row as the audit trail for an
    operator decision made outside the exchange lookup path.

    Args:
        operation_id: Durable identity of the quarantined placement.
        request: JSON body carrying the required "note".

    Returns:
        The dismissal outcome with the terminal state.
    """
    try:
        payload = await request.json()
    except SerializationException:
        return json_response(
            {"error": "Payload must be a JSON object", "code": "invalid_request"},
            400,
        )
    if not isinstance(payload, dict):
        return json_response(
            {"error": "Payload must be a JSON object", "code": "invalid_request"},
            400,
        )
    note = payload.get("note")
    if not isinstance(note, str) or not note.strip():
        return json_response(
            {
                "error": "A dismissal note is required.",
                "code": "invalid_request",
            },
            400,
        )
    try:
        return await placement_repair.dismiss(operation_id, note)
    except PlacementRepairError as exc:
        return _placement_repair_error_response(exc)
    except ValueError as exc:
        # release_quarantine reports a row that left quarantine underfoot
        # with a bare ValueError; surface it as the same conflict contract.
        return _placement_repair_error_response(PlacementRepairConflict(str(exc)))


@get(path="/orders/manual-order-notices/{symbol:path}")
async def list_manual_order_notices(symbol: FromPath[str]) -> dict[str, Any]:
    """List the journal-derived manual-order notices for one symbol.

    The t7 banner contract's feed: ManualOrderNotice records for confirmed
    engine cancels (``engine_cancel``, naming the TP/SL/autopilot engine
    sell context) and fail-closed manual-order placements or cancels
    (``failure``, naming the condition plus its unblock action), scoped to
    the requested symbol. The placement-recovery listing does not surface
    these: successful engine cancels retire their journal row and aborted
    engine cancels leave unlisted INDETERMINATE/RECONCILING rows.

    Args:
        symbol: Trading pair symbol (e.g., "BTCUSDT" or "BTC/USDC").

    Returns:
        The scoped notice records, newest first.

    Example:
        {"notices": [{"id": "cancel-...", "symbol": "BTC/USDC", "kind":
        "engine_cancel", "engine_sell_context": "TP", ...}]}
    """
    # Litestar 2.25's path converter delivers a slash-bearing symbol to the
    # handler WITH a leading slash ('/BTC/USDC' - the routing trie
    # normalizes the remainder); the journal stores the intact symbol, so
    # normalize here. The direct-call form ('BTC/USDC') and slash-free
    # symbols pass through untouched.
    if symbol.startswith("/"):
        symbol = symbol[1:]
    try:
        notices = await intents.list_manual_order_notices(symbol)
    except intents.ManualOrderNoticeReadError:
        # Scoped re-verification #5 P2 (T47): a journal read failure is a
        # distinguishable HTTP failure — never 200 + empty (the client
        # would cache the erroneous empty as a successful read). The
        # client retains its last successful banner and retries.
        return json_response(
            {
                "error": "Manual order notice feed temporarily unavailable.",
            },
            503,
        )
    return {"notices": notices}


route_handlers = [
    sell_order,
    buy_order,
    stop_order,
    cancel_manual_limit_order,
    add_manual_buy,
    list_placement_recovery,
    repair_placement_intent,
    dismiss_placement_intent,
    list_manual_order_notices,
]
