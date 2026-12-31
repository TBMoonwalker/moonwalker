"""Structural guards for the service/marketdata/ package (Phase 5b).

Value: protects=the lazy public surface of the marketdata context:
    importing service.marketdata must load none of its member modules,
    every curated name resolves to its owner's own object on first
    access, and production code outside the context reaches market data
    only through that surface (never through a marketdata member
    module);
fails_when=service/marketdata/__init__.py regrows an eager first-party
    import, a curated name stops resolving or resolves to a different
    object than its owner exports, the surface grows beyond the
    curated list without an update here, a deep
    ``service.marketdata.<member>`` import reappears outside the
    context, or a probe passes green under PYTHONOPTIMIZE;
why_new=Phase 5b moved nine flat market-data modules into
    service/marketdata/; the context guard pins the static import
    graph, but no test pinned the package surface or the
    public-surface-only boundary for cross-context callers, mirroring
    the dedicated guards for config, trading, and orders;
seam=none (subprocess import probes with the venv interpreter,
    mirroring test_trading_package_guards.py; AST-only checks for the
    import-shape rules);
no_claim=runtime wiring, candle values, or economic results.
"""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.marketdata
from service.marketdata import __all__ as PUBLIC_SURFACE

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "AthService",
    "CMC_MAP_URL",
    "CoinMarketCapRankService",
    "CompletedHistoryWindows",
    "Data",
    "ExternalVolume",
    "ExternalVolumeParseResult",
    "HistorySyncState",
    "HistorySyncWindow",
    "Housekeeper",
    "INDICATOR_CALCULATION_EXCEPTIONS",
    "Indicators",
    "LiveCandleReader",
    "MarketCapRankLookup",
    "MarketCapRankSnapshot",
    "NORMALIZED_TICKER_TIMESTAMP_SQL",
    "RECOVERABLE_HOUSEKEEPER_EXCEPTIONS",
    "REQUEST_ATTEMPTS",
    "REQUEST_TIMEOUT_SECONDS",
    "RETRY_DELAY_SECONDS",
    "SNAPSHOT_MAX_STALE_SECONDS",
    "SNAPSHOT_REFRESH_SECONDS",
    "align_timestamp_to_bucket_ceil",
    "align_timestamp_to_bucket_floor",
    "append_live_candle",
    "bind_live_candle_reader",
    "build_archived_ohlcv_payload",
    "build_live_candle_payload",
    "build_pair_ohlcv_payload",
    "build_required_timestamps",
    "build_resampled_ohlcv_payload",
    "calculate_min_candle_date",
    "coin_market_cap_rank_service",
    "completed_history_window",
    "get_live_candle_snapshot",
    "is_complete_since_first_available_candle",
    "parse_external_volume",
    "plan_boundary_fetch_starts",
    "resample_ohlcv_data",
    "resolve_required_history_window",
    "rows_to_dataframe",
    "serialize_ohlcv_dataframe",
    "timeframe_bucket_origin_milliseconds",
    "timeframe_to_milliseconds",
    "timeframe_to_seconds",
    "timestamp_to_unix_seconds",
    "unbind_live_candle_reader",
]

# Classes and functions carry __module__, so they resolve by identity
# and by owner module; the identity leg catches a same-module
# substitution that __module__ alone cannot distinguish.
EXPECTED_OWNERS = {
    "AthService": "service.marketdata.enrichment",
    "CoinMarketCapRankService": "service.marketdata.enrichment",
    "CompletedHistoryWindows": "service.marketdata.data",
    "Data": "service.marketdata.data",
    "ExternalVolume": "service.marketdata.enrichment",
    "ExternalVolumeParseResult": "service.marketdata.enrichment",
    "HistorySyncState": "service.marketdata.data",
    "HistorySyncWindow": "service.marketdata.data",
    "Housekeeper": "service.marketdata.housekeeper",
    "Indicators": "service.marketdata.indicators",
    "MarketCapRankLookup": "service.marketdata.enrichment",
    "MarketCapRankSnapshot": "service.marketdata.enrichment",
    "align_timestamp_to_bucket_ceil": "service.marketdata.data_timeframes",
    "align_timestamp_to_bucket_floor": "service.marketdata.data_timeframes",
    "append_live_candle": "service.marketdata.data",
    "bind_live_candle_reader": "service.marketdata.live_candles",
    "build_archived_ohlcv_payload": "service.marketdata.data",
    "build_live_candle_payload": "service.marketdata.data",
    "build_pair_ohlcv_payload": "service.marketdata.data",
    "build_required_timestamps": "service.marketdata.data",
    "build_resampled_ohlcv_payload": "service.marketdata.data",
    "calculate_min_candle_date": "service.marketdata.data_timeframes",
    "completed_history_window": "service.marketdata.data",
    "get_live_candle_snapshot": "service.marketdata.live_candles",
    "is_complete_since_first_available_candle": "service.marketdata.data",
    "parse_external_volume": "service.marketdata.enrichment",
    "plan_boundary_fetch_starts": "service.marketdata.data",
    "resample_ohlcv_data": "service.marketdata.data",
    "resolve_required_history_window": "service.marketdata.data_timeframes",
    "rows_to_dataframe": "service.marketdata.data",
    "serialize_ohlcv_dataframe": "service.marketdata.data",
    "timeframe_bucket_origin_milliseconds": "service.marketdata.data_timeframes",
    "timeframe_to_milliseconds": "service.marketdata.data_timeframes",
    "timeframe_to_seconds": "service.marketdata.data_timeframes",
    "timestamp_to_unix_seconds": "service.marketdata.data",
    "unbind_live_candle_reader": "service.marketdata.live_candles",
}

