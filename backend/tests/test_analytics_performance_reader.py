"""Coverage for the Phase 5h accumulation performance-reader seam.

These tests cover seam branches the pre-existing suite reaches only
through one happy path: rebinding to a graph with no accumulation
runtime, on-demand readiness/report/currency reads, reader failures in
``Statistic._get_profit_base``, and history/quote rejection in
``Statistic._accumulation_history``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from service.analytics import (
    AccumulationPerformanceSnapshot,
    Statistic,
    bind_accumulation_performance_reader,
    read_accumulation_performance,
    unbind_accumulation_performance_reader,
)
from service.runtime_services import (
    activate_runtime_services,
    build_runtime_services,
    deactivate_runtime_services,
    reset_runtime_services_for_testing,
)


def _fake_accumulation_runtime(state):
    """Stand in for AccumulationRuntime, driven by a mutable state dict."""
    return SimpleNamespace(
        ready=True,
        adapter=SimpleNamespace(config_provider=lambda: state["config"]),
        performance=AsyncMock(side_effect=lambda: state["report"]),
    )


def _bind_reader(snapshot):
    class _Reader:
        async def read(self):
            return snapshot

    owner = object()
    bind_accumulation_performance_reader(_Reader(), owner=owner)
    return owner


@pytest.mark.asyncio
async def test_activating_graph_without_accumulation_clears_previous_reader():
    """Rebinding to a no-accumulation graph must drop the previous reader.

    Value: protects=the bind-None contract of activate_runtime_services:
        activating a graph with no accumulation runtime clears any reader
        bound by a previous graph, so stale valuations are never served;
    fails_when=activate_runtime_services binds only when accumulation
        is not None, leaving the previous graph's reader active;
    why_new=existing tests activate a no-accumulation graph only after
        a reset (already unbound) and never after a bound reader;
    seam=the public analytics reader, no DB; no_claim=valuation math.
    """
    reset_runtime_services_for_testing()
    state = {"ready": True, "config": {"currency": "USDC"}, "report": {"tag": "first"}}
    first_services = build_runtime_services(
        accumulation=_fake_accumulation_runtime(state)
    )
    second_services = build_runtime_services()
    try:
        activate_runtime_services(first_services)
        assert (await read_accumulation_performance()).report == {"tag": "first"}
        activate_runtime_services(second_services)
        assert await read_accumulation_performance() is None
    finally:
        deactivate_runtime_services(second_services)
        deactivate_runtime_services(first_services)
        reset_runtime_services_for_testing()
    assert await read_accumulation_performance() is None


@pytest.mark.asyncio
async def test_performance_reader_reads_ready_report_and_currency_on_demand():
    """The runtime reader must re-read readiness, report, and currency per call.

    Value: protects=_accumulation_performance_reader's on-demand contract
        inherited from the former direct runtime reads: readiness flips
        both ways, a changed report, a lowercase currency, and a missing
        currency key are all honoured at read time;
    fails_when=the reader captures readiness, report, or currency at
        activation, uppercases nothing, or raises on a missing key;
    why_new=existing runtime tests use static uppercase fixtures and
        flip readiness only from unready to ready;
    seam=the public analytics reader, no DB; no_claim=valuation math.
    """
    reset_runtime_services_for_testing()
    state = {
        "ready": True,
        "config": {"currency": "usdc"},
        "report": {"tag": "first"},
    }
    runtime = _fake_accumulation_runtime(state)
    services = build_runtime_services(accumulation=runtime)
    try:
        activate_runtime_services(services)
        snapshot = await read_accumulation_performance()
        assert snapshot is not None
        assert snapshot.report == {"tag": "first"}
        assert snapshot.quote_currency == "USDC"

        runtime.ready = False
        assert await read_accumulation_performance() is None

        runtime.ready = True
        state["report"] = {"tag": "second"}
        state["config"] = {"currency": "usdt"}
        snapshot = await read_accumulation_performance()
        assert snapshot is not None
        assert snapshot.report == {"tag": "second"}
        assert snapshot.quote_currency == "USDT"

        state["config"] = {}
        snapshot = await read_accumulation_performance()
        assert snapshot is not None
        assert snapshot.quote_currency == ""
    finally:
        deactivate_runtime_services(services)
        reset_runtime_services_for_testing()
    assert await read_accumulation_performance() is None


def _mock_profit_base_dependencies(statistic, monkeypatch):
    """Mock every DB-touching helper of ``_get_profit_base``."""
    monkeypatch.setattr(
        "service.analytics.performance.realized_closed_trades", lambda: object()
    )
    monkeypatch.setattr(
        statistic,
        "_get_open_trade_profit_snapshot",
        AsyncMock(return_value=(1.5, 40.0)),
    )
    monkeypatch.setattr(statistic, "_get_sum_value", AsyncMock(return_value=3.0))
    monkeypatch.setattr(statistic, "_get_profit_rows_since", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        statistic, "_performance_complete", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        "service.analytics.performance.has_unverified_manual_stop_profit",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        statistic, "_accumulation_history", AsyncMock(return_value=({}, False))
    )
    monkeypatch.setattr(statistic, "_store_upnl_snapshot", AsyncMock())


@pytest.mark.asyncio
async def test_profit_base_retains_dca_subtotals_when_reader_raises(monkeypatch):
    """A failing performance reader must not break the profit base.

    Value: protects=the (ValueError, OSError, TimeoutError) boundary
        around read_accumulation_performance() in _get_profit_base: a
        valuation failure keeps the Dynamic DCA subtotals and the
        dynamic_dca_only scope instead of raising;
    fails_when=the reader call leaves the try block, the exception
        tuple narrows, or a failed read marks performance_complete;
    why_new=no test binds a raising reader through the new seam (the
        former runtime.performance() failure path was never exercised);
    seam=Statistic helpers mocked as in test_statistic_upnl_history,
        no DB; no_claim=logging text.
    """

    class _RaisingReader:
        def __init__(self, error_type):
            self._error_type = error_type

        async def read(self):
            raise self._error_type("valuation unavailable")

    statistic = Statistic()
    _mock_profit_base_dependencies(statistic, monkeypatch)
    try:
        for error_type in (ValueError, OSError, TimeoutError):
            owner = object()
            bind_accumulation_performance_reader(
                _RaisingReader(error_type), owner=owner
            )
            result = await statistic._get_profit_base()
            unbind_accumulation_performance_reader(owner)
            assert result["performance_complete"] is False
            assert result["performance_scope"] == "dynamic_dca_only"
            assert "accumulation_performance" not in result
            assert result["upnl"] == 1.5
            assert result["profit_overall"] == 4.5
    finally:
        unbind_accumulation_performance_reader()
    assert await read_accumulation_performance() is None


@pytest.mark.asyncio
async def test_accumulation_history_rejects_incomplete_and_mixed_quote_reports(
    monkeypatch,
):
    """History merges only complete, single-quote reports.

    Value: protects=_accumulation_history's two rejection branches via
        the new snapshot seam: history_complete=False short-circuits
        before accumulated_daily_history, and a history row whose quote
        differs from the snapshot currency yields no history;
    fails_when=the history_complete gate is dropped (extra DB read and
        a possibly incomplete merge) or the quote comparison is
        skipped/inverted;
    why_new=existing integration tests exercise only the complete,
        matching-quote happy path through the seam;
    seam=accumulated_daily_history mocked, no DB; no_claim=history math.
    """
    history = AsyncMock(
        return_value=[{"quote": "USDT", "date": "2026-12-01", "profit": "1.00"}]
    )
    monkeypatch.setattr(
        "service.accumulation.performance.accumulated_daily_history", history
    )
    statistic = Statistic()
    owner = _bind_reader(
        AccumulationPerformanceSnapshot(
            report={"history_complete": False}, quote_currency="USDC"
        )
    )
    try:
        assert await statistic._accumulation_history() == ({}, False)
        history.assert_not_awaited()

        unbind_accumulation_performance_reader(owner)
        owner = _bind_reader(
            AccumulationPerformanceSnapshot(
                report={"history_complete": True}, quote_currency="USDC"
            )
        )
        assert await statistic._accumulation_history() == ({}, False)
        history.assert_awaited_once()
    finally:
        unbind_accumulation_performance_reader(owner)
        unbind_accumulation_performance_reader()


@pytest.mark.asyncio
async def test_profit_base_does_not_inflate_totals_for_mixed_quote_report(monkeypatch):
    """A complete report with mixed quotes must not be treated as complete.

    Value: protects=_get_profit_base's all-quotes-match gate via the
        snapshot seam: unrealized/realized are added and
        performance_complete set only when every by_quote group uses
        the snapshot currency, and not at all when the report itself
        is incomplete;
    fails_when=the gate becomes any(), the quote check is dropped, or
        totals are added before the completeness check;
    why_new=existing integration tests cover only the single-quote
        complete happy path through the seam;
    seam=Statistic helpers mocked as in test_statistic_upnl_history,
        no DB; no_claim=report construction.
    """
    mixed = {
        "complete": True,
        "by_quote": [
            {"quote": "USDC", "unrealized": 10, "realized": 5},
            {"quote": "USDT", "unrealized": 20, "realized": 7},
        ],
    }
    incomplete = {
        "complete": False,
        "by_quote": [{"quote": "USDC", "unrealized": 99, "realized": 99}],
    }
    statistic = Statistic()
    _mock_profit_base_dependencies(statistic, monkeypatch)
    try:
        for report in (mixed, incomplete):
            owner = _bind_reader(
                AccumulationPerformanceSnapshot(report=report, quote_currency="USDC")
            )
            result = await statistic._get_profit_base()
            unbind_accumulation_performance_reader(owner)
            assert result["accumulation_performance"] == report
            assert result["performance_complete"] is False
            assert result["performance_scope"] == "dynamic_dca_only"
            assert result["upnl"] == 1.5
            assert result["profit_overall"] == 4.5
    finally:
        unbind_accumulation_performance_reader()
