import asyncio
import os
import types

import pytest
import signals.csv_signal as csv_signal_module
from signals.csv_signal import SignalPlugin
from tortoise import Tortoise


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
async def test_csv_source_loads_one_fee_aware_row_as_inline_text(ending):
    row = "08/10/2026 17:29:20;BTC/USDC;81300;0.01227109;0.00003075;BTC;net;"
    plugin = SignalPlugin(asyncio.Queue())
    try:
        content = await plugin._load_csv_content(row + ending)
        entries = plugin.import_service._parse_csv_rows(content, "USDC")
        assert content == row
        assert list(entries) == ["BTC/USDC"]
        assert len(entries["BTC/USDC"]) == 1
        assert entries["BTC/USDC"][0]["amount"] == pytest.approx(0.01227109)
        assert entries["BTC/USDC"][0]["base_fee"] == "0.00003075"
    finally:
        await plugin.shutdown()


@pytest.mark.asyncio
async def test_csv_source_keeps_multiline_and_legacy_rows_inline():
    plugin = SignalPlugin(asyncio.Queue())
    row = "08/10/2026 17:29:20;BTC/USDC;81300;0.01227109"
    try:
        for source in (row, "date;symbol;price;amount\n" + row):
            content = await plugin._load_csv_content(source)
            entries = plugin.import_service._parse_csv_rows(content, "USDC")
            assert content == source
            assert len(entries["BTC/USDC"]) == 1
    finally:
        await plugin.shutdown()


@pytest.mark.asyncio
async def test_csv_source_reads_a_file_without_reclassifying_its_contents(tmp_path):
    source = tmp_path / "one;trade.csv"
    row = "08/10/2026 17:29:20;BTC/USDC;81300;0.01227109"
    source.write_text(row, encoding="utf-8-sig")
    plugin = SignalPlugin(asyncio.Queue())
    try:
        assert await plugin._load_csv_content(str(source)) == row
        with pytest.raises(ValueError, match="CSV source file not found"):
            await plugin._load_csv_content(str(tmp_path / "missing.csv"))
    finally:
        await plugin.shutdown()


@pytest.mark.asyncio
async def test_csv_source_preserves_url_loading_with_semicolons(monkeypatch):
    import httpx

    row = "08/10/2026 17:29:20;BTC/USDC;81300;0.01227109"
    url = "https://csv.example/trades;export;spot;latest"
    requested = []

    def respond(request):
        requested.append(str(request.url))
        return httpx.Response(200, text=row)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs),
    )
    plugin = SignalPlugin(asyncio.Queue())
    try:
        assert await plugin._load_csv_content(url) == row
        assert requested == [url]
    finally:
        await plugin.shutdown()


class _DummyOpenTradesZero:
    @classmethod
    def all(cls):
        return cls()

    async def count(self) -> int:
        return 0


class _DummyOpenTradesOne:
    @classmethod
    def all(cls):
        return cls()

    async def count(self) -> int:
        return 1