# Constants, plain data, the singleton instance, and the Callable
# alias carry no usable owner __module__, so they resolve by identity
# alone (the singleton's identity also pins the shared instance).
EXPECTED_CONSTANT_OWNERS = {
    "CMC_MAP_URL": "service.marketdata.enrichment",
    "INDICATOR_CALCULATION_EXCEPTIONS": "service.marketdata.indicators",
    "LiveCandleReader": "service.marketdata.live_candles",
    "NORMALIZED_TICKER_TIMESTAMP_SQL": "service.marketdata.housekeeper",
    "RECOVERABLE_HOUSEKEEPER_EXCEPTIONS": "service.marketdata.housekeeper",
    "REQUEST_ATTEMPTS": "service.marketdata.enrichment",
    "REQUEST_TIMEOUT_SECONDS": "service.marketdata.enrichment",
    "RETRY_DELAY_SECONDS": "service.marketdata.enrichment",
    "SNAPSHOT_MAX_STALE_SECONDS": "service.marketdata.enrichment",
    "SNAPSHOT_REFRESH_SECONDS": "service.marketdata.enrichment",
    "coin_market_cap_rank_service": "service.marketdata.enrichment",
}

# Member modules of the marketdata package; importing one by name from
# the package itself (``from service.marketdata import data``) is a
# deep import.
_MARKETDATA_MEMBERS = frozenset(
    {
        "data",
        "data_timeframes",
        "enrichment",
        "housekeeper",
        "indicators",
        "live_candles",
    }
)


