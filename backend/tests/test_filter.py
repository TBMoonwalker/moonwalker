import asyncio

import httpx
import pytest
from service.marketdata.enrichment import (
    SNAPSHOT_MAX_STALE_SECONDS,
    SNAPSHOT_REFRESH_SECONDS,
    CoinMarketCapRankService,
)
from service.signals.filter import Filter


@pytest.mark.asyncio
async def test_cmc_snapshot_owner_stays_private_and_is_cleared() -> None:
    requested_keys: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested_key = request.headers["X-CMC_PRO_API_KEY"]
        requested_keys.append(requested_key)
        rank = 1 if requested_key == "api-key-one" else 2
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [{"symbol": "BTC", "rank": rank}],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(client_factory=lambda **_kwargs: client)
    await service.start()
    second_owner: bytearray | None = None
    try:
        first = await service.lookup("api-key-one", "BTC")
        first_owner = service._snapshot_owner
        assert first.rank == 1
        assert first_owner is not None
        assert first_owner == bytearray(b"api-key-one")
        assert "api-key-one" not in repr(service._snapshot)

        cached = await service.lookup("api-key-one", "BTC")
        assert cached.rank == 1

        second = await service.lookup("api-key-two", "BTC")
        second_owner = service._snapshot_owner
        assert second.rank == 2
        assert first_owner == bytearray(len(first_owner))
        assert "api-key-two" not in repr(service._snapshot)
        assert requested_keys == ["api-key-one", "api-key-two"]
    finally:
        await service.shutdown()

    assert second_owner is not None
    assert second_owner == bytearray(len(second_owner))
    assert service._snapshot_owner is None


def test_has_enough_volume_accepts_higher_range() -> None:
    filt = Filter()
    volume = {"size": 5, "range": "M"}
    assert filt.has_enough_volume("B", 1, volume) is True


def test_has_enough_volume_rejects_lower_size_same_range() -> None:
    filt = Filter()
    volume = {"size": 10, "range": "M"}
    assert filt.has_enough_volume("M", 5, volume) is False


def test_allow_and_deny_lists() -> None:
    filt = Filter()
    assert filt.is_on_allowed_list("BTC", ["BTC", "ETH"]) is True
    assert filt.is_on_allowed_list("XRP", ["BTC", "ETH"]) is False
    assert filt.is_on_deny_list("SCAM", ["SCAM"]) is True
    assert filt.is_on_deny_list("BTC", ["SCAM"]) is False