@pytest.mark.asyncio
async def test_csv_signal_imports_and_pushes_symbols(monkeypatch) -> None:
    watcher_queue: asyncio.Queue[list[str]] = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)

    monkeypatch.setattr(csv_signal_module.model, "OpenTrades", _DummyOpenTradesZero)

    async def fake_load_csv_content(_source: str) -> str:
        return (
            "date;symbol;price;amount\n"
            "18/08/2025 19:32:00;BTC/USDC;117644.41;0.00099153\n"
            "24/08/2025 15:04:00;BTC/USDC;112170.19;0.03863000\n"
        )

    monkeypatch.setattr(plugin, "_load_csv_content", fake_load_csv_content)

    imported = []
    history_calls = []

    async def fake_import_from_csv(**kwargs):
        imported.append(kwargs)
        plugin.status = False
        return {
            "symbols": ["BTC/USDC"],
            "symbol_count": 1,
            "row_count": 2,
        }

    def fake_parse_csv_rows(_csv_content: str, _quote_currency: str):
        return {
            "BTC/USDC": [
                {
                    "timestamp": 1_760_000_000_000,
                    "price": 117644.41,
                    "amount": 0.00099153,
                },
                {"timestamp": 1_760_000_300_000, "price": 112170.19, "amount": 0.03863},
            ]
        }

    async def fake_is_content_imported(*_args, **_kwargs):
        return False

    plugin.import_service = types.SimpleNamespace(
        import_from_csv=fake_import_from_csv,
        _parse_csv_rows=fake_parse_csv_rows,
        is_content_imported=fake_is_content_imported,
    )

    async def fake_add_history_data_for_symbol(**kwargs):
        history_calls.append(kwargs)
        return True

    plugin.data = types.SimpleNamespace(
        add_history_data_for_symbol=fake_add_history_data_for_symbol
    )

    async def fake_sleep(_seconds: float) -> None:
        plugin.status = False

    monkeypatch.setattr(csv_signal_module.asyncio, "sleep", fake_sleep)

    await plugin.run(
        {
            "currency": "USDC",
            "tp": 1.0,
            "timeframe": "5m",
            "signal_settings": '{"csv_source":"/tmp/trades.csv"}',
        }
    )

    assert len(imported) == 1
    assert len(history_calls) == 1
    assert history_calls[0]["symbol"] == "BTC/USDC"
    assert history_calls[0]["since_ms"] == 1_759_999_700_000
    assert watcher_queue.get_nowait() == ["BTC/USDC"]


@pytest.mark.asyncio
async def test_csv_signal_prefills_history_from_parsed_first_row(monkeypatch) -> None:
    watcher_queue: asyncio.Queue[list[str]] = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)

    monkeypatch.setattr(csv_signal_module.model, "OpenTrades", _DummyOpenTradesZero)

    async def fake_load_csv_content(_source: str) -> str:
        return (
            "date;symbol;price;amount\n"
            "18/08/2025 19:32:00;BTC/USDC;117644.41;0.00099153\n"
            "24/08/2025 15:04:00;BTC/USDC;112170.19;0.03863000\n"
        )

    monkeypatch.setattr(plugin, "_load_csv_content", fake_load_csv_content)

    history_calls = []

    async def fake_import_from_csv(**kwargs):
        plugin.status = False
        return {"symbols": ["BTC/USDC"], "symbol_count": 1, "row_count": 2}

    def fake_parse_csv_rows(_csv_content: str, _quote_currency: str):
        return {
            "BTC/USDC": [
                {
                    "timestamp": 1_760_000_000_000,
                    "price": 117644.41,
                    "amount": 0.00099153,
                },
                {"timestamp": 1_760_000_300_000, "price": 112170.19, "amount": 0.03863},
            ]
        }

    async def fake_is_content_imported(*_args, **_kwargs):
        return False

    plugin.import_service = types.SimpleNamespace(
        import_from_csv=fake_import_from_csv,
        _parse_csv_rows=fake_parse_csv_rows,
        is_content_imported=fake_is_content_imported,
    )

    async def fake_add_history_data_for_symbol(**kwargs):
        history_calls.append(kwargs)
        return True

    plugin.data = types.SimpleNamespace(
        add_history_data_for_symbol=fake_add_history_data_for_symbol
    )

    async def fake_sleep(_seconds: float) -> None:
        plugin.status = False

    monkeypatch.setattr(csv_signal_module.asyncio, "sleep", fake_sleep)

    await plugin.run(
        {
            "currency": "USDC",
            "tp": 1.0,
            "timeframe": "15m",
            "signal_settings": '{"csv_source":"/tmp/trades.csv"}',
        }
    )

    assert len(history_calls) == 1
    assert history_calls[0]["since_ms"] == 1759999100000
    assert watcher_queue.get_nowait() == ["BTC/USDC"]


@pytest.mark.asyncio
async def test_csv_signal_skips_import_when_open_trades_exist(monkeypatch) -> None:
    watcher_queue: asyncio.Queue[list[str]] = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)

    monkeypatch.setattr(csv_signal_module.model, "OpenTrades", _DummyOpenTradesOne)

    async def fake_import_from_csv(**kwargs):
        raise AssertionError("Import should be skipped when open trades exist.")

    plugin.import_service = types.SimpleNamespace(import_from_csv=fake_import_from_csv)

    async def fake_sleep(_seconds: float) -> None:
        plugin.status = False

    monkeypatch.setattr(csv_signal_module.asyncio, "sleep", fake_sleep)

    await plugin.run(
        {
            "currency": "USDC",
            "tp": 1.0,
            "signal_settings": '{"csv_source":"/tmp/trades.csv"}',
        }
    )

    assert watcher_queue.empty()


