"""Shared accumulation decision identity and its lifecycle vocabulary.

The identity binds a decision to one account, activation, version and state
revision, so lifecycle snapshots can reject stale decisions without orders
depending on the accumulation mode engine. This module is part of the
stdlib-only ``trading`` leaf: ``accumulation/contracts.py`` re-exports its
public types and ``orders`` reads them through the lazy ``service.trading``
public surface.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID


class AccumulationLifecycle(StrEnum):
    """Durable lifecycle states; WAIT reasons do not imply a latched pause."""

    VALIDATING = "validating"
    ENABLED = "enabled"
    BLOCKED = "blocked"
    PAUSED = "paused"
    SWITCHING = "switching"
    SELLING_PARTIAL = "selling_partial"
    CLOSING = "closing"
    STOPPED = "stopped"


class AccumulationStateError(ValueError):
    """Persisted accumulation state is invalid and must block evaluation."""


def _integer(payload: dict[str, Any], name: str, minimum: int = 0) -> int:
    value = payload.get(name)
    if type(value) is not int or value < minimum:
        raise AccumulationStateError(f"Invalid {name}.")
    return value


def _text(payload: dict[str, Any], name: str, limit: int) -> str:
    value = payload.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise AccumulationStateError(f"Invalid {name}.")
    return value


@dataclass(frozen=True)
class AccumulationIdentity:
    """Bind a decision to one account, activation, version and state revision."""

    activation_id: str
    account_scope: str
    generation: str
    state: AccumulationLifecycle
    explicitly_paused: bool
    strategy_version_id: int
    strategy_slug: str
    strategy_version: int
    observation_epoch: int
    baseline_close_ms: int
    revision: int
    consumption_revision: int

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> AccumulationIdentity:
        """Reject incomplete identities instead of defaulting them to fresh state."""
        if not isinstance(payload, dict) or set(payload) != set(
            cls.__dataclass_fields__
        ):
            raise AccumulationStateError("Incomplete or unknown accumulation identity.")
        if type(payload.get("explicitly_paused")) is not bool:
            raise AccumulationStateError("Invalid explicitly_paused.")
        try:
            activation_id = str(UUID(_text(payload, "activation_id", 36)))
            generation = str(UUID(_text(payload, "generation", 36)))
            state = AccumulationLifecycle(payload.get("state"))
        except (TypeError, ValueError) as exc:
            raise AccumulationStateError(
                "Invalid accumulation lifecycle identity."
            ) from exc
        return cls(
            activation_id=activation_id,
            account_scope=_text(payload, "account_scope", 128),
            generation=generation,
            state=state,
            explicitly_paused=payload["explicitly_paused"],
            strategy_version_id=_integer(payload, "strategy_version_id", 1),
            strategy_slug=_text(payload, "strategy_slug", 96),
            strategy_version=_integer(payload, "strategy_version", 1),
            observation_epoch=_integer(payload, "observation_epoch"),
            baseline_close_ms=_integer(payload, "baseline_close_ms"),
            revision=_integer(payload, "revision"),
            consumption_revision=_integer(payload, "consumption_revision"),
        )

    def to_dict(self) -> dict[str, Any]:
        """Return the validated JSON-compatible decision identity."""
        return asdict(self)