@pytest.mark.asyncio
async def test_get_cmc_marketcap_rank_returns_none_for_malformed_payload() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"status": {}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(client_factory=lambda **_kwargs: client)
    await service.start()
    try:
        filt = Filter(service)
        assert await filt.get_cmc_marketcap_rank("api-key", "BTC") is None
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cmc_snapshot_refresh_is_single_flight_for_multiple_symbols() -> None:
    request_count = 0
    release_response = asyncio.Event()

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        await release_response.wait()
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [
                    {"symbol": "BTC", "rank": 1},
                    {"symbol": "ETH", "rank": 2},
                ],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(client_factory=lambda **_kwargs: client)
    await service.start()
    try:
        lookups = asyncio.gather(
            service.lookup("api-key", "BTC"),
            service.lookup("api-key", "ETH"),
        )
        await asyncio.sleep(0)
        release_response.set()
        btc, eth = await lookups

        assert request_count == 1
        assert btc.rank == 1
        assert eth.rank == 2
        assert btc.available is True
        assert eth.available is True
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cmc_snapshot_uses_stale_data_while_refreshing() -> None:
    now = 1_000.0
    request_count = 0
    refresh_finished = asyncio.Event()

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        rank = 1 if request_count == 1 else 3
        if request_count == 2:
            refresh_finished.set()
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [{"symbol": "BTC", "rank": rank}],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(
        client_factory=lambda **_kwargs: client,
        clock=lambda: now,
    )
    await service.start()
    try:
        assert (await service.lookup("api-key", "BTC")).rank == 1
        now += SNAPSHOT_REFRESH_SECONDS + 1

        stale = await service.lookup("api-key", "BTC")
        assert stale.rank == 1
        assert stale.stale is True
        assert stale.reason_code == "cmc_snapshot_stale"

        await asyncio.wait_for(refresh_finished.wait(), timeout=1)
        await asyncio.sleep(0)
        refreshed = await service.lookup("api-key", "BTC")
        assert refreshed.rank == 3
        assert refreshed.stale is False
        assert request_count == 2
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cmc_snapshot_fails_closed_after_maximum_staleness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_000.0
    request_count = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            return httpx.Response(
                200,
                json={
                    "status": {"error_code": 0},
                    "data": [{"symbol": "BTC", "rank": 1}],
                },
            )
        return httpx.Response(503)

    monkeypatch.setattr("service.marketdata.enrichment.RETRY_DELAY_SECONDS", 0)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(
        client_factory=lambda **_kwargs: client,
        clock=lambda: now,
    )
    await service.start()
    try:
        assert (await service.lookup("api-key", "BTC")).available is True
        now += SNAPSHOT_MAX_STALE_SECONDS + 1

        expired = await service.lookup("api-key", "BTC")
        assert expired.available is False
        assert expired.rank is None
        assert expired.reason_code == "cmc_snapshot_unavailable"
        assert request_count == 4
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cmc_service_requires_lifespan_start_and_closes_client() -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: None))
    service = CoinMarketCapRankService(client_factory=lambda **_kwargs: client)

    unavailable = await service.lookup("api-key", "BTC")
    assert unavailable.reason_code == "cmc_service_not_started"

    await service.start()
    await service.start()
    await service.shutdown()
    assert client.is_closed is True


@pytest.mark.asyncio
async def test_cmc_lookup_rejects_missing_key_and_symbol() -> None:
    service = CoinMarketCapRankService(
        client_factory=lambda **_kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: None)
        )
    )
    await service.start()
    try:
        assert (await service.lookup("  ", "BTC")).reason_code == "cmc_api_key_missing"
        assert (
            await service.lookup("api-key", "  ")
        ).reason_code == "cmc_symbol_missing"
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cmc_lookup_reports_unranked_symbol_from_fresh_snapshot() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [{"symbol": "BTC", "rank": 1}],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(client_factory=lambda **_kwargs: client)
    await service.start()
    try:
        lookup = await service.lookup("api-key", "ETH")
        assert lookup.rank is None
        assert lookup.available is False
        assert lookup.reason_code == "cmc_symbol_not_ranked"
        assert lookup.snapshot_age_seconds is not None
        assert lookup.stale is False
    finally:
        await service.shutdown()


# Value: protects=the inclusive snapshot-age bounds in ``lookup`` (fresh
# through ``SNAPSHOT_REFRESH_SECONDS``, bounded-stale through
# ``SNAPSHOT_MAX_STALE_SECONDS``); fails_when=either comparison drops to
# ``<`` so an exactly-aged snapshot is treated as the next state; why_new=
# existing stale tests advance the clock by ``+ 1`` past each bound and
# never land on it; seam=``CoinMarketCapRankService`` with an injected
# clock and ``httpx.MockTransport``; no_claim=refresh scheduling itself,
# which the stale-while-revalidate tests pin.
@pytest.mark.asyncio
async def test_cmc_lookup_age_boundaries_are_inclusive() -> None:
    now = 1_000.0
    request_count = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [{"symbol": "BTC", "rank": 1}],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(
        client_factory=lambda **_kwargs: client,
        clock=lambda: now,
    )
    await service.start()
    try:
        assert (await service.lookup("api-key", "BTC")).stale is False
        now = 1_000.0 + SNAPSHOT_REFRESH_SECONDS
        at_refresh = await service.lookup("api-key", "BTC")
        assert at_refresh.stale is False
        assert at_refresh.reason_code == "cmc_snapshot_fresh"
        assert request_count == 1
        now = 1_000.0 + SNAPSHOT_MAX_STALE_SECONDS
        at_max_stale = await service.lookup("api-key", "BTC")
        assert at_max_stale.stale is True
        assert at_max_stale.reason_code == "cmc_snapshot_stale"
        assert at_max_stale.rank == 1
    finally:
        await service.shutdown()