@pytest.mark.asyncio
async def test_csv_signal_restart_after_close_does_not_reimport(
    tmp_path, monkeypatch
) -> None:
    # Value: protects=a restart after the imported trade closes (or its
    # remainder archives) does not re-import the same CSV holdings as a
    # fresh deal; fails_when=the import guard relies only on
    # OpenTrades/Trades rows that a close deletes; why_new=restart
    # through the plugin after a close had no proof; seam=none (real DB)
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    csv_content = (
        "date;symbol;price;amount\n"
        "18/08/2025 19:32:00;BTC/USDC;117644.41;0.00099153\n"
        "24/08/2025 15:04:00;BTC/USDC;112170.19;0.03863000\n"
    )
    config = {
        "currency": "USDC",
        "tp": 1.0,
        "timeframe": "5m",
        "signal_settings": '{"csv_source":"/tmp/trades.csv"}',
    }

    def make_plugin():
        plugin = SignalPlugin(asyncio.Queue())
        plugin.config = config

        async def fake_load_csv_content(_source: str) -> str:
            return csv_content

        async def fake_add_history_data_for_symbol(**_kwargs):
            return True

        async def fake_close() -> None:
            return None

        monkeypatch.setattr(plugin, "_load_csv_content", fake_load_csv_content)
        plugin.data = types.SimpleNamespace(
            add_history_data_for_symbol=fake_add_history_data_for_symbol,
            close=fake_close,
        )
        return plugin

    try:
        assert await make_plugin()._import_once() is True
        assert await model.OpenTrades.all().count() == 1
        assert await model.Trades.all().count() == 2
        assert await model.CsvImportIdentity.all().count() == 1

        # Simulate a close/archival: both active tables are deleted,
        # leaving only the durable import identity behind.
        await model.OpenTrades.all().delete()
        await model.Trades.all().delete()

        assert await make_plugin()._import_once() is True
        assert await model.OpenTrades.all().count() == 0
        assert await model.Trades.all().count() == 0
        assert await model.CsvImportIdentity.all().count() == 1
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_csv_signal_upgrade_seeds_legacy_import_identity(
    tmp_path, monkeypatch
) -> None:
    # Value: protects=a pre-upgrade CSV import still blocks re-import
    # after its deal closes; fails_when=the migration seeds no legacy
    # identity (empty table); why_new=only post-upgrade imports were
    # proven; seam=none (real DB + real migration)
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model
    from service.infra.database import Database
    from service.signals.csv_import import CSVSignalImportService

    csv_content = (
        "date;symbol;price;amount\n"
        "18/08/2025 19:32:00;BTC/USDC;117644.41;0.00099153\n"
        "24/08/2025 15:04:00;BTC/USDC;112170.19;0.03863000\n"
    )
    first = sorted(
        CSVSignalImportService()._parse_csv_rows(csv_content, "USDC")["BTC/USDC"],
        key=lambda row: row["timestamp"],
    )[0]
    # A pre-upgrade import: Trades row present, no identity record yet.
    await model.Trades.create(
        timestamp=str(first["timestamp"]),
        ordersize=first["price"] * first["amount"],
        fee=0,
        amount=first["amount"],
        amount_fee=0,
        price=first["price"],
        symbol="BTC/USDC",
        orderid="legacy-1",
        bot="bot",
        ordertype="baseorder",
        direction="buy",
        side="buy",
    )

    database = Database()
    database.db_url = f"sqlite://{db_path}"
    await database._ensure_csv_import_identity()
    await database._ensure_csv_import_identity()  # idempotent
    assert await model.CsvImportIdentity.all().count() == 1

    # Deal closes after upgrade: Trades deleted, identity must block.
    await model.Trades.all().delete()
    plugin = SignalPlugin(asyncio.Queue())
    plugin.config = {
        "currency": "USDC",
        "tp": 1.0,
        "timeframe": "5m",
        "signal_settings": '{"csv_source":"/tmp/trades.csv"}',
    }

    async def fake_load_csv_content(_source: str) -> str:
        return csv_content

    async def fake_add_history_data_for_symbol(**_kwargs):
        return True

    async def fake_close() -> None:
        return None

    monkeypatch.setattr(plugin, "_load_csv_content", fake_load_csv_content)
    plugin.data = types.SimpleNamespace(
        add_history_data_for_symbol=fake_add_history_data_for_symbol,
        close=fake_close,
    )
    try:
        assert await plugin._import_once() is True
        assert await model.OpenTrades.all().count() == 0
        assert await model.Trades.all().count() == 0
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_csv_signal_blocks_import_when_history_prefill_fails(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    import model

    watcher_queue: asyncio.Queue[list[str]] = asyncio.Queue()
    plugin = SignalPlugin(watcher_queue)

    async def fake_load_csv_content(_source: str) -> str:
        return (
            "date;symbol;price;amount\n"
            "18/08/2025 19:32:00;BTC/USDC;117644.41;0.00099153\n"
            "24/08/2025 15:04:00;BTC/USDC;112170.19;0.03863000\n"
        )

    monkeypatch.setattr(plugin, "_load_csv_content", fake_load_csv_content)

    events: list[str] = []

    async def fake_add_history_data_for_symbol(**_kwargs):
        events.append("prefill")
        return False

    async def fake_close() -> None:
        return None

    plugin.data = types.SimpleNamespace(
        add_history_data_for_symbol=fake_add_history_data_for_symbol,
        close=fake_close,
    )

    original_import_from_csv = plugin.import_service.import_from_csv

    async def tracked_import_from_csv(**kwargs):
        events.append("import")
        return await original_import_from_csv(**kwargs)

    plugin.import_service.import_from_csv = tracked_import_from_csv

    async def fake_sleep(_seconds: float) -> None:
        plugin.status = False

    monkeypatch.setattr(csv_signal_module.asyncio, "sleep", fake_sleep)

    try:
        await plugin.run(
            {
                "currency": "USDC",
                "tp": 1.0,
                "timeframe": "5m",
                "signal_settings": '{"csv_source":"/tmp/trades.csv"}',
            }
        )

        assert events == ["prefill"]
        assert await model.OpenTrades.all().count() == 0
        assert await model.Trades.all().count() == 0
        assert watcher_queue.empty()
    finally:
        await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_accumulation_csv_bypasses_classic_import_with_existing_holdings(
    monkeypatch,
):
    from unittest.mock import AsyncMock

    from service.accumulation.entry import AccumulationEntryResult

    queue = asyncio.Queue()
    plugin = SignalPlugin(queue)
    plugin.config = {
        "trade_mode": "accumulation",
        "signal_settings": {"csv_source": "source"},
    }
    monkeypatch.setattr(csv_signal_module.model, "OpenTrades", _DummyOpenTradesOne)
    monkeypatch.setattr(
        plugin, "_load_csv_content", AsyncMock(return_value="exact CSV")
    )
    classic = AsyncMock(side_effect=AssertionError("No classic CSV writes"))
    monkeypatch.setattr(plugin.import_service, "import_from_csv", classic)
    entry = AsyncMock(
        return_value=(
            AccumulationEntryResult("BTC/USDC", "entry-1", "WAIT_VALIDATION"),
        )
    )
    plugin.accumulation_entry = types.SimpleNamespace(csv=entry)
    assert await plugin._import_once()
    entry.assert_awaited_once_with("exact CSV")
    classic.assert_not_awaited()
    assert await queue.get() == ["BTC/USDC"]
    await plugin.shutdown()


@pytest.mark.asyncio
async def test_accumulation_csv_rejects_disabled_runtime(monkeypatch):
    plugin = SignalPlugin(asyncio.Queue())
    plugin.config = {"trade_mode": "accumulation"}
    monkeypatch.setattr(csv_signal_module.model, "OpenTrades", _DummyOpenTradesZero)
    with pytest.raises(ValueError, match="not enabled"):
        await plugin._import_once()
    await plugin.shutdown()