def _run_probe(probe: str, tmp_path: Path) -> str:
    """Run one probe in a fresh interpreter and return its stdout."""
    env = {
        **os.environ,
        "PYTHONPATH": str(BACKEND_DIR),
        "MOONWALKER_LOG_DIR": str(tmp_path),
    }
    # Probe checks are assert statements: an optimized interpreter would
    # strip them and turn every guard into a no-op that passes green.
    env.pop("PYTHONOPTIMIZE", None)
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _resolution_probe(owners: dict[str, str], *, check_module: bool) -> str:
    """Build the probe that resolves every curated export in a fresh process.

    Each export is checked by identity against its owner module. When
    ``check_module`` is set, ``__module__`` must name the owner too, so a
    same-module substitution cannot pass on identity alone.
    """
    checks = "\n".join(
        (
            f"_exported = getattr(service.marketdata, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), {name!r}\n"
            + (
                f"assert _exported.__module__ == {owner!r}, {name!r}\n"
                if check_module
                else ""
            )
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    return (
        "import sys\n"
        "from importlib import import_module\n"
        "import service.marketdata\n"
        "assert not [n for n in sys.modules if n.startswith('service.marketdata.')]\n"
        f"{checks}\n"
        "print('resolved')\n"
    )


def test_importing_service_marketdata_loads_no_member_module(
    tmp_path: Path,
) -> None:
    """The context surface must not pull its member modules at import."""
    stdout = _run_probe(
        "import sys\n"
        "import service.marketdata\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.marketdata.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "[]"


def test_public_surface_access_loads_only_the_owner_module(tmp_path: Path) -> None:
    """Accessing one export loads its owner module and nothing else.

    Value: protects=the lazy surface against an eager cascade from one
        export to the whole package (for example a data helper pulling
        in the exchange transport through a shared import); the leaf
        ``timeframe_to_seconds`` owner imports only the standard
        library, so exactly one member module may appear;
        fails_when=accessing the export loads additional member modules
        or the value stops resolving; seam=none (fresh-process probe);
        no_claim=runtime behavior beyond the import inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.marketdata\n"
        "assert not [n for n in sys.modules if n.startswith('service.marketdata.')]\n"
        "assert service.marketdata.timeframe_to_seconds('4h') == 14400\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.marketdata.')\n"
        ")\n"
        "print(loaded)\n",
        tmp_path,
    )
    assert stdout == "['service.marketdata.data_timeframes']"


# Phase 6e merged these 16 exports from the retired
# ``data_history_sync`` (7) and ``data_ohlcv`` (9) modules into ``data``.
MERGED_DATA_NAMES = [
    "CompletedHistoryWindows",
    "HistorySyncState",
    "HistorySyncWindow",
    "append_live_candle",
    "build_archived_ohlcv_payload",
    "build_live_candle_payload",
    "build_pair_ohlcv_payload",
    "build_required_timestamps",
    "build_resampled_ohlcv_payload",
    "completed_history_window",
    "is_complete_since_first_available_candle",
    "plan_boundary_fetch_starts",
    "resample_ohlcv_data",
    "rows_to_dataframe",
    "serialize_ohlcv_dataframe",
    "timestamp_to_unix_seconds",
]

_RETIRED_MARKETDATA_MODULES = (
    "service.marketdata.data_history_sync",
    "service.marketdata.data_ohlcv",
)

_NO_SIDE_EFFECTS_PROBE = (
    "import asyncio\n"
    "import gc\n"
    "from tortoise import Tortoise\n"
    "assert Tortoise.is_inited() is False\n"
    "assert not [o for o in gc.get_objects() if type(o).__name__ == 'Exchange']\n"
    "try:\n"
    "    asyncio.get_running_loop()\n"
    "except RuntimeError:\n"
    "    pass\n"
    "else:\n"
    "    raise AssertionError('importing data started an event loop')\n"
)


def test_data_first_import_resolves_merged_helpers(tmp_path: Path) -> None:
    """Phase 6e: importing ``data`` first resolves all 16 merged helpers.

    Value: protects=``service.marketdata.data`` from keeping the history
    and OHLCV helpers in retired modules (or shims) that a data-first
    import would resolve to a different owner; fails_when=a merged name
    resolves to anything but ``service.marketdata.data`` or a retired
    module loads; seam=fresh-process probe; no_claim=runtime wiring
    beyond module identity and the no-side-effects inventory.
    """
    checks = "\n".join(
        f"assert getattr(data_module, {name!r}).__module__ == "
        f"'service.marketdata.data', {name!r}"
        for name in MERGED_DATA_NAMES
    )
    stdout = _run_probe(
        "import sys\n"
        "import service.marketdata.data as data_module\n"
        f"{checks}\n"
        "assert sorted(\n"
        "    n for n in sys.modules if n.startswith('service.marketdata.')\n"
        ") == [\n"
        "    'service.marketdata.data',\n"
        "    'service.marketdata.data_timeframes',\n"
        "    'service.marketdata.live_candles',\n"
        "]\n"
        + "".join(
            f"assert {retired!r} not in sys.modules\n"
            for retired in _RETIRED_MARKETDATA_MODULES
        )
        + _NO_SIDE_EFFECTS_PROBE
        + "print('data-first-ok')\n",
        tmp_path,
    )
    assert stdout == "data-first-ok"


def test_lazy_history_and_ohlcv_access_loads_only_data_family(
    tmp_path: Path,
) -> None:
    """Phase 6e: lazy history/OHLCV access adds only the data family.

    Value: protects=the lazy surface from a merged helper growing an
    import cascade (exchange transport, database, workers) on first
    access; fails_when=accessing ``HistorySyncWindow`` or
    ``rows_to_dataframe`` loads any member beyond ``data``,
    ``data_timeframes`` and ``live_candles``, or creates a database
    connection, exchange client or event loop; seam=fresh-process
    probe; no_claim=runtime behavior beyond the import inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.marketdata\n"
        "assert not [n for n in sys.modules "
        "if n.startswith('service.marketdata.')]\n"
        "from service.marketdata import HistorySyncWindow, rows_to_dataframe\n"
        "from service.marketdata.data import (\n"
        "    HistorySyncWindow as _DataHistorySyncWindow,\n"
        "    rows_to_dataframe as _data_rows_to_dataframe,\n"
        ")\n"
        "assert HistorySyncWindow is _DataHistorySyncWindow\n"
        "assert rows_to_dataframe is _data_rows_to_dataframe\n"
        "assert sorted(\n"
        "    n for n in sys.modules if n.startswith('service.marketdata.')\n"
        ") == [\n"
        "    'service.marketdata.data',\n"
        "    'service.marketdata.data_timeframes',\n"
        "    'service.marketdata.live_candles',\n"
        "]\n"
        + "".join(
            f"assert {retired!r} not in sys.modules\n"
            for retired in _RETIRED_MARKETDATA_MODULES
        )
        + _NO_SIDE_EFFECTS_PROBE
        + "print('lazy-data-family-ok')\n",
        tmp_path,
    )
    assert stdout == "lazy-data-family-ok"


def test_merged_helpers_consumers_first_import(tmp_path: Path) -> None:
    """Phase 6e: consumers importing first still share one ``data`` module.

    Value: protects=accumulation exchange, analytics backtest, replay
    indicators and the orchestration history warmup from binding merged helpers
    from different modules (or stale retired paths) depending on import
    order; replay resolves ``rows_to_dataframe`` and
    ``resample_ohlcv_data`` lazily through the public surface, so the
    identity check goes through ``service.marketdata``; fails_when=a
    consumer binds a retired module or the full 47-name surface no
    longer resolves by identity after the consumers load;
    seam=fresh-process probe; no_claim=exchange or database behavior
    (no client or connection is attached).
    """
    owners = EXPECTED_OWNERS | EXPECTED_CONSTANT_OWNERS
    checks = "\n".join(
        (
            f"_exported = getattr(service.marketdata, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), "
            f"{name!r}"
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        "import service.analytics.replay as replay\n"
        "# Phase 6g: replay resolves chart helpers lazily, so importing\n"
        "# it alone must not load the pandas/ccxt-backed data module.\n"
        "assert 'service.marketdata.data' not in sys.modules\n"
        "import service.accumulation.exchange as accumulation_exchange\n"
        "import service.analytics.backtest as backtest\n"
        "import service.orchestration.engine as engine\n"
        "import service.orchestration.history_warmup as warmup_module\n"
        "import service.marketdata\n"
        "import service.marketdata.data as data_module\n"
        "assert accumulation_exchange.HistorySyncWindow is "
        "data_module.HistorySyncWindow\n"
        "assert accumulation_exchange.completed_history_window is "
        "data_module.completed_history_window\n"
        "assert backtest.resample_ohlcv_data is data_module.resample_ohlcv_data\n"
        "assert service.marketdata.rows_to_dataframe is "
        "data_module.rows_to_dataframe\n"
        "assert service.marketdata.resample_ohlcv_data is "
        "data_module.resample_ohlcv_data\n"
        "assert warmup_module.Data is data_module.Data\n"
        + "".join(
            f"assert {retired!r} not in sys.modules\n"
            for retired in _RETIRED_MARKETDATA_MODULES
        )
        + f"{checks}\n"
        + "print('consumers-first-ok')\n",
        tmp_path,
    )
    assert stdout == "consumers-first-ok"


def test_retired_marketdata_helper_modules_do_not_exist(tmp_path: Path) -> None:
    """Phase 6e: the retired helper modules import no longer exist.

    Value: protects=``data_history_sync`` and ``data_ohlcv`` from
    returning as forwarding shims or duplicate definitions; fails_when
    =either retired path imports in a fresh process; seam=fresh-process
    probe; no_claim=anything beyond import existence.
    """
    stdout = _run_probe(
        "for _name in (\n"
        "    'service.marketdata.data_history_sync',\n"
        "    'service.marketdata.data_ohlcv',\n"
        "):\n"
        "    try:\n"
        "        __import__(_name)\n"
        "    except ModuleNotFoundError:\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError(_name)\n"
        "print('retired-absent')\n",
        tmp_path,
    )
    assert stdout == "retired-absent"


# Phase 6f merged these 14 exports from the retired ``coin_market_cap``
# (10), ``ath`` (1) and ``external_volume`` (3) modules into ``enrichment``.
MERGED_ENRICHMENT_NAMES = [
    "AthService",
    "CMC_MAP_URL",
    "CoinMarketCapRankService",
    "ExternalVolume",
    "ExternalVolumeParseResult",
    "MarketCapRankLookup",
    "MarketCapRankSnapshot",
    "REQUEST_ATTEMPTS",
    "REQUEST_TIMEOUT_SECONDS",
    "RETRY_DELAY_SECONDS",
    "SNAPSHOT_MAX_STALE_SECONDS",
    "SNAPSHOT_REFRESH_SECONDS",
    "coin_market_cap_rank_service",
    "parse_external_volume",
]

_RETIRED_ENRICHMENT_MODULES = (
    "service.marketdata.ath",
    "service.marketdata.coin_market_cap",
    "service.marketdata.external_volume",
)


def test_enrichment_first_import_resolves_merged_helpers(tmp_path: Path) -> None:
    """Phase 6f: importing ``enrichment`` first resolves all 14 merged names.

    Value: protects=``service.marketdata.enrichment`` from keeping the rank,
    ATH and volume helpers in retired modules (or shims) that an
    enrichment-first import would resolve to a different owner; fails_when=
    a merged name resolves to anything but ``service.marketdata.enrichment``
    or a retired module loads; seam=fresh-process probe; no_claim=runtime
    wiring beyond module identity and the no-side-effects inventory.
    """
    checks = "\n".join(
        f"assert {name!r} in enrichment.__dict__, {name!r}"
        for name in MERGED_ENRICHMENT_NAMES
    )
    stdout = _run_probe(
        "import sys\n"
        "import service.marketdata.enrichment as enrichment\n"
        f"{checks}\n"
        "assert sorted(\n"
        "    n for n in sys.modules if n.startswith('service.marketdata.')\n"
        ") == ['service.marketdata.enrichment']\n"
        + "".join(
            f"assert {retired!r} not in sys.modules\n"
            for retired in _RETIRED_ENRICHMENT_MODULES
        )
        + _NO_SIDE_EFFECTS_PROBE
        + "assert enrichment.coin_market_cap_rank_service._client is None\n"
        + "print('enrichment-first-ok')\n",
        tmp_path,
    )
    assert stdout == "enrichment-first-ok"


def test_lazy_enrichment_access_loads_only_enrichment(tmp_path: Path) -> None:
    """Phase 6f: lazy enrichment access loads only the merged module.

    Value: protects=the lazy surface from a merged helper growing an import
    cascade beyond ``enrichment`` on first access; fails_when=accessing an
    enrichment export loads any other member module, a retired module
    loads, or resolving the parser opens a client, database or worker;
    seam=fresh-process probe; no_claim=runtime behavior beyond the import
    inventory.
    """
    stdout = _run_probe(
        "import sys\n"
        "import service.marketdata\n"
        "assert not [n for n in sys.modules "
        "if n.startswith('service.marketdata.')]\n"
        "from service.marketdata import AthService, parse_external_volume\n"
        "from service.marketdata.enrichment import (\n"
        "    AthService as _EnrichmentAthService,\n"
        "    parse_external_volume as _enrichment_parse,\n"
        ")\n"
        "assert AthService is _EnrichmentAthService\n"
        "assert parse_external_volume is _enrichment_parse\n"
        "assert sorted(\n"
        "    n for n in sys.modules if n.startswith('service.marketdata.')\n"
        ") == ['service.marketdata.enrichment']\n"
        + "".join(
            f"assert {retired!r} not in sys.modules\n"
            for retired in _RETIRED_ENRICHMENT_MODULES
        )
        + _NO_SIDE_EFFECTS_PROBE
        + "from service.marketdata.enrichment import coin_market_cap_rank_service\n"
        + "assert coin_market_cap_rank_service._client is None\n"
        + "print('lazy-enrichment-ok')\n",
        tmp_path,
    )
    assert stdout == "lazy-enrichment-ok"


def test_enrichment_consumers_first_import(tmp_path: Path) -> None:
    """Phase 6f: signal and trading consumers first still share one module.

    Value: protects=``service.signals.filter`` and ``service.dca.engine``
    from binding rank/ATH helpers from different modules (or stale retired
    paths) depending on import order; fails_when=a consumer binds a retired
    module or the full 47-name surface no longer resolves by identity
    after the consumers load; seam=fresh-process probe; no_claim=rank or
    ATH behavior (no client or connection is attached).
    """
    owners = EXPECTED_OWNERS | EXPECTED_CONSTANT_OWNERS
    checks = "\n".join(
        (
            f"_exported = getattr(service.marketdata, {name!r})\n"
            f"assert _exported is getattr(import_module({owner!r}), {name!r}), "
            f"{name!r}"
        ).rstrip("\n")
        for name, owner in owners.items()
    )
    stdout = _run_probe(
        "import sys\n"
        "from importlib import import_module\n"
        "import service.signals.filter as filter_module\n"
        "import service.dca.engine as engine_module\n"
        "import service.marketdata\n"
        "import service.marketdata.enrichment as enrichment\n"
        "assert filter_module.CoinMarketCapRankService is "
        "enrichment.CoinMarketCapRankService\n"
        "assert filter_module.coin_market_cap_rank_service is "
        "enrichment.coin_market_cap_rank_service\n"
        "assert engine_module.AthService is enrichment.AthService\n"
        + "".join(
            f"assert {retired!r} not in sys.modules\n"
            for retired in _RETIRED_ENRICHMENT_MODULES
        )
        + f"{checks}\n"
        + "print('enrichment-consumers-first-ok')\n",
        tmp_path,
    )
    assert stdout == "enrichment-consumers-first-ok"


def test_enrichment_loggers_keep_distinct_destinations(tmp_path: Path) -> None:
    """Phase 6f: rank and ATH loggers keep their separate log files.

    Value: protects=the merged module from collapsing the two former
    module-global loggers into one destination; fails_when=rank warnings
    and ATH errors share a logger or a handler; seam=fresh-process probe;
    no_claim=anything beyond logger identity and handler paths.
    """
    stdout = _run_probe(
        "import logging\n"
        "import service.marketdata.enrichment as enrichment\n"
        "assert enrichment.coin_market_cap_logging is not "
        "enrichment.ath_logging\n"
        "assert enrichment.coin_market_cap_logging is "
        "logging.getLogger('coin_market_cap')\n"
        "assert enrichment.ath_logging is logging.getLogger('ath')\n"
        "cmc_files = sorted(\n"
        "    h.baseFilename for h in enrichment.coin_market_cap_logging.handlers\n"
        "    if isinstance(h, logging.FileHandler)\n"
        ")\n"
        "ath_files = sorted(\n"
        "    h.baseFilename for h in enrichment.ath_logging.handlers\n"
        "    if isinstance(h, logging.FileHandler)\n"
        ")\n"
        "assert len(cmc_files) == 1 and cmc_files[0].endswith('coin_market_cap.log')\n"
        "assert len(ath_files) == 1 and ath_files[0].endswith('ath.log')\n"
        "print('enrichment-loggers-ok')\n",
        tmp_path,
    )
    assert stdout == "enrichment-loggers-ok"


def test_retired_enrichment_modules_do_not_exist(tmp_path: Path) -> None:
    """Phase 6f: the retired enrichment modules no longer exist.

    Value: protects=``ath``, ``coin_market_cap`` and ``external_volume``
    from returning as forwarding shims or duplicate definitions; fails_when
    =any retired path imports in a fresh process; seam=fresh-process
    probe; no_claim=anything beyond import existence.
    """
    stdout = _run_probe(
        "for _name in (\n"
        "    'service.marketdata.ath',\n"
        "    'service.marketdata.coin_market_cap',\n"
        "    'service.marketdata.external_volume',\n"
        "):\n"
        "    try:\n"
        "        __import__(_name)\n"
        "    except ModuleNotFoundError:\n"
        "        pass\n"
        "    else:\n"
        "        raise AssertionError(_name)\n"
        "print('retired-enrichment-absent')\n",
        tmp_path,
    )
    assert stdout == "retired-enrichment-absent"


def test_public_surface_resolves_lazily(tmp_path: Path) -> None:
    """Every curated class/function resolves to its owner module on access."""
    assert set(EXPECTED_OWNERS).isdisjoint(EXPECTED_CONSTANT_OWNERS)
    assert set(EXPECTED_OWNERS) | set(EXPECTED_CONSTANT_OWNERS) == set(CURATED_SURFACE)
    stdout = _run_probe(_resolution_probe(EXPECTED_OWNERS, check_module=True), tmp_path)
    assert stdout == "resolved"


def test_public_surface_constants_resolve_lazily(tmp_path: Path) -> None:
    """Every curated constant/data export resolves by identity on access."""
    stdout = _run_probe(
        _resolution_probe(EXPECTED_CONSTANT_OWNERS, check_module=False), tmp_path
    )
    assert stdout == "resolved"


def test_probe_fails_closed_under_python_optimize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken export must fail the probe even with PYTHONOPTIMIZE set.

    Value: protects=every subprocess probe against an optimized
        interpreter silently stripping their assert checks;
        fails_when=_run_probe stops scrubbing PYTHONOPTIMIZE from the
        probe environment, letting a green probe pass over a broken
        surface; why_new=the Phase 5a/2 guards reproduced a resolution
        probe passing over a wrong export mapping under
        PYTHONOPTIMIZE=2 because the asserts were compiled out;
        seam=none (fresh-process probe under a monkeypatched
        environment); no_claim=anything beyond the probe's own failure
        behavior.
    """
    monkeypatch.setenv("PYTHONOPTIMIZE", "2")
    broken = dict(EXPECTED_OWNERS)
    # A wrong owner whose module lacks the name: the identity check must
    # raise in the probe and fail it closed.
    broken["Data"] = "service.marketdata.data_timeframes"
    with pytest.raises(AssertionError):
        _run_probe(_resolution_probe(broken, check_module=True), tmp_path)


def test_public_surface_is_curated() -> None:
    """The surface exports the market-data API, nothing else."""
    assert PUBLIC_SURFACE == CURATED_SURFACE


def test_type_checking_imports_match_curated_surface() -> None:
    """TYPE_CHECKING imports name exactly the curated exports, from their owners.

    Value: protects=the static typing surface from drifting from the
        runtime lazy surface (mypy only sees the TYPE_CHECKING block);
        fails_when=a TYPE_CHECKING import is added, dropped, or pointed
        at a different owner module than _LAZY_EXPORTS resolves;
        why_new=the curated-surface test reads __all__ at runtime, which
        never imports the TYPE_CHECKING block; seam=none (AST only);
        no_claim=runtime resolution (the fresh-process probes pin that).
    """
    tree = ast.parse(
        (BACKEND_DIR / "service" / "marketdata" / "__init__.py").read_text(
            encoding="utf-8"
        )
    )
    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Name)
            and node.test.id == "TYPE_CHECKING"
        ):
            for stmt in ast.walk(node):
                if isinstance(stmt, ast.ImportFrom) and stmt.module:
                    for alias in stmt.names:
                        imports[alias.asname or alias.name] = stmt.module
    owners = EXPECTED_OWNERS | EXPECTED_CONSTANT_OWNERS
    assert set(imports) == set(CURATED_SURFACE)
    assert imports == owners


def test_resolved_import_module_edge_cases() -> None:
    """Relative resolution returns None for bare and overflowing imports.

    Value: protects=_deep_marketdata_imports from crashing or misjudging
        imports that resolve to no dotted module; fails_when=the
        level-overflow guard or the bare ``from . import`` fallback is
        dropped; why_new=the synthetic relative cases covered only
        resolvable member imports; seam=none (synthetic AST);
        no_claim=dynamic import access (no production caller).
    """
    top_level = ast.parse("from . import name\n").body[0]
    assert isinstance(top_level, ast.ImportFrom)
    assert _resolved_import_module(top_level, BACKEND_DIR / "app.py") is None

    overflowing = ast.parse("from ....marketdata.data import Data\n").body[0]
    assert isinstance(overflowing, ast.ImportFrom)
    assert (
        _resolved_import_module(
            overflowing, BACKEND_DIR / "service" / "dca" / "synthetic.py"
        )
        is None
    )


def test_unknown_attribute_raises_attribute_error() -> None:
    """Names outside the curated surface fail like any missing attribute.

    Value: protects=service.marketdata raises AttributeError for names
        outside the curated surface, keeping hasattr() and introspection
        honest; fails_when=__getattr__ returns None, raises a
        non-AttributeError, or defaults unknown names to an import;
        seam=none (in-process attribute probe); no_claim=runtime
        import isolation (the fresh-process guards pin that separately).
    """
    with pytest.raises(AttributeError, match="has no attribute"):
        service.marketdata.MissingCuratedName


def _production_paths():
    """Yield production modules outside the marketdata context and tests."""
    for root in ("controller", "helper", "model", "signals"):
        yield from sorted((BACKEND_DIR / root).rglob("*.py"))
    yield from sorted(BACKEND_DIR.glob("*.py"))
    for path in sorted((BACKEND_DIR / "service").rglob("*.py")):
        # Exclude only the marketdata context itself, by repo-relative
        # path: matching "marketdata" anywhere in the absolute path
        # would silently skip every nested module when the checkout
        # sits under a directory named marketdata.
        if path.relative_to(BACKEND_DIR).parts[:2] != ("service", "marketdata"):
            yield path


def _resolved_import_module(node: ast.ImportFrom, path: Path) -> str | None:
    """Resolve an ``ImportFrom`` to its absolute dotted module name.

    Relative imports (``level > 0``) resolve against the importing
    file's package; absolute imports return ``node.module`` as written.
    Returns ``None`` for a bare ``from . import name`` with no module
    part.
    """
    if node.level == 0:
        return node.module
    package_parts = path.parent.relative_to(BACKEND_DIR).parts
    if node.level - 1 > len(package_parts):
        return None
    base = package_parts[: len(package_parts) - (node.level - 1)]
    if node.module:
        return ".".join((*base, *node.module.split(".")))
    return ".".join(base) or None


def _deep_marketdata_imports(path: Path, tree: ast.Module) -> list[str]:
    """List ``service.marketdata.<member>`` imports in one parsed file.

    The public surface itself (``service.marketdata``) is allowed; only
    member modules count, including importing a member by name from
    the package. Relative imports are resolved, so a
    ``from ..marketdata.data import ...`` from a sibling package is
    caught the same way as the absolute form.
    """
    offenders: list[str] = []
    relative = path.relative_to(BACKEND_DIR).as_posix()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = _resolved_import_module(node, path)
            if module and module.startswith("service.marketdata."):
                offenders.append(f"{relative}: from {module} import ...")
            elif module == "service.marketdata":
                # ``from service.marketdata import data`` imports a member
                # module by name; the public names themselves are allowed.
                for alias in node.names:
                    if alias.name in _MARKETDATA_MEMBERS:
                        offenders.append(
                            f"{relative}: from service.marketdata import {alias.name} ..."
                        )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("service.marketdata."):
                    offenders.append(f"{relative}: import {alias.name}")
    return offenders


def test_production_code_imports_marketdata_only_through_the_public_surface() -> None:
    """No cross-context caller may import a ``service.marketdata.<member>`` path.

    Value: protects=the Phase 5b public-surface boundary against a
        silent revert to deep imports (the static context guard
        resolves lazy surface imports to their owners, so a deep revert
        would pass it); fails_when=any production module outside
        service/marketdata imports a member module directly, absolutely
        or relatively; why_new=the flat-to-package move created the
        deep paths this test pins; seam=none (AST only); no_claim=
        runtime import behavior (the fresh-process probes pin that
        separately).
    """
    offenders: list[str] = []
    for path in _production_paths():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders.extend(_deep_marketdata_imports(path, tree))
    assert not offenders, (
        "production code must use the service.marketdata public surface: "
        + "; ".join(offenders)
    )


def test_deep_marketdata_imports_catches_relative_member_imports() -> None:
    """A relative member import from a sibling package must be flagged.

    Value: protects=the public-surface AST guard against a
        relative-import bypass (``from ..marketdata.data import ...``
        from ``service/dca/`` resolves to the same member path the
        absolute form is caught for); fails_when=
        _deep_marketdata_imports ignores ``ImportFrom`` level; why_new=
        the config guard shipped matching only the absolute prefix, so
        a relative deep import evaded it while the context guard still
        passed; seam=none (synthetic AST, no file on disk);
        no_claim=dynamic importlib/__import__ access (no production
        caller).
    """
    path = BACKEND_DIR / "service" / "dca" / "synthetic.py"
    offenders = _deep_marketdata_imports(
        path, ast.parse("from ..marketdata.data import Data\n")
    )
    assert offenders == [
        "service/dca/synthetic.py: from service.marketdata.data import ..."
    ]
    # The public surface itself, even relatively, is allowed.
    assert (
        _deep_marketdata_imports(path, ast.parse("from ..marketdata import Data\n"))
        == []
    )
    assert (
        _deep_marketdata_imports(
            path, ast.parse("from service.marketdata import Data\n")
        )
        == []
    )
    # Importing a member by name from the package itself is a deep import,
    # absolutely and relatively.
    assert _deep_marketdata_imports(
        path, ast.parse("from service.marketdata import data\n")
    ) == ["service/dca/synthetic.py: from service.marketdata import data ..."]
    assert _deep_marketdata_imports(
        path, ast.parse("from ..marketdata import indicators\n")
    ) == ["service/dca/synthetic.py: from service.marketdata import indicators ..."]
    # A bare package import is not a member import.
    assert (
        _deep_marketdata_imports(path, ast.parse("import service.marketdata\n")) == []
    )
    assert _deep_marketdata_imports(
        path, ast.parse("import service.marketdata.data\n")
    ) == ["service/dca/synthetic.py: import service.marketdata.data"]