# Value: protects=the stale flag on the unranked branch of
# ``_lookup_snapshot``; fails_when=the missing-rank branch hardcodes
# ``stale=False`` (or a fresh reason) so a stale snapshot reports a
# missing symbol as fresh; why_new=existing tests cover stale-ranked and
# fresh-unranked lookups but not their cross-product; seam=
# ``CoinMarketCapRankService`` with an injected clock and
# ``httpx.MockTransport``; no_claim=the scheduled background refresh.
@pytest.mark.asyncio
async def test_cmc_lookup_reports_unranked_symbol_from_stale_snapshot() -> None:
    now = 1_000.0

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [{"symbol": "BTC", "rank": 1}],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(
        client_factory=lambda **_kwargs: client,
        clock=lambda: now,
    )
    await service.start()
    try:
        assert (await service.lookup("api-key", "BTC")).rank == 1
        now += SNAPSHOT_REFRESH_SECONDS + 1
        lookup = await service.lookup("api-key", "ETH")
        assert lookup.rank is None
        assert lookup.available is False
        assert lookup.reason_code == "cmc_symbol_not_ranked"
        assert lookup.stale is True
        assert lookup.snapshot_age_seconds is not None
        assert lookup.snapshot_age_seconds > SNAPSHOT_REFRESH_SECONDS
    finally:
        await service.shutdown()


# Value: protects=transient-failure recovery in ``_refresh``: a retry
# after an HTTP error must install and return the fetched snapshot;
# fails_when=the loop returns ``None`` after the first failure (or never
# re-issues the request) despite ``REQUEST_ATTEMPTS > 1``; why_new=
# existing tests cover first-attempt success and all-attempts failure
# but no success on a later attempt; seam=``CoinMarketCapRankService``
# with a counting ``httpx.MockTransport`` and zero retry delay;
# no_claim=retry timing/backoff values.
@pytest.mark.asyncio
async def test_cmc_refresh_succeeds_after_transient_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("service.marketdata.enrichment.RETRY_DELAY_SECONDS", 0)
    request_count = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [{"symbol": "BTC", "rank": 7}],
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(client_factory=lambda **_kwargs: client)
    await service.start()
    try:
        lookup = await service.lookup("api-key", "BTC")
        assert lookup.rank == 7
        assert lookup.available is True
        assert lookup.reason_code == "cmc_snapshot_fresh"
        assert request_count == 2
        # The retry installed the snapshot: a second lookup is a cache hit.
        assert (await service.lookup("api-key", "BTC")).rank == 7
        assert request_count == 2
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_cmc_refresh_returns_none_without_client() -> None:
    service = CoinMarketCapRankService()
    assert await service._refresh("api-key") is None


# Value: protects=``_parse_ranks`` rejecting structurally invalid
# provider payloads with ``ValueError`` instead of raising
# ``AttributeError``/``KeyError`` or admitting non-integer ranks;
# fails_when=the ``isinstance(status, dict)`` guard is dropped (a
# missing/non-dict ``status`` escapes as ``AttributeError``) or float
# ranks are admitted; why_new=extension: the original cases covered
# error codes and data shape but not a missing/non-dict ``status``, a
# float rank, or a missing rank; seam=direct ``_parse_ranks`` call;
# no_claim=HTTP retry handling of a rejected payload.
@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"status": {"error_code": 1}, "data": [{"symbol": "BTC", "rank": 1}]},
        {"status": {"error_code": 0}, "data": {"symbol": "BTC"}},
        {"status": {"error_code": 0}, "data": []},
        {"status": {"error_code": 0}, "data": ["BTC", {"symbol": "BTC", "rank": 0}]},
        {"status": {"error_code": 0}, "data": [{"symbol": "BTC", "rank": True}]},
        {"status": {"error_code": 0}, "data": [{"symbol": "  ", "rank": 1}]},
        {"data": [{"symbol": "BTC", "rank": 1}]},
        {"status": "ok", "data": [{"symbol": "BTC", "rank": 1}]},
        {"status": {"error_code": 0}, "data": [{"symbol": "BTC", "rank": 1.0}]},
        {"status": {"error_code": 0}, "data": [{"symbol": "BTC"}]},
    ],
)
def test_cmc_parse_ranks_rejects_invalid_payloads(payload) -> None:
    with pytest.raises(ValueError):
        CoinMarketCapRankService._parse_ranks(payload)


