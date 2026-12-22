"""Read-only exchange evidence and precision preflight for accumulation.

Own a dedicated Exchange instance so unrelated callers cannot replace its client
while a snapshot is being read. Nothing in this module starts a runtime producer.
Credentials come only from the server config provider, never a dashboard label.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any

import ccxt.async_support as ccxt
import model
from service.accumulation.budget import (
    AccumulationFundingSnapshot,
    _budget_state,
    capture_accumulation_funding_token,
)
from service.accumulation.contracts import AccumulationStateError, canonical_decimal
from service.accumulation.evaluation import _guard
from service.accumulation.fill import AccumulationFill, decimal_evidence
from service.accumulation.lifecycle import (
    AccumulationReadiness,
    AccumulationValidationRequest,
)
from service.accumulation.movements import (
    MOVEMENT_IN,
    MOVEMENT_OUT,
    AccountMovement,
    normalize_movements,
)
from service.accumulation.notifications import accumulation_input_notifications
from service.accumulation.portfolio import (
    AccumulationAdmissionInputs,
    AccumulationOffer,
)
from service.accumulation.strategy import (
    AccumulationCandle,
    AccumulationParameters,
    calculate_accumulation_market,
    rebuild_accumulation_observations,
)
from service.data_history_sync import HistorySyncWindow, completed_history_window
from service.orders.exchange.capabilities import (
    exchange_execution_scope,
    require_exchange_placement_capabilities,
)
from service.orders.exchange.risk import get_min_notional_for_market
from service.orders.exchange.transport import Exchange
from service.strategy_runtime import load_accumulation_strategy_version

# Exchanges whose spot funds live in a Unified Trading Account that the
# auto-detected balance read can miss, so admission reconciles against that
# wallet before guarding owned base.
_UNIFIED_WALLET_EXCHANGES = frozenset({"bybit", "bybiteu"})


def _balance_observed_at(
    client: Any, balance: dict[str, Any], *, started_ms: int, now_ms: int
) -> int:
    """Bound response freshness without treating account activity as observation.

    CCXT's Binance spot parser copies info.updateTime into balance.timestamp.
    That is the last account update, which may predate a fresh request by days.
    Recognize that exact provenance; retain timestamp checks for other evidence.
    """
    if not 0 <= now_ms - started_ms <= 10000:
        raise AccumulationStateError("Balance request is stale or future-dated.")
    stamp = balance.get("timestamp")
    info = balance.get("info")
    if (
        getattr(client, "id", None) == "binance"
        and isinstance(info, dict)
        and type(stamp) is int
        and 0 <= stamp <= now_ms
        and type(info.get("updateTime")) is int
        and info["updateTime"] == stamp
    ):
        return started_ms
    if stamp is None:
        return started_ms
    if type(stamp) is not int or not 0 <= now_ms - stamp <= 10000:
        raise AccumulationStateError("Balance evidence is stale or future-dated.")
    return min(started_ms, stamp)


def accumulation_account_scope(config: dict[str, Any]) -> str:
    """Bind the credential and venue without persisting an API key or secret.

    This is a credential scope, not an exchange user ID: rotating the API key or
    changing venue requires explicit ownership revalidation, even for the same
    wallet. Authentication is verified by the subsequent signed balance request.
    """
    if type(config.get("dry_run")) is not bool or config.get("market") != "spot":
        raise AccumulationStateError(
            "Accumulation requires a validated demo or live spot account."
        )
    if any(
        not isinstance(config.get(key), str) or not config[key].strip()
        for key in ("exchange", "key", "secret")
    ):
        raise AccumulationStateError("Exchange credentials are unavailable.")
    require_exchange_placement_capabilities(config, order_type="limit")
    return exchange_execution_scope(config)


def _market_amount_precision(client: Any, symbol: str) -> Decimal | None:
    """The market's amount precision (trading quantum), or None if unknown."""
    market = (getattr(client, "markets", {}) or {}).get(symbol)
    if not isinstance(market, dict):
        return None
    raw = (market.get("precision") or {}).get("amount")
    if raw is None:
        return None
    try:
        lot = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        return None
    return lot if lot > 0 else None


def _custody_allowance(custody: model.AccumulationCustody) -> Decimal:
    """The custody-justified deficit for one position's custody row.

    The persisted off-exchange total plus the transfer fees the ledger
    recorded: base this position legitimately does not hold on the venue
    right now. Corrupt evidence yields zero allowance, which fails the
    ownership guard closed - the safe direction for spending and selling.
    """
    total = Decimal(0)
    for raw in (custody.off_exchange_base, custody.custody_fee_base):
        try:
            value = Decimal(raw)
        except (InvalidOperation, TypeError, ValueError):
            return Decimal(0)
        if value.is_finite() and value > 0:
            total += value
    return total


@dataclass(frozen=True)
class AccumulationBuyPrecision:
    """Requested and executable principal; precision may reduce but never top up."""

    requested_quote: str
    executable_quote: str
    amount: str
    limit_price: str


@dataclass(frozen=True)
class AccumulationSaleInputs:
    """Fresh owned-wallet evidence and a quantity rounded down to market precision."""

    amount: str
    observed_at_ms: int


@dataclass(frozen=True)
class AccumulationWalletEvidence:
    """Fresh free inventory observed under the current credential scope."""

    account_scope: str
    free_base: str
    observed_at_ms: int


