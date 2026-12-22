"""Exchange balance cache and balance lookup management."""

import asyncio
from collections.abc import Callable
from copy import deepcopy
from typing import Any, Protocol

import ccxt.async_support as ccxt
from service.orders.exchange.helpers import extract_free_amount


class BalanceNotifier(Protocol):
    """Orders-owned hint surface for wallet/funding changes.

    Implementations report liveness through ``connected`` at refresh time
    and accept a no-argument publish; ``symbol=None`` means shared wallet
    inputs changed. Orders never imports a mode engine: callers outside
    orders inject the notifier they own. The manager isolates failures
    from ``connected`` and ``publish`` so a failing notifier cannot fail
    a successful balance read; a failed publish leaves the funding
    baseline unadvanced so the hint is retried on the next refresh.
    """

    @property
    def connected(self) -> bool:
        """Return whether a listener is currently attached."""
        ...

    def publish(self, symbol: str | None = None) -> None:
        """Hint that shared wallet/funding inputs may have changed."""
        ...


class ExchangeBalanceManager:
    """Own cached balance state and balance-derived helper lookups."""

    BALANCE_FETCH_ATTEMPTS = 3
    BALANCE_FETCH_RETRY_DELAY_SECONDS = 2.0

    def __init__(
        self,
        *,
        logger: Any,
        balance_cache_ttl_seconds: float,
        get_exchange: Callable[[], Any],
        resolve_symbol: Callable[[str], str | None],
        balance_notifier: BalanceNotifier | None = None,
    ):
        self._logger = logger
        self._balance_cache_ttl_seconds = balance_cache_ttl_seconds
        self._get_exchange = get_exchange
        self._resolve_symbol = resolve_symbol
        self._balance_notifier = balance_notifier
        self._balance_lock = asyncio.Lock()
        self._balance_cache: dict[str, Any] | None = None
        self._balance_cache_ts = 0.0
        self._last_funding: dict[str, Any] | None = None

    @property
    def balance_notifier(self) -> BalanceNotifier | None:
        """Return the injected wallet-change notifier, if any."""
        return self._balance_notifier

    @balance_notifier.setter
    def balance_notifier(self, notifier: BalanceNotifier | None) -> None:
        """Attach or detach the wallet-change notifier after construction.

        Replacing the notifier re-arms the funding baseline so the new
        notifier receives a first-change hint even when the balance is
        unchanged; re-attaching the same instance keeps the baseline.
        """
        if notifier is not self._balance_notifier:
            self._last_funding = None
        self._balance_notifier = notifier

    def reset(self) -> None:
        """Clear any cached balance snapshot."""
        self._balance_cache = None
        self._balance_cache_ts = 0.0
        self._last_funding = None

    async def _fetch_balance_with_retry(self, exchange: Any) -> dict[str, Any]:
        """Fetch exchange balance with a short retry window for transient failures."""
        last_exc: Exception | None = None
        for attempt in range(1, self.BALANCE_FETCH_ATTEMPTS + 1):
            try:
                return await exchange.fetch_balance()
            except asyncio.CancelledError:
                raise
            except (
                ccxt.NetworkError,
                ccxt.ExchangeError,
                ccxt.BaseError,
                OSError,
                RuntimeError,
            ) as exc:
                last_exc = exc
                if attempt >= self.BALANCE_FETCH_ATTEMPTS:
                    raise
                self._logger.warning(
                    "Fetching balance failed on attempt %s/%s: %s. Retrying in %ss.",
                    attempt,
                    self.BALANCE_FETCH_ATTEMPTS,
                    exc,
                    int(self.BALANCE_FETCH_RETRY_DELAY_SECONDS),
                )
                await asyncio.sleep(self.BALANCE_FETCH_RETRY_DELAY_SECONDS)

        raise RuntimeError(
            "Balance fetch failed without raising an exception"
        ) from last_exc

    async def get_balance_snapshot(
        self, force_refresh: bool = False
    ) -> dict[str, Any] | None:
        """Return cached exchange balance snapshot with short TTL."""
        exchange = self._get_exchange()
        if exchange is None:
            return None

        now = asyncio.get_running_loop().time()
        if (
            not force_refresh
            and self._balance_cache is not None
            and now - self._balance_cache_ts < self._balance_cache_ttl_seconds
        ):
            return self._balance_cache

        async with self._balance_lock:
            now = asyncio.get_running_loop().time()
            if (
                not force_refresh
                and self._balance_cache is not None
                and now - self._balance_cache_ts < self._balance_cache_ttl_seconds
            ):
                return self._balance_cache

            balance = await self._fetch_balance_with_retry(exchange)
            self._balance_cache = balance
            self._balance_cache_ts = now
            self._publish_funding_change(balance)
            return balance

    def _publish_funding_change(self, balance: dict[str, Any]) -> None:
        """Publish a wallet-change hint when the funding snapshot changed.

        The cache is already updated by the caller. A notifier failure is
        logged and swallowed so it cannot fail the balance read; the
        baseline advances only after a successful publish, so a failed
        hint is retried on the next refresh.
        """
        notifier = self._balance_notifier
        if notifier is None:
            return
        try:
            if not notifier.connected:
                return
            funding = {key: deepcopy(balance.get(key)) for key in ("free", "used")}
            if funding != self._last_funding:
                notifier.publish()
                self._last_funding = funding
        except Exception as exc:  # noqa: BLE001 - observers cannot fail balance reads. diff-guard-ok: intentional broad catch at the balance-notifier boundary
            self._logger.warning("Balance notifier failed: %s", exc)

    async def get_available_base_amount(
        self, symbol: str, force_refresh: bool = False
    ) -> float | None:
        """Return currently available base asset amount for a symbol."""
        exchange = self._get_exchange()
        if exchange is None:
            return None

        resolved_symbol = self._resolve_symbol(symbol)
        if resolved_symbol is None:
            return None

        base_asset = resolved_symbol.split("/")[0].split(":")[0]
        try:
            balance = await self.get_balance_snapshot(force_refresh=force_refresh)
        except (ccxt.BaseError, RuntimeError, OSError) as exc:
            self._logger.warning(
                "Fetching balance for %s failed: %s", resolved_symbol, exc
            )
            return None

        if balance is None:
            return None
        free_amount = extract_free_amount(balance, base_asset)
        if free_amount is None:
            return None

        try:
            return float(exchange.amount_to_precision(resolved_symbol, free_amount))
        except (ccxt.BaseError, TypeError, ValueError):
            return free_amount

    async def log_remaining_sell_dust(self, symbol: str) -> None:
        """Log remaining base-asset balance after sell execution."""
        remaining_amount = await self.get_available_base_amount(symbol)
        if remaining_amount is None or remaining_amount <= 0:
            return
        self._logger.info(
            "Remaining base amount for %s after sell execution: %s",
            symbol,
            remaining_amount,
        )

    async def get_free_quote_balance(
        self, symbol: str, force_refresh: bool = False
    ) -> float | None:
        """Return currently available quote asset balance for a symbol."""
        resolved_symbol = self._resolve_symbol(symbol)
        if resolved_symbol is None:
            return None

        quote_asset = resolved_symbol.split("/")[1].split(":")[0]
        try:
            balance = await self.get_balance_snapshot(force_refresh=force_refresh)
        except (ccxt.BaseError, RuntimeError, OSError) as exc:
            self._logger.warning(
                "Fetching quote balance for %s failed: %s", symbol, exc
            )
            return None

        if balance is None:
            return None
        return extract_free_amount(balance, quote_asset)

    async def get_free_balance_for_asset(
        self, asset: str, *, force_refresh: bool = False
    ) -> float | None:
        """Return currently available balance for an asset symbol.

        A forced asset read bypasses the shared cache without modifying it, so
        a slow recovery request does not hold up ordinary balance consumers.
        """
        asset_symbol = str(asset or "").strip().upper()
        if not asset_symbol:
            return None

        try:
            if force_refresh:
                exchange = self._get_exchange()
                if exchange is None:
                    return None
                balance = await self._fetch_balance_with_retry(exchange)
            else:
                balance = await self.get_balance_snapshot()
        except (ccxt.BaseError, RuntimeError, OSError) as exc:
            self._logger.warning(
                "Fetching free balance for %s failed: %s", asset_symbol, exc
            )
            return None

        if balance is None:
            return None
        return extract_free_amount(balance, asset_symbol)
