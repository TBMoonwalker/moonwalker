"""Shared helpers for signal plugin runtime settings, admission, and throttling."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol, Sequence

import helper
import model
from service.autopilot import Autopilot
from service.autopilot_memory import AutopilotMemoryService, SymbolAdmissionProfile
from service.config import resolve_timeframe
from service.orders.admission.trading_controls import is_global_trading_paused
from service.statistic import Statistic
from service.trading import BuyIntent

from .settings import canonicalize_signal_settings

logging = helper.LoggerFactory.get_logger("logs/signal.log", "signal")

_PENDING_ADMISSION_SYMBOLS: set[str] = set()
_PENDING_ADMISSION_LOCK = asyncio.Lock()


class PendingAdmissionView:
    """Read-only view of pending admission reservations.

    Valid only while ``pending_admission_boundary`` holds the shared lock:
    the view reads the live reservation set on each access, so callers see
    the state at the point they read it, never a stale snapshot.
    """

    @property
    def pending_symbols(self) -> frozenset[str]:
        """Return a copy of the currently reserved symbols."""
        return frozenset(_PENDING_ADMISSION_SYMBOLS)

    def __contains__(self, symbol: object) -> bool:
        """Return whether a symbol is currently reserved."""
        return symbol in _PENDING_ADMISSION_SYMBOLS

    def __len__(self) -> int:
        """Return the number of currently reserved symbols."""
        return len(_PENDING_ADMISSION_SYMBOLS)


@asynccontextmanager
async def pending_admission_boundary() -> AsyncIterator[PendingAdmissionView]:
    """Hold the shared admission lock and expose a read-only pending view.

    External callers (accumulation entry) share the single lock and
    reservation set owned here without touching the private state; the
    lock stays held for the whole body, including the active-symbol
    query and any staging the caller performs.
    """
    async with _PENDING_ADMISSION_LOCK:
        yield PendingAdmissionView()


@dataclass(frozen=True)
class CommonSignalRuntime:
    """Parsed runtime settings shared by signal plugins."""

    pair_denylist: list[str] | None
    pair_allowlist: list[str] | None
    volume: dict[str, Any] | None
    strategy_timeframe: str


@dataclass(frozen=True)
class SignalAdmissionDecision:
    """Explainable admission decision for one candidate symbol."""

    symbol: str
    admitted: bool
    reason_code: str
    memory_status: str
    trust_direction: str
    trust_score: float | None
    available_slots: int
    competing_candidates: int


class SignalAdmissionLease:
    """Process-local reservation handle for scarce slot admission."""

    def __init__(self, symbols: Sequence[str]) -> None:
        self._symbols = {
            _normalize_symbol(symbol) for symbol in symbols if _normalize_symbol(symbol)
        }

    async def release_symbol(self, symbol: str) -> None:
        """Release one previously reserved symbol slot."""
        normalized_symbol = _normalize_symbol(symbol)
        if not normalized_symbol:
            return
        async with _PENDING_ADMISSION_LOCK:
            self._symbols.discard(normalized_symbol)
            _PENDING_ADMISSION_SYMBOLS.discard(normalized_symbol)

    async def release(self) -> None:
        """Release all remaining reserved symbol slots."""
        async with _PENDING_ADMISSION_LOCK:
            for symbol in tuple(self._symbols):
                _PENDING_ADMISSION_SYMBOLS.discard(symbol)
            self._symbols.clear()

    async def __aenter__(self) -> "SignalAdmissionLease":
        """Return the lease for async-context use."""
        return self

    async def __aexit__(self, *_args: object) -> None:
        """Always release reservations on context exit."""
        await self.release()


@dataclass
class SignalAdmissionBatch:
    """Shared admission batch result for one plugin decision window."""

    decisions: list[SignalAdmissionDecision]
    lease: SignalAdmissionLease | None = None

    @property
    def admitted_symbols(self) -> list[str]:
        """Return admitted symbols in deterministic batch order."""
        return [decision.symbol for decision in self.decisions if decision.admitted]

    @property
    def has_capacity_block(self) -> bool:
        """Return whether any candidate lost due to slot saturation."""
        return any(
            decision.reason_code in {"skipped_capacity_full", "skipped_slot_reserved"}
            for decision in self.decisions
        )

    async def release_symbol(self, symbol: str) -> None:
        """Release one reserved symbol if a lease exists."""
        if self.lease is None:
            return
        await self.lease.release_symbol(symbol)

    async def release(self) -> None:
        """Release any remaining reservations for this batch."""
        if self.lease is None:
            return
        await self.lease.release()


@dataclass(frozen=True)
class SignalEntryOrderDecision:
    """Resolved entry sizing decision for one admitted symbol."""

    symbol: str
    entry_sizing_configured: bool
    order_size: float
    baseline_order_size: float
    suggested_order_size: float
    entry_size_applied: bool
    reason_code: str | None
    memory_status: str | None
    trust_direction: str | None
    trust_score: float | None
    signal_name: str | None
    strategy_name: str | None
    timeframe: str
    strategy_slug: str | None = None
    strategy_version: int | None = None

    @property
    def metadata_json(self) -> str:
        """Return persisted metadata for buy execution explanations."""
        return json.dumps(
            {
                "entry_sizing": {
                    "configured": self.entry_sizing_configured,
                    "applied": self.entry_size_applied,
                    "reason_code": self.reason_code,
                    "memory_status": self.memory_status,
                    "trust_direction": self.trust_direction,
                    "trust_score": self.trust_score,
                    "baseline_order_size": self.baseline_order_size,
                    "suggested_order_size": self.suggested_order_size,
                    "resolved_order_size": self.order_size,
                }
            },
            sort_keys=True,
        )


@dataclass(frozen=True)
class SignalEntryBatchResult:
    """Outcome of one shared signal entry execution batch."""

    decisions: tuple[SignalAdmissionDecision, ...]
    prepared_symbols: tuple[str, ...]
    submitted_symbols: tuple[str, ...]

    @property
    def admitted_symbols(self) -> tuple[str, ...]:
        """Return all symbols admitted before optional preparation."""
        return tuple(
            decision.symbol for decision in self.decisions if decision.admitted
        )

    @property
    def has_capacity_block(self) -> bool:
        """Return whether capacity prevented at least one admission."""
        return any(
            decision.reason_code in {"skipped_capacity_full", "skipped_slot_reserved"}
            for decision in self.decisions
        )


class SignalOrderReceiver(Protocol):
    """Order receiver required by the shared signal entry coordinator."""

    async def receive_buy_order(
        self,
        order: BuyIntent,
        config: dict[str, Any],
    ) -> Any:
        """Submit one canonical signal buy intent."""


SignalAdmissionResolver = Callable[
    [dict[str, Any], Statistic, Autopilot, Sequence[str]],
    Awaitable[SignalAdmissionBatch],
]
SignalEntryOrderResolver = Callable[..., Awaitable[dict[str, SignalEntryOrderDecision]]]
SignalSymbolPreparer = Callable[[str], Awaitable[bool]]
SignalBotnameFactory = Callable[[str], str]
SignalMetadataFactory = Callable[[SignalEntryOrderDecision], str | None]


def build_signal_buy_intent(
    decision: SignalEntryOrderDecision,
    *,
    botname: str,
    metadata_json: str | None = None,
) -> BuyIntent:
    """Build the one canonical buy contract emitted by signal plugins."""
    return {
        "ordersize": decision.order_size,
        "symbol": decision.symbol,
        "direction": "long",
        "botname": botname,
        "baseorder": True,
        "safetyorder": False,
        "order_count": 0,
        "ordertype": "market",
        "so_percentage": None,
        "side": "buy",
        "signal_name": decision.signal_name,
        "strategy_name": decision.strategy_name,
        "strategy_slug": decision.strategy_slug,
        "strategy_version": decision.strategy_version,
        "timeframe": decision.timeframe,
        "metadata_json": (
            decision.metadata_json if metadata_json is None else metadata_json
        ),
        "baseline_order_size": decision.baseline_order_size,
        "entry_size_applied": decision.entry_size_applied,
        "entry_size_reason_code": decision.reason_code,
        "entry_size_fallback_applied": False,
        "entry_size_fallback_reason": None,
    }


async def execute_signal_entry_batch(
    config: dict[str, Any],
    statistic: Statistic,
    autopilot: Autopilot,
    watcher_queue: asyncio.Queue[Any],
    orders: SignalOrderReceiver,
    candidate_symbols: Sequence[str],
    *,
    signal_name: str | None,
    strategy_name: str | None,
    timeframe: str | None,
    botname_factory: SignalBotnameFactory,
    prepare_symbol: SignalSymbolPreparer | None = None,
    metadata_factory: SignalMetadataFactory | None = None,
    inter_order_delay_seconds: float = 0.0,
    strategy_identity_by_symbol: dict[str, tuple[str | None, int | None]] | None = None,
    admission_resolver: SignalAdmissionResolver,
    entry_order_resolver: SignalEntryOrderResolver,
) -> SignalEntryBatchResult:
    """Admit, prepare, size, and submit signal entries without leaking slots."""
    admission_batch = await admission_resolver(
        config,
        statistic,
        autopilot,
        candidate_symbols,
    )
    log_signal_admission_decisions(admission_batch.decisions)
    prepared_symbols: list[str] = []
    submitted_symbols: list[str] = []

    try:
        for symbol in admission_batch.admitted_symbols:
            prepared = prepare_symbol is None or await prepare_symbol(symbol)
            if not prepared:
                await admission_batch.release_symbol(symbol)
                continue
            prepared_symbols.append(symbol)

        if prepared_symbols:
            await watcher_queue.put(prepared_symbols)
            entry_kwargs: dict[str, Any] = {
                "signal_name": signal_name,
                "strategy_name": strategy_name,
                "timeframe": timeframe,
            }
            if strategy_identity_by_symbol is not None:
                entry_kwargs["strategy_identity_by_symbol"] = (
                    strategy_identity_by_symbol
                )
            entry_orders = await entry_order_resolver(
                config,
                statistic,
                autopilot,
                prepared_symbols,
                **entry_kwargs,
            )
            log_signal_entry_order_decisions(entry_orders.values())

            for index, symbol in enumerate(prepared_symbols):
                entry_order = entry_orders[symbol]
                metadata_json = (
                    metadata_factory(entry_order) if metadata_factory else None
                )
                order = build_signal_buy_intent(
                    entry_order,
                    botname=botname_factory(symbol),
                    metadata_json=metadata_json,
                )
                logging.info("Triggering new trade for %s", symbol)
                try:
                    await orders.receive_buy_order(order, config)
                    submitted_symbols.append(symbol)
                finally:
                    await admission_batch.release_symbol(symbol)

                if inter_order_delay_seconds > 0 and index < len(prepared_symbols) - 1:
                    await asyncio.sleep(inter_order_delay_seconds)
    finally:
        await admission_batch.release()

    return SignalEntryBatchResult(
        decisions=tuple(admission_batch.decisions),
        prepared_symbols=tuple(prepared_symbols),
        submitted_symbols=tuple(submitted_symbols),
    )


def _normalize_symbol(value: Any) -> str:
    """Return a normalized symbol key for runtime comparisons."""
    return str(value or "").strip().upper()


def _parse_pair_list(raw_value: Any, *, token_only: bool) -> list[str] | None:
    """Parse optional pair lists while treating falsey sentinel values as empty."""
    if raw_value is None or raw_value is False:
        return None

    normalized = str(raw_value).strip()
    if not normalized or normalized.lower() in {"false", "none", "null"}:
        return None

    entries = [
        entry.strip().upper() for entry in normalized.split(",") if entry.strip()
    ]
    if token_only:
        return [entry.split("/")[0] for entry in entries] or None
    return entries or None


def parse_signal_settings(raw_value: Any) -> dict[str, Any]:
    """Parse signal settings from config string/dict payloads."""
    return canonicalize_signal_settings(raw_value)


def build_common_runtime_settings(config: dict[str, Any]) -> CommonSignalRuntime:
    """Parse common signal runtime settings once per plugin run."""
    pair_denylist = _parse_pair_list(config.get("pair_denylist"), token_only=True)
    pair_allowlist = _parse_pair_list(config.get("pair_allowlist"), token_only=False)
    raw_volume = config.get("volume")
    volume = json.loads(raw_volume) if raw_volume else None
    strategy_timeframe = resolve_timeframe(config)
    return CommonSignalRuntime(
        pair_denylist=pair_denylist,
        pair_allowlist=pair_allowlist,
        volume=volume,
        strategy_timeframe=strategy_timeframe,
    )


def resolve_max_bots_log_interval(
    config: dict[str, Any], default_seconds: float = 60.0
) -> float:
    """Parse and clamp max-bots waiting log interval."""
    try:
        return max(1.0, float(config.get("max_bots_log_interval_sec", default_seconds)))
    except (TypeError, ValueError):
        return default_seconds


def update_waiting_log_state(
    blocked: bool, last_log: float, interval_seconds: float
) -> tuple[bool, float, bool]:
    """Return updated throttling state for max-bots waiting logs."""
    now = time.monotonic()
    should_log = (not blocked) or (now - last_log >= interval_seconds)
    if not should_log:
        return blocked, last_log, False
    return True, now, True


def _dedupe_candidate_symbols(candidate_symbols: Sequence[str]) -> list[str]:
    """Normalize and de-duplicate candidate symbols while preserving order."""
    deduped: list[str] = []
    seen: set[str] = set()
    for symbol in candidate_symbols:
        normalized_symbol = _normalize_symbol(symbol)
        if not normalized_symbol or normalized_symbol in seen:
            continue
        seen.add(normalized_symbol)
        deduped.append(normalized_symbol)
    return deduped


def _fallback_admission_profile(
    symbol: str,
    *,
    memory_status: str,
    reason_code: str | None,
) -> SymbolAdmissionProfile:
    """Build a neutral fallback profile when memory is unavailable."""
    return SymbolAdmissionProfile(
        symbol=symbol,
        memory_status=memory_status,
        trust_direction="neutral",
        trust_score=None,
        reason_code=reason_code,
        uses_trust_ranking=False,
    )


def _admission_sort_key(profile: SymbolAdmissionProfile) -> tuple[int, float, str]:
    """Return the deterministic sort key for scarce-slot admission."""
    if profile.uses_trust_ranking and profile.trust_direction == "favored":
        return (0, -(profile.trust_score or 0.0), profile.symbol)
    if profile.uses_trust_ranking and profile.trust_direction == "cooling":
        return (2, 0.0, profile.symbol)
    return (1, 0.0, profile.symbol)


def _admitted_reason_code(
    profile: SymbolAdmissionProfile,
    *,
    available_slots: int,
    competing_candidates: int,
) -> str:
    """Return the explanation code for an admitted symbol."""
    if available_slots >= competing_candidates:
        return "admitted_capacity_available"
    if not profile.uses_trust_ranking or profile.trust_direction == "neutral":
        return "admitted_fallback_order"
    if profile.trust_direction == "favored":
        return "admitted_trust_priority"
    return "admitted_cooling_capacity"


def log_signal_admission_decisions(
    decisions: Sequence[SignalAdmissionDecision],
) -> None:
    """Emit one shared log format for admitted and skipped candidates."""
    for decision in decisions:
        log_method = logging.info if decision.admitted else logging.debug
        log_method(
            "Signal admission %s for %s (reason=%s, memory_status=%s, trust_direction=%s, trust_score=%s, available_slots=%s, competing_candidates=%s).",
            "admitted" if decision.admitted else "skipped",
            decision.symbol,
            decision.reason_code,
            decision.memory_status,
            decision.trust_direction,
            decision.trust_score,
            decision.available_slots,
            decision.competing_candidates,
        )


def log_signal_entry_order_decisions(
    decisions: Sequence[SignalEntryOrderDecision],
) -> None:
    """Emit one shared log format for resolved entry sizing decisions."""
    for decision in decisions:
        logging.info(
            "Signal entry sizing for %s resolved to %s (baseline=%s, suggested=%s, applied=%s, reason=%s, memory_status=%s, trust_direction=%s, trust_score=%s).",
            decision.symbol,
            decision.order_size,
            decision.baseline_order_size,
            decision.suggested_order_size,
            decision.entry_size_applied,
            decision.reason_code,
            decision.memory_status,
            decision.trust_direction,
            decision.trust_score,
        )


async def get_active_open_symbols() -> list[str]:
    """Return active open-trade symbols excluding unsellable remnants."""
    open_trade_rows = await model.OpenTrades.all().values(
        "symbol",
        "unsellable_amount",
        "unsellable_reason",
    )
    active_symbols: list[str] = []
    for row in open_trade_rows:
        if float(row.get("unsellable_amount") or 0.0) > 0 and row.get(
            "unsellable_reason"
        ):
            continue
        symbol = _normalize_symbol(row.get("symbol"))
        if symbol:
            active_symbols.append(symbol)
    activations = (
        await model.AccumulationActivation.all()
        .exclude(state="stopped")
        .values_list("symbol", flat=True)
    )
    return sorted(set(active_symbols) | set(activations))


async def _resolve_runtime_capacity(
    config: dict[str, Any],
    statistic: Statistic,
    autopilot: Autopilot,
) -> tuple[list[str], int]:
    """Return current active symbols and the effective max-bot limit."""
    max_bots = int(config.get("max_bots", 0) or 0)
    active_symbols = await get_active_open_symbols()
    profit = await statistic.get_profit()
    effective_max_bots = profit.get("autopilot_effective_max_bots")
    if effective_max_bots is None and config.get("autopilot", False):
        runtime_state = await autopilot.resolve_runtime_state(
            float(profit.get("funds_locked") or 0.0),
            config,
        )
        effective_max_bots = runtime_state["effective_max_bots"]
    return active_symbols, int(effective_max_bots or max_bots)


async def is_max_bots_reached(
    config: dict[str, Any],
    statistic: Statistic,
    autopilot: Autopilot,
) -> bool:
    """Return whether the configured max-bot limit currently blocks new trades."""
    active_symbols, effective_max_bots = await _resolve_runtime_capacity(
        config,
        statistic,
        autopilot,
    )
    return bool(active_symbols) and len(active_symbols) >= effective_max_bots


async def resolve_signal_admission_batch(
    config: dict[str, Any],
    statistic: Statistic,
    autopilot: Autopilot,
    candidate_symbols: Sequence[str],
) -> SignalAdmissionBatch:
    """Resolve ranked scarce-slot admission and reserve admitted symbols."""
    normalized_candidates = _dedupe_candidate_symbols(candidate_symbols)
    if not normalized_candidates:
        return SignalAdmissionBatch(decisions=[])
    if is_global_trading_paused(config):
        return SignalAdmissionBatch(
            decisions=[
                SignalAdmissionDecision(
                    symbol=symbol,
                    admitted=False,
                    reason_code="skipped_global_pause",
                    memory_status="neutral",
                    trust_direction="neutral",
                    trust_score=None,
                    available_slots=0,
                    competing_candidates=0,
                )
                for symbol in normalized_candidates
            ]
        )

    async with _PENDING_ADMISSION_LOCK:
        active_symbols, effective_max_bots = await _resolve_runtime_capacity(
            config,
            statistic,
            autopilot,
        )
        active_symbol_set = set(active_symbols)
        reserved_symbol_set = set(_PENDING_ADMISSION_SYMBOLS)
        occupied_symbols = active_symbol_set | reserved_symbol_set
        available_slots = max(0, effective_max_bots - len(occupied_symbols))

        try:
            memory_service = await AutopilotMemoryService.instance()
            admission_profiles = memory_service.build_admission_profiles(
                normalized_candidates,
                enabled=bool(config.get("autopilot", False)),
            )
        except Exception as exc:  # noqa: BLE001 - fail open to stable fallback.
            logging.warning(
                "Autopilot memory admission unavailable: %s",
                exc,
                exc_info=True,
            )
            admission_profiles = {
                symbol: _fallback_admission_profile(
                    symbol,
                    memory_status="stale",
                    reason_code="memory_unavailable",
                )
                for symbol in normalized_candidates
            }

        profiles: dict[str, SymbolAdmissionProfile] = {}
        for symbol in normalized_candidates:
            profiles[symbol] = admission_profiles.get(
                symbol
            ) or _fallback_admission_profile(
                symbol,
                memory_status="stale",
                reason_code="memory_unavailable",
            )

        ranked_candidates = sorted(
            [
                symbol
                for symbol in normalized_candidates
                if symbol not in active_symbol_set and symbol not in reserved_symbol_set
            ],
            key=lambda symbol: _admission_sort_key(profiles[symbol]),
        )
        competing_candidates = len(ranked_candidates)
        admitted_symbols = ranked_candidates[:available_slots]
        admitted_symbol_set = set(admitted_symbols)
        lease = None
        if admitted_symbols:
            _PENDING_ADMISSION_SYMBOLS.update(admitted_symbols)
            lease = SignalAdmissionLease(admitted_symbols)

        decisions: list[SignalAdmissionDecision] = []
        for symbol in normalized_candidates:
            profile = profiles[symbol]
            if symbol in active_symbol_set:
                admitted = False
                reason_code = "skipped_already_active"
            elif symbol in reserved_symbol_set:
                admitted = False
                reason_code = "skipped_slot_reserved"
            elif symbol in admitted_symbol_set:
                admitted = True
                reason_code = _admitted_reason_code(
                    profile,
                    available_slots=available_slots,
                    competing_candidates=competing_candidates,
                )
            elif available_slots <= 0:
                admitted = False
                reason_code = "skipped_capacity_full"
            else:
                admitted = False
                reason_code = "skipped_ranked_out"

            decisions.append(
                SignalAdmissionDecision(
                    symbol=symbol,
                    admitted=admitted,
                    reason_code=reason_code,
                    memory_status=profile.memory_status,
                    trust_direction=profile.trust_direction,
                    trust_score=profile.trust_score,
                    available_slots=available_slots,
                    competing_candidates=competing_candidates,
                )
            )

    return SignalAdmissionBatch(decisions=decisions, lease=lease)


async def resolve_signal_entry_orders(
    config: dict[str, Any],
    statistic: Statistic,
    autopilot: Autopilot,
    admitted_symbols: Sequence[str],
    *,
    signal_name: str | None,
    strategy_name: str | None,
    timeframe: str | None = None,
    strategy_identity_by_symbol: dict[str, tuple[str | None, int | None]] | None = None,
) -> dict[str, SignalEntryOrderDecision]:
    """Resolve shared per-symbol entry sizes for admitted signal candidates."""
    normalized_symbols = _dedupe_candidate_symbols(admitted_symbols)
    if not normalized_symbols:
        return {}

    profit = await statistic.get_profit()
    funds_locked = float(profit.get("funds_locked") or 0.0)
    runtime_state = await autopilot.resolve_runtime_state(
        funds_locked,
        config,
    )
    resolved_timeframe = timeframe or resolve_timeframe(config)
    entry_sizing_configured = bool(
        config.get("autopilot_symbol_entry_sizing_enabled", False)
    )
    decisions: dict[str, SignalEntryOrderDecision] = {}

    for symbol in normalized_symbols:
        policy = await autopilot.resolve_trading_policy(
            symbol,
            funds_locked,
            config,
            runtime_state=runtime_state,
        )
        baseline_order_size = round(float(policy.baseline_base_order or 0.0), 8)
        suggested_order_size = round(
            float(policy.suggested_base_order or baseline_order_size),
            8,
        )
        order_size = round(
            float(policy.entry_order_size or baseline_order_size),
            8,
        )
        entry_size_applied = bool(policy.adaptive_entry_size_applied)
        reason_code = policy.adaptive_entry_reason_code

        if order_size <= 0:
            order_size = baseline_order_size
            entry_size_applied = False
            reason_code = "invalid_entry_order_size"

        strategy_identity = (strategy_identity_by_symbol or {}).get(symbol)
        strategy_slug = strategy_name
        strategy_version = None
        if strategy_identity is not None:
            strategy_slug = strategy_identity[0] or strategy_name
            strategy_version = strategy_identity[1]

        decisions[symbol] = SignalEntryOrderDecision(
            symbol=symbol,
            entry_sizing_configured=entry_sizing_configured,
            order_size=order_size,
            baseline_order_size=baseline_order_size,
            suggested_order_size=suggested_order_size,
            entry_size_applied=entry_size_applied,
            reason_code=reason_code,
            memory_status=policy.memory_status,
            trust_direction=policy.adaptive_trust_direction,
            trust_score=policy.adaptive_trust_score,
            signal_name=signal_name,
            strategy_name=strategy_name,
            strategy_slug=strategy_slug,
            strategy_version=strategy_version,
            timeframe=resolved_timeframe,
        )

    return decisions