class AccumulationSaleSizeError(AccumulationStateError):
    """A known sale-size restriction leaves the exact holding managed and unsold.

    The sizing call carries the fresh evidence it used: the free base, the
    base every position of the account claims, the on-venue base the other
    co-located positions still claim, and the market's amount precision.
    The dust archive needs exactly that evidence to distinguish a sub-lot
    remainder (dust) from inventory the venue simply does not hold free
    (unavailable).
    """

    def __init__(
        self,
        reason: str,
        *,
        free_base: str | None = None,
        total_owned_base: str | None = None,
        other_on_venue_base: str | None = None,
        quantum: str | None = None,
    ) -> None:
        self.reason = reason
        self.free_base = free_base
        self.total_owned_base = total_owned_base
        self.other_on_venue_base = other_on_venue_base
        self.quantum = quantum
        super().__init__(reason)


def preflight_accumulation_precision(
    client: Any,
    symbol: str,
    requested_quote: str,
    ceiling: str,
) -> AccumulationBuyPrecision:
    """Use loaded CCXT precision metadata and enforce exact spend/price ceilings."""
    market = client.markets.get(symbol)
    if (
        not isinstance(market, dict)
        or market.get("spot") is not True
        or market.get("active") is not True
    ):
        raise AccumulationStateError("An active canonical spot market is required.")
    with localcontext() as context:
        context.prec = 80
        requested = Decimal(canonical_decimal(requested_quote, positive=True))
        maximum = Decimal(canonical_decimal(ceiling, positive=True))
        price_precision = (market.get("precision") or {}).get("price")
        if price_precision is None:
            raise AccumulationStateError("Price precision is unknown.")
        price = Decimal(
            canonical_decimal(
                ccxt.decimal_to_precision(
                    str(maximum),
                    ccxt.TRUNCATE,
                    price_precision,
                    client.precisionMode,
                ),
                positive=True,
            )
        )
        price = Decimal(
            canonical_decimal(
                client.price_to_precision(symbol, str(price)), positive=True
            )
        )
        amount = Decimal(
            canonical_decimal(
                client.amount_to_precision(symbol, str(requested / price)),
                positive=True,
            )
        )
        executable = amount * price
        if price > maximum or executable > requested:
            raise AccumulationStateError("Precision must not increase price or spend.")
        minimum = get_min_notional_for_market(market, is_market_order=False)
        if minimum is None or executable < Decimal(str(minimum)):
            raise AccumulationStateError(
                "Precision-adjusted buy is below its known minimum."
            )
        limits = market.get("limits") or {}
        for name, value in (("amount", amount), ("price", price), ("cost", executable)):
            bounds = limits.get(name) or {}
            for bound in ("min", "max"):
                raw = bounds.get(bound)
                if raw is None:
                    continue
                limit = Decimal(decimal_evidence(raw))
                if (bound == "min" and value < limit) or (
                    bound == "max" and value > limit
                ):
                    raise AccumulationStateError(
                        "Buy exceeds exchange precision/size limits."
                    )
        return AccumulationBuyPrecision(
            str(requested), str(executable), str(amount), str(price)
        )


