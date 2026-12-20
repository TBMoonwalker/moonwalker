"""Telegram notifications for custody flips; one send path, shared transport.

The shared MonitoringService owns the transport, the monitoring_enabled gate
and the message format. Each flip kind is a distinct event type:
``accumulation.custody.latched`` (detect), ``.returned`` (deposit return),
``.reverted`` (reverted/cancelled move - custody released), ``.cleared``
(fee-residual clearing), ``.reconciliation_absorbed`` (the venue evidence
reproduced the operator's declared total; the reconciliation markers are
retired) and ``.cross_check`` (balance backstop mismatch).
"""

from __future__ import annotations

from typing import Any

import helper
from service.orders.monitoring import MonitoringService

logging = helper.LoggerFactory.get_logger("logs/accumulation.log", "accumulation")


def build_custody_payload(
    kind: str, *, symbol: str, base: str, message: str, **fields: Any
) -> dict[str, Any]:
    """Build the monitoring payload for one custody event."""
    payload: dict[str, Any] = {
        "lifecycle": "accumulation",
        "symbol": symbol,
        "base": base,
        "kind": kind,
        "message": message,
    }
    payload.update(fields)
    return payload


async def notify_accumulation_custody(
    payload: dict[str, Any], config: dict[str, Any]
) -> None:
    """Send the custody Telegram message for one committed ledger flip.

    A failed send or formatting error is logged and never breaks the ledger
    write that already committed, mirroring the trade-notification rule.
    """
    try:
        await MonitoringService().notify_trade(
            f"accumulation.custody.{payload['kind']}", payload, config
        )
    except Exception:  # noqa: BLE001 - notifications cannot fail committed accounting.
        logging.exception(
            "Accumulation custody notification failed for %s (%s).",
            payload.get("symbol"),
            payload.get("kind"),
        )