def test_cmc_parse_ranks_normalizes_skips_invalid_and_keeps_first_duplicate() -> None:
    ranks = CoinMarketCapRankService._parse_ranks(
        {
            "status": {"error_code": 0},
            "data": [
                "not-a-dict",
                {"symbol": " btc ", "rank": 2},
                {"symbol": "BTC", "rank": 9},
                {"symbol": "ETH", "rank": -1},
                {"symbol": "SOL", "rank": 3},
            ],
        }
    )

    assert ranks == {"BTC": 2, "SOL": 3}


@pytest.mark.asyncio
async def test_cmc_shutdown_cancels_pending_stale_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 1_000.0
    request_count = 0
    refresh_started = asyncio.Event()
    refresh_blocked = asyncio.Event()

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        if request_count == 1:
            return httpx.Response(
                200,
                json={
                    "status": {"error_code": 0},
                    "data": [{"symbol": "BTC", "rank": 1}],
                },
            )
        refresh_started.set()
        await refresh_blocked.wait()
        return httpx.Response(
            200,
            json={
                "status": {"error_code": 0},
                "data": [{"symbol": "BTC", "rank": 2}],
            },
        )

    monkeypatch.setattr("service.marketdata.enrichment.RETRY_DELAY_SECONDS", 0)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(
        client_factory=lambda **_kwargs: client,
        clock=lambda: now,
    )
    await service.start()
    try:
        assert (await service.lookup("api-key", "BTC")).rank == 1
        now += SNAPSHOT_REFRESH_SECONDS + 1
        stale = await service.lookup("api-key", "BTC")
        assert stale.stale is True
        await asyncio.wait_for(refresh_started.wait(), timeout=1)
        pending = service._refresh_task
        assert pending is not None
        assert (await service.lookup("api-key", "BTC")).stale is True
        assert service._refresh_task is pending
        assert request_count == 2
        await service.shutdown()
        assert service._refresh_task is None
        assert service._snapshot is None
        assert service._snapshot_owner is None
        assert client.is_closed is True
    finally:
        refresh_blocked.set()
        await service.shutdown()


@pytest.mark.asyncio
async def test_cmc_refresh_failure_logs_once_per_attempt_without_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import logging

    from service.marketdata.enrichment import coin_market_cap_logging

    monkeypatch.setattr("service.marketdata.enrichment.RETRY_DELAY_SECONDS", 0)
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    service = CoinMarketCapRankService(client_factory=lambda **_kwargs: client)
    capture = _Capture()
    previous_level = coin_market_cap_logging.level
    coin_market_cap_logging.setLevel(logging.WARNING)
    coin_market_cap_logging.addHandler(capture)
    try:
        await service.start()
        lookup = await service.lookup("secret-api-key", "BTC")
        await service.shutdown()
    finally:
        coin_market_cap_logging.removeHandler(capture)
        coin_market_cap_logging.setLevel(previous_level)

    assert lookup.reason_code == "cmc_snapshot_unavailable"
    assert len(records) == 3
    assert all(record.levelno == logging.WARNING for record in records)
    assert all("secret-api-key" not in record.getMessage() for record in records)