class AccumulationExchangeAdapter:
    """Provide bounded authenticated reads, ownership warmup and exact preflight."""

    def __init__(
        self,
        config_provider: Callable[[], dict[str, Any]],
        *,
        exchange: Exchange | None = None,
        clock_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000,
    ) -> None:
        self.config_provider = config_provider
        self.exchange = exchange or Exchange(
            balance_cache_ttl_seconds=0,
            balance_notifier=accumulation_input_notifications,
        )
        self.clock_ms = clock_ms
        self._read_lock = asyncio.Lock()

    async def close(self) -> None:
        """Close the adapter-owned exchange client."""
        await self.exchange.close()

    async def mark_quotes(
        self, symbols: list[str], config: dict[str, Any]
    ) -> dict[str, dict[str, Any]]:
        """Fetch bounded-time bid marks; missing markets never receive a guessed price."""
        if not symbols:
            return {}
        async with self._read_lock, asyncio.timeout(10):
            client = await self._client(config, symbols[0])
            started = self.clock_ms()
            result = {}
            if getattr(client, "has", {}).get("fetchTickers"):
                tickers = await client.fetch_tickers(symbols)
            else:
                tickers = {}
                for symbol in symbols:
                    book = await client.fetch_order_book(symbol, 5)
                    tickers[symbol] = {
                        "bid": book["bids"][0][0] if book.get("bids") else None,
                        "timestamp": book.get("timestamp"),
                    }
            for symbol in symbols:
                market = client.markets.get(symbol, {})
                if market.get("active") is not True or market.get("spot") is not True:
                    continue
                ticker = tickers.get(symbol)
                if not isinstance(ticker, dict):
                    continue
                observed = ticker.get("timestamp")
                observed = started if observed is None else observed
                if type(observed) is int and 0 <= self.clock_ms() - observed <= 10000:
                    try:
                        result[symbol] = {
                            "bid": decimal_evidence(ticker.get("bid")),
                            "observed_at_ms": min(started, observed),
                        }
                    except ValueError:
                        continue
            await self.account_scope(config)
            return result

    async def account_movements(
        self,
        config: dict[str, Any],
        symbol: str,
        since_ms: int,
        *,
        limit: int = 50,
    ) -> list[AccountMovement]:
        """Bounded read-only withdrawal/deposit history for the base asset.

        Read-only by construction: this path calls only ``fetch_withdrawals``
        and ``fetch_deposits``. No capital-mutating method is reachable from
        it, and a regression test asserts the invariant across the custody
        modules.
        """
        async with self._read_lock, asyncio.timeout(30):
            client = await self._client(config, symbol)
            has = getattr(client, "has", {})
            if not has.get("fetchWithdrawals") or not has.get("fetchDeposits"):
                raise AccumulationStateError(
                    "The venue does not expose account movement history."
                )
            base = symbol.split("/")[0]
            withdrawals = await client.fetch_withdrawals(
                base, since=since_ms, limit=limit
            )
            deposits = await client.fetch_deposits(base, since=since_ms, limit=limit)
            tagged = [(entry, MOVEMENT_OUT) for entry in (withdrawals or [])] + [
                (entry, MOVEMENT_IN) for entry in (deposits or [])
            ]
            return normalize_movements(str(client.id), tagged)

    async def movement_capability(self, config: dict[str, Any], symbol: str) -> bool:
        """Behavior probe that the venue answers withdrawal history.

        Returns False only for a capability refusal (a missing method or a
        NotSupported answer, which can occur even while the capability table
        says available); transport or authentication errors propagate so the
        detector backs off and alerts instead of silently degrading.
        """
        async with self._read_lock, asyncio.timeout(30):
            client = await self._client(config, symbol)
            has = getattr(client, "has", {})
            if not has.get("fetchWithdrawals") or not has.get("fetchDeposits"):
                return False
            try:
                await client.fetch_withdrawals(symbol.split("/")[0], limit=1)
            except ccxt.NotSupported:
                return False
            return True

    async def custody_balance(
        self, config: dict[str, Any], symbol: str
    ) -> tuple[str, str, str]:
        """Read free/used base and the amount quantum for the custody cross-check."""
        async with self._read_lock, asyncio.timeout(10):
            client = await self._client(config, symbol)
            started = self.clock_ms()
            balance = await client.fetch_balance()
            if not isinstance(balance, dict) or not isinstance(
                balance.get("free"), dict
            ):
                raise AccumulationStateError("Fresh wallet evidence is unavailable.")
            balance = await self._reconcile_spot_wallet(client, symbol, balance)
            _balance_observed_at(
                client, balance, started_ms=started, now_ms=self.clock_ms()
            )
            base = symbol.split("/")[0]

            def base_amount(value: Any) -> str:
                # The cross-check is a surfacing backstop, not a strict gate:
                # a venue that omits an asset reports no base there.
                if value is None:
                    return "0"
                try:
                    return decimal_evidence(value)
                except AccumulationStateError:
                    return "0"

            free = base_amount(balance["free"].get(base))
            used = base_amount((balance.get("used") or {}).get(base))
            market = client.markets.get(symbol) or {}
            raw = (market.get("precision") or {}).get("amount")
            quantum = "0"
            if raw is not None:
                try:
                    quantum = canonical_decimal(str(raw), positive=True)
                except AccumulationStateError:
                    quantum = "0"
            return free, used, quantum

    async def custody_fee_default(
        self, config: dict[str, Any], symbol: str
    ) -> str | None:
        """Read-only max venue withdrawal/deposit fee for the base asset.

        The dust tolerance default derives from this at enable time; a venue
        without a published fee config answers None so the caller falls back
        to fee evidence, then the fixed epsilon.
        """
        async with self._read_lock, asyncio.timeout(10):
            client = await self._client(config, symbol)
            if not getattr(client, "has", {}).get("fetchDepositWithdrawFees"):
                return None
            try:
                fees = await client.fetch_deposit_withdraw_fees([symbol.split("/")[0]])
            except ccxt.BaseError:
                return None
            base = symbol.split("/")[0]
            entry = (fees or {}).get(base) if isinstance(fees, dict) else None
            if not isinstance(entry, dict):
                return None
            values: list[str] = []

            def collect(node: Any) -> None:
                if not isinstance(node, dict):
                    return
                fee = node.get("fee")
                if fee is not None:
                    try:
                        values.append(decimal_evidence(fee))
                    except AccumulationStateError:
                        pass

            collect(entry.get("withdraw"))
            collect(entry.get("deposit"))
            networks = entry.get("networks")
            if isinstance(networks, dict):
                for network in networks.values():
                    if isinstance(network, dict):
                        collect(network.get("withdraw"))
                        collect(network.get("deposit"))
            if not values:
                return None
            return str(max(Decimal(value) for value in values))

    def config(self) -> dict[str, Any]:
        """Read and validate server configuration before taking an account action."""
        value = dict(self.config_provider())
        if isinstance(value.get("currency"), str):
            value["currency"] = value["currency"].strip().upper()
        accumulation_account_scope(value)
        return value

    async def account_scope(self, config: dict[str, Any]) -> str:
        """Reject stale recovery configs before any authenticated order lookup."""
        scope = accumulation_account_scope(config)
        current = self.config()
        if scope != accumulation_account_scope(current) or config.get(
            "secret"
        ) != current.get("secret"):
            raise AccumulationStateError("Exchange account configuration changed.")
        return scope

    async def _client(self, config: dict[str, Any], symbol: str) -> Any:
        await self.account_scope(config)
        await self.exchange.fetch_market_metadata(config)
        client = self.exchange.exchange
        market = client.markets.get(symbol) if client is not None else None
        if (
            not isinstance(market, dict)
            or market.get("spot") is not True
            or market.get("active") is not True
        ):
            raise AccumulationStateError("An active canonical spot market is required.")
        if market.get("symbol") != symbol or (
            config.get("currency") and symbol.split("/")[-1] != config["currency"]
        ):
            raise AccumulationStateError("Symbol or configured quote currency changed.")
        return client

    async def _reconcile_spot_wallet(
        self, client: Any, symbol: str, balance: dict[str, Any]
    ) -> dict[str, Any]:
        """Adopt the wallet that actually holds the trading base.

        Bybit and Bybit-EU keep spot funds in a Unified Trading Account that the
        auto-detected ``fetchBalance`` read can miss. Read that wallet and adopt
        it when it shows strictly more free base than the default read, so the
        owned-base and funding checks reconcile against the account the bot
        trades from. A classic account never sees a larger unified read, so it
        keeps the default; any unified-read error, or a missing unified wallet,
        falls back to the default read, leaving every other exchange unchanged.
        """
        if getattr(client, "id", None) not in _UNIFIED_WALLET_EXCHANGES:
            return balance

        base = symbol.split("/")[0]

        def free_base(read: dict[str, Any]) -> Decimal:
            value = read.get("free", {}).get(base)
            if value is None:
                return Decimal(0)
            try:
                return Decimal(decimal_evidence(value))
            except AccumulationStateError:
                return Decimal(0)

        default_free = free_base(balance)
        try:
            unified = await client.fetch_balance({"type": "unified"})
        except (ccxt.BaseError, OSError, RuntimeError):
            return balance
        if not isinstance(unified, dict) or not isinstance(unified.get("free"), dict):
            return balance
        if free_base(unified) > default_free:
            return unified
        return balance

    @staticmethod
    def _verified_zero_free(balance: dict[str, Any], symbol: str) -> Any:
        """The sale, archive and buy free base, with a reported-no-position zero.

        Every ownership-guard caller must distinguish a venue that reports no
        position in the base at all (the asset is omitted from every balance
        section: the free balance is zero, proven by the venue itself) from a
        venue that reports the base somewhere but no free value (an
        encumbrance the deficit logic must see). Exchanges omit
        zero-balance assets from their balance payloads, so treating an
        omitted base as missing evidence would strand a fee-only remainder
        that the fee already consumed off the venue (the sale can never
        produce the WAIT_PRECISION evidence the dust archive needs) and would
        block buys on a fully swept position whose off-exchange quantity the
        custody allowance covers. A base present in another section without a
        free value stays missing evidence and fails closed.
        """
        base = symbol.split("/")[0]
        free = balance["free"].get(base)
        if free is None and not any(
            base in (balance.get(section) or {}) for section in ("used", "total")
        ):
            return "0"
        return free

    async def _owned_base_quantities(
        self, symbol: str, imported_quantity: str = "0"
    ) -> Decimal:
        """The base every position of this account claims on this venue base.

        Shared by the ownership guard (which may add back a custody
        allowance) and the sale sizing (which must reserve the other
        positions' on-venue quantities). A holding with a broken ownership
        link fails closed in both.
        """
        base = symbol.split("/")[0]
        quantities = [Decimal(canonical_decimal(imported_quantity))]
        for holding in await model.OpenTrades.filter(symbol__startswith=base + "/"):
            if holding.lifecycle_mode == "accumulation":
                owner = await model.AccumulationActivation.get_or_none(
                    holding_id=holding.id
                )
                if owner is None or owner.account_scope != accumulation_account_scope(
                    self.config()
                ):
                    raise AccumulationStateError("Holding ownership requires repair.")
                quantities.append(
                    Decimal(canonical_decimal(holding.accumulation_net_quantity))
                )
            elif holding.lifecycle_mode == "classic_dca":
                quantities.append(Decimal(decimal_evidence(holding.amount)))
            else:
                raise AccumulationStateError("Unknown holding ownership mode.")
        with localcontext() as context:
            context.prec = 512
            return sum(quantities, Decimal(0))

    async def _on_venue_claims(
        self, symbol: str, requested: Decimal
    ) -> tuple[Decimal, Decimal]:
        """The on-venue base every co-located position still claims.

        Returns ``(current_reserve, other_reserve)``: the current position's
        unrequested on-venue base, and the sum of every other position's
        on-venue claim. A claim is the holding's recorded quantity minus
        the custody-justified deficit of its own in-scope custody row,
        clamped at zero per holding: a latched position's off-exchange base
        is not on the venue, so reserving it would size a genuine on-venue
        sale to zero, and the per-holding clamp keeps a request larger than
        the current holding from subtracting into a sibling's claim. A
        holding with a broken ownership link fails closed, as in the shared
        total.
        """
        base = symbol.split("/")[0]
        current_scope = accumulation_account_scope(self.config())
        activation = await model.AccumulationActivation.get_or_none(symbol=symbol)
        current_reserve = Decimal(0)
        other_reserve = Decimal(0)
        for holding in await model.OpenTrades.filter(symbol__startswith=base + "/"):
            if holding.lifecycle_mode == "accumulation":
                owner = await model.AccumulationActivation.get_or_none(
                    holding_id=holding.id
                )
                if owner is None or owner.account_scope != current_scope:
                    raise AccumulationStateError("Holding ownership requires repair.")
                recorded = Decimal(canonical_decimal(holding.accumulation_net_quantity))
                custody = await model.AccumulationCustody.get_or_none(
                    activation_id=owner.id
                )
                allowance = (
                    _custody_allowance(custody)
                    if custody is not None and custody.scope == current_scope
                    else Decimal(0)
                )
            elif holding.lifecycle_mode == "classic_dca":
                recorded = Decimal(decimal_evidence(holding.amount))
                allowance = Decimal(0)
            else:
                raise AccumulationStateError("Unknown holding ownership mode.")
            claim = max(recorded - allowance, Decimal(0))
            if activation is not None and holding.id == activation.holding_id:
                current_reserve = max(claim - requested, Decimal(0))
            else:
                other_reserve += claim
        return current_reserve, other_reserve

    async def _owned_base(
        self,
        symbol: str,
        free: Any,
        imported_quantity: str = "0",
        client: Any = None,
    ) -> None:
        """Surplus wallet coins stay unmanaged; encumbered or missing base blocks.

        A deficit at or below one trading quantum (the market's amount
        precision) is treated as an exchange-reporting precision artifact and
        does not trip the guard, so accumulation can round-trip a sub-lot
        rounding difference between the exchange's balance endpoint and the
        DB-stored accumulated quantity. A real encumbrance (an order hold, a
        pending fill, or an external transfer) is at least one quantum and
        still trips the invariant.

        A custody-justified deficit is not an encumbrance: base this account's
        own accumulation positions moved off-exchange, plus the transfer fees
        their custody rows recorded, is added back as an allowance. A latched
        position therefore keeps admitting buys, and a fully returned
        position can still close and archive its fee residual. The allowance
        is never spent: sale sizing stays bounded by the fresh free balance.
        """
        base = symbol.split("/")[0]
        current_scope = accumulation_account_scope(self.config())
        quantity = await self._owned_base_quantities(symbol, imported_quantity)
        allowance = Decimal(0)
        for holding in await model.OpenTrades.filter(symbol__startswith=base + "/"):
            if holding.lifecycle_mode != "accumulation":
                continue
            owner = await model.AccumulationActivation.get_or_none(
                holding_id=holding.id
            )
            if owner is None or owner.account_scope != current_scope:
                raise AccumulationStateError("Holding ownership requires repair.")
            custody = await model.AccumulationCustody.get_or_none(
                activation_id=owner.id
            )
            # A row observed under another credential scope is stale evidence
            # for this account and must not widen the allowed deficit (the
            # rebind reset is the repair); the guard fails closed meanwhile.
            if custody is not None and custody.scope == current_scope:
                allowance += _custody_allowance(custody)
        if quantity <= 0:
            return
        free_decimal = Decimal(decimal_evidence(free))
        if free_decimal + allowance >= quantity:
            return
        # A deficit at or below one trading quantum *and* a small fraction
        # of the owned quantity is treated as an exchange-reporting
        # precision artifact and does not trip the guard, so accumulation
        # can round-trip a sub-lot rounding difference between the
        # exchange's balance endpoint and the DB-stored accumulated
        # quantity. The fraction cap keeps the tolerance from masking a
        # genuine encumbrance (e.g., a partial fill that leaves a real
        # portion of the base unmanaged): a real shortfall is many
        # quanta, not a sub-percent rounding of the held total.
        factor = Decimal(1) / Decimal(100)  # 1% of the owned quantity
        # Zero by default: with no market evidence there is no artifact
        # allowance, and the guard fails closed on any deficit.
        tolerance = Decimal(0)
        quantum = (
            _market_amount_precision(client, symbol) if client is not None else None
        )
        if quantum is not None:
            tolerance = min(quantum, quantity * factor)
        if free_decimal + tolerance + allowance < quantity:
            raise AccumulationStateError(
                "Owned base is missing or encumbered: "
                f"free={free_decimal} owned={quantity} "
                f"custody_allowance={allowance} "
                f"deficit={quantity - free_decimal - allowance}."
            )

    async def account_inventory(
        self, symbol: str, config: dict[str, Any]
    ) -> AccumulationWalletEvidence:
        """Read wallet ownership for explicit credential repair, without rebinding."""
        async with self._read_lock, asyncio.timeout(10):
            client = await self._client(config, symbol)
            scope = await self.account_scope(config)
            started = self.clock_ms()
            balance = await client.fetch_balance()
            if not isinstance(balance, dict) or not isinstance(
                balance.get("free"), dict
            ):
                raise AccumulationStateError("Fresh wallet evidence is unavailable.")
            balance = await self._reconcile_spot_wallet(client, symbol, balance)
            observed = _balance_observed_at(
                client, balance, started_ms=started, now_ms=self.clock_ms()
            )
            orders = await client.fetch_open_orders(symbol)
            if not isinstance(orders, list) or orders:
                raise AccumulationStateError("Open orders prevent account rebinding.")
            free = decimal_evidence(balance["free"].get(symbol.split("/")[0]))
            await self.account_scope(config)
            return AccumulationWalletEvidence(scope, free, min(started, observed))

    async def _reflected_holds(
        self, client: Any, symbol: str, quote: str, scope: str
    ) -> tuple[tuple[str, str], ...]:
        pending = await model.PlacementIntent.all().exclude(
            state__in=["completed", "rejected", "persisted"]
        )
        relevant = [row for row in pending if row.symbol.endswith("/" + quote)]
        symbols = {symbol} | {row.symbol for row in relevant if row.state != "prepared"}
        orders = []
        for pair in sorted(symbols):
            values = await client.fetch_open_orders(pair)
            if not isinstance(values, list):
                raise AccumulationStateError("Open-order evidence is unavailable.")
            if any(
                not isinstance(value, dict) or value.get("symbol") != pair
                for value in values
            ):
                raise AccumulationStateError("Open-order evidence is invalid.")
            orders.extend(values)
        matched = set()
        holds = []
        for row in relevant:
            if row.exchange_name != client.id:
                raise AccumulationStateError("Pending order belongs to another venue.")
            activation = await model.AccumulationActivation.get_or_none(
                symbol=row.symbol
            )
            if activation is not None and activation.account_scope != scope:
                raise AccumulationStateError(
                    "Pending order belongs to another account."
                )
            found = [
                order
                for order in orders
                if (
                    isinstance(order, dict)
                    and order.get("symbol") == row.symbol
                    and (
                        (
                            row.exchange_order_id is not None
                            and str(order.get("id")) == row.exchange_order_id
                        )
                        or (
                            row.client_order_id is not None
                            and order.get("clientOrderId") == row.client_order_id
                        )
                    )
                )
            ]
            if row.state == "prepared":
                if found:
                    raise AccumulationStateError(
                        "Unsubmitted order has unexpected exchange evidence."
                    )
                continue
            if len(found) != 1 or row.side != "buy":
                raise AccumulationStateError(
                    "Pending execution needs reconciliation before budgeting."
                )
            order = found[0]
            if (
                row.exchange_order_id is not None
                and str(order.get("id")) != row.exchange_order_id
            ):
                raise AccumulationStateError("Exchange order identity changed.")
            report = AccumulationFill.from_order(order)
            checkpoint = await model.AccumulationFillCheckpoint.get_or_none(
                placement_id=row.id
            )
            if report.terminal or report.side != "buy":
                raise AccumulationStateError("Pending execution needs reconciliation.")
            if checkpoint is None:
                if Decimal(report.filled) != 0:
                    raise AccumulationStateError(
                        "Unaccounted fill requires reconciliation."
                    )
            elif (
                Decimal(report.filled) != Decimal(checkpoint.filled)
                or Decimal(report.quote_cost) != Decimal(checkpoint.quote_cost)
                or {k: Decimal(v) for k, v in report.fees.items()}
                != {k: Decimal(v) for k, v in json.loads(checkpoint.fees_json).items()}
            ):
                raise AccumulationStateError("Fill evidence changed during budgeting.")
            remaining = Decimal(decimal_evidence(order.get("remaining")))
            price = Decimal(decimal_evidence(order.get("price")))
            if remaining <= 0 or price <= 0:
                raise AccumulationStateError("Exchange hold is not known.")
            holds.append((row.operation_id, str(remaining * price)))
            matched.add(id(order))
        # External orders on this symbol are never cancelled or adopted implicitly.
        if any(
            order.get("symbol") == symbol and id(order) not in matched
            for order in orders
        ):
            raise AccumulationStateError("External order ownership needs validation.")
        return tuple(holds)

    async def read_inputs(
        self, symbol: str, config: dict[str, Any], *, imported_quantity: str = "0"
    ) -> AccumulationAdmissionInputs:
        """Fetch fresh balance, open-order and ask evidence without lifecycle locks."""
        async with self._read_lock, asyncio.timeout(10):
            client = await self._client(config, symbol)
            token = await capture_accumulation_funding_token(config)
            started = self.clock_ms()
            scope = await self.account_scope(config)
            balance = await client.fetch_balance()
            if not isinstance(balance, dict) or not isinstance(
                balance.get("free"), dict
            ):
                raise AccumulationStateError("Fresh free balance is unavailable.")
            balance = await self._reconcile_spot_wallet(client, symbol, balance)
            base, quote = symbol.split("/")
            # Missing assets are unknown; a verified zero must be explicitly present.
            free_quote = decimal_evidence(balance["free"].get(quote))
            _balance_observed_at(
                client, balance, started_ms=started, now_ms=self.clock_ms()
            )
            await self._owned_base(
                symbol,
                self._verified_zero_free(balance, symbol),
                imported_quantity,
                client=client,
            )
            holds = await self._reflected_holds(client, symbol, quote, scope)
            if holds:
                used = Decimal(decimal_evidence((balance.get("used") or {}).get(quote)))
                if sum((Decimal(value) for _, value in holds), Decimal(0)) > used:
                    raise AccumulationStateError(
                        "Order holds disagree with exchange balance."
                    )
            book = await client.fetch_order_book(symbol, limit=5)
            if not isinstance(book, dict) or not book.get("asks"):
                raise AccumulationStateError("Fresh executable ask is unavailable.")
            best_ask = book["asks"][0]
            if not isinstance(best_ask, (list, tuple)) or len(best_ask) < 2:
                raise AccumulationStateError("Executable ask depth is unavailable.")
            ask = canonical_decimal(decimal_evidence(best_ask[0]), positive=True)
            canonical_decimal(decimal_evidence(best_ask[1]), positive=True)
            timestamp = book.get("timestamp")
            observed = started if timestamp is None else timestamp
            if (
                type(observed) is not int
                or not 0 <= self.clock_ms() - observed <= 10000
            ):
                raise AccumulationStateError(
                    "Executable quote is stale or future-dated."
                )
            minimum = get_min_notional_for_market(
                client.markets[symbol], is_market_order=False
            )
            if minimum is None:
                raise AccumulationStateError("Exchange minimum is unknown.")
            await self.account_scope(config)
            return AccumulationAdmissionInputs(
                AccumulationFundingSnapshot(
                    scope, client.id, quote, free_quote, started, token, holds
                ),
                ask,
                min(started, observed),
                str(minimum),
            )

    async def sale_inputs(
        self, symbol: str, quantity: str, config: dict[str, Any]
    ) -> AccumulationSaleInputs:
        """Validate unencumbered owned base and known market-sale size limits."""
        async with self._read_lock, asyncio.timeout(10):
            client = await self._client(config, symbol)
            require_exchange_placement_capabilities(config, order_type="market")
            started = self.clock_ms()
            balance = await client.fetch_balance()
            if not isinstance(balance, dict) or not isinstance(
                balance.get("free"), dict
            ):
                raise AccumulationStateError("Fresh wallet evidence is unavailable.")
            balance = await self._reconcile_spot_wallet(client, symbol, balance)
            balance_time = _balance_observed_at(
                client, balance, started_ms=started, now_ms=self.clock_ms()
            )
            raw_free = self._verified_zero_free(balance, symbol)
            await self._owned_base(symbol, raw_free, client=client)
            orders = await client.fetch_open_orders(symbol)
            if not isinstance(orders, list) or orders:
                raise AccumulationStateError(
                    "Open orders require ownership resolution."
                )
            book = await client.fetch_order_book(symbol, limit=5)
            if not isinstance(book, dict) or not book.get("bids"):
                raise AccumulationStateError("Fresh executable bid is unavailable.")
            bid = book["bids"][0]
            if not isinstance(bid, (list, tuple)) or len(bid) < 2:
                raise AccumulationStateError("Executable bid depth is unavailable.")
            price = Decimal(canonical_decimal(decimal_evidence(bid[0]), positive=True))
            canonical_decimal(decimal_evidence(bid[1]), positive=True)
            observed = book.get("timestamp")
            if observed is None:
                observed = started
            if type(observed) is not int or not (
                0 <= self.clock_ms() - observed <= 10000
            ):
                raise AccumulationStateError("Executable bid is stale.")
            requested = Decimal(canonical_decimal(quantity, positive=True))
            # A sale can never spend base the venue does not currently hold
            # free: a custody-justified deficit (off-exchange coins, a fee
            # deducted from the return) is not sellable. Nor can it spend
            # base another co-located position still owns on the venue: the
            # reservation keeps every other position's on-venue quantity
            # intact, so a fee deducted from the shared wallet can never be
            # sold out of a co-located position's requirement.

            # The reservation is custody-aware - a latched position
            # reserves only the base its venue still holds, not the coins
            # moved to hardware - so a sibling's latch cannot zero a
            # genuine on-venue sale. The clamped remainder stays recorded
            # and flows through the retry and dust-archive path, where the
            # custody fee is recognized.
            try:
                free_base = (
                    Decimal(decimal_evidence(raw_free))
                    if raw_free is not None
                    else Decimal(0)
                )
            except ValueError:
                free_base = Decimal(0)
            total_owned = await self._owned_base_quantities(symbol)
            current_reserve, other_reserve = await self._on_venue_claims(
                symbol, requested
            )
            other_owned = current_reserve + other_reserve
            sellable = min(requested, max(free_base - other_owned, Decimal(0)))
            quantum = _market_amount_precision(client, symbol)
            quantum_str = str(quantum) if quantum is not None else None
            with localcontext() as context:
                context.prec = 80
                try:
                    amount = Decimal(
                        canonical_decimal(
                            client.amount_to_precision(symbol, str(sellable))
                        )
                    )
                except ccxt.InvalidOrder as exc:
                    raise AccumulationSaleSizeError(
                        "WAIT_PRECISION",
                        free_base=str(free_base),
                        total_owned_base=str(total_owned),
                        other_on_venue_base=str(other_reserve),
                        quantum=quantum_str,
                    ) from exc
                if amount == 0:
                    raise AccumulationSaleSizeError(
                        "WAIT_PRECISION",
                        free_base=str(free_base),
                        total_owned_base=str(total_owned),
                        other_on_venue_base=str(other_reserve),
                        quantum=quantum_str,
                    )
            if amount > sellable:
                raise AccumulationStateError(
                    "Sale precision must never increase quantity."
                )
            market = client.markets[symbol]
            minimum = get_min_notional_for_market(market, is_market_order=True)
            with localcontext() as context:
                context.prec = 80
                cost = amount * price
            if minimum is None:
                raise AccumulationStateError("Exchange market-sale minimum is unknown.")
            if cost < Decimal(str(minimum)):
                raise AccumulationSaleSizeError(
                    "WAIT_MINIMUM",
                    free_base=str(free_base),
                    total_owned_base=str(total_owned),
                    other_on_venue_base=str(other_reserve),
                    quantum=quantum_str,
                )
            for name, value in (("amount", amount), ("cost", cost)):
                bounds = (market.get("limits") or {}).get(name) or {}
                for bound in ("min", "max"):
                    if bounds.get(bound) is None:
                        continue
                    limit = Decimal(decimal_evidence(bounds[bound]))
                    if (bound == "min" and value < limit) or (
                        bound == "max" and value > limit
                    ):
                        if bound == "min":
                            # A min-bound floor (amount or notional) is
                            # the dust class: the archive proof re-derives
                            # the dust arithmetic from this error's
                            # evidence, and a fee-clamped remainder can
                            # pass the minimum notional yet fall below
                            # the venue minimum amount (limits.amount.min
                            # implying a larger notional), which the bare
                            # WAIT_SIZE_LIMIT stranded in Closing with no
                            # archive path. A max-bound stays a plain size
                            # limit: too-large is inventory to split.
                            raise AccumulationSaleSizeError(
                                "WAIT_MINIMUM",
                                free_base=str(free_base),
                                total_owned_base=str(total_owned),
                                other_on_venue_base=str(other_reserve),
                                quantum=quantum_str,
                            )
                        raise AccumulationSaleSizeError("WAIT_SIZE_LIMIT")
            await self.account_scope(config)
            return AccumulationSaleInputs(
                str(amount), min(started, observed, balance_time)
            )

    async def admission_inputs(
        self, offer: AccumulationOffer
    ) -> AccumulationAdmissionInputs:
        """Adapter for the internal portfolio coordinator's provider contract."""
        activation = await model.AccumulationActivation.get(
            id=offer.decision.identity.activation_id
        )
        try:
            return await self.read_inputs(activation.symbol, self.config())
        except (ccxt.BaseError, OSError) as exc:
            raise AccumulationStateError(
                "Exchange preflight evidence is unavailable."
            ) from exc

    async def candles(
        self, symbol: str, parameters: AccumulationParameters, *, rebase: bool = False
    ) -> tuple[AccumulationCandle, ...]:
        """Read a bounded completed-candle window; forming candles never enter it."""
        config = self.config()
        async with self._read_lock, asyncio.timeout(30):
            await self._client(config, symbol)
            close = parameters.latest_close(self.clock_ms())
            count = (
                (2 * parameters.history_length - 1)
                if rebase
                else parameters.history_length
            )
            since = close - count * parameters.interval_ms
            rows = await completed_history_window(
                config=config,
                symbol=symbol,
                timeframe=parameters.timeframe,
                window=HistorySyncWindow.build(
                    required_since=since,
                    required_until=close - parameters.interval_ms,
                    timeframe_ms=parameters.interval_ms,
                ),
                fetch=lambda: self.exchange.get_history_for_symbol_batched(
                    config,
                    symbol,
                    parameters.timeframe,
                    since=since,
                    until=close - 1,
                    max_candles=count,
                    page_size=min(1000, count),
                ),
            )
            result = []
            for row in rows:
                if (
                    not isinstance(row, (list, tuple))
                    or len(row) < 5
                    or type(row[0]) is not int
                ):
                    raise AccumulationStateError("Invalid OHLCV evidence.")
                end = row[0] + parameters.interval_ms
                if end > close:
                    continue
                result.append(
                    AccumulationCandle(
                        end, *(decimal_evidence(value) for value in row[1:5])
                    )
                )
            await asyncio.to_thread(
                calculate_accumulation_market,
                result[-parameters.history_length :],
                parameters,
                close_ms=close,
            )
            await self.account_scope(config)
            return tuple(result)

    async def readiness(
        self, request: AccumulationValidationRequest
    ) -> AccumulationReadiness:
        """Authenticate ownership and rebuild observations without placing a buy."""
        config = self.config()
        scope = await self.account_scope(config)
        if request.account_scope != scope:
            raise AccumulationStateError("Activation account requires revalidation.")
        version = await load_accumulation_strategy_version(
            request.target_version_id, timeframe=config.get("timeframe")
        )
        rows = (
            []
            if request.initial_asap
            else await self.candles(request.symbol, version.parameters, rebase=True)
        )
        baseline = version.parameters.latest_close(self.clock_ms())
        if request.imported_inventory is not None:
            inputs = await self.read_inputs(
                request.symbol,
                config,
                imported_quantity=request.imported_inventory.quantity,
            )
        else:
            inputs = await self.read_inputs(request.symbol, config)
        activation = await model.AccumulationActivation.get(id=request.activation_id)
        if (
            activation.revision != request.revision
            or activation.consumption_revision != request.consumption_revision
            or activation.symbol != request.symbol
            or activation.account_scope != scope
            or (rows and rows[-1].close_ms != baseline)
        ):
            raise AccumulationStateError("Lifecycle changed during readiness.")
        guard = _guard(activation.execution_guard_json, activation.consumption_revision)
        observations = (
            await asyncio.to_thread(
                rebuild_accumulation_observations,
                rows,
                version.parameters,
                guard,
                baseline_close_ms=baseline,
            )
            if rows
            else None
        )
        await self.account_scope(config)

        async def validate_commit() -> None:
            # Caller holds the symbol/capital locks and a DB transaction.
            if (
                self.config() != config
                or not 0 <= self.clock_ms() - inputs.funding.observed_at_ms <= 10000
            ):
                raise AccumulationStateError(
                    "Readiness evidence expired or settings changed."
                )
            token, _, _ = await _budget_state(config)
            if token != inputs.funding.ledger_token:
                raise AccumulationStateError(
                    "Owned inventory changed during readiness."
                )

        return AccumulationReadiness(
            scope,
            version.id,
            baseline,
            asdict(observations) if observations is not None else None,
            validate_commit,
        )
