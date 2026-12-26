"""Structural guards for the service/marketdata/ package (Phase 5 prerequisite).

Value: protects=the lazy public surface of the marketdata context:
    importing service.marketdata must load none of its member modules,
    every curated name resolves to its owner's own object on first
    access, and names outside the curated surface fail like any missing
    attribute;
fails_when=service/marketdata/__init__.py regrows an eager first-party
    import, a curated name stops resolving or resolves to a different
    object than its owner exports, or the surface grows beyond the
    curated list without an update here;
why_new=the context guard pins the static import graph, but no test
    pinned the marketdata package surface, mirroring the dedicated
    guards for config, trading, and orders;
seam=none (subprocess import probe with the venv interpreter, mirroring
    test_trading_package_guards.py; identity checks in-process).
no_claim=runtime wiring, candle values, or economic results.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import service.marketdata
from service.marketdata import (
    LiveCandleReader,
)
from service.marketdata import __all__ as PUBLIC_SURFACE
from service.marketdata import (
    bind_live_candle_reader,
    get_live_candle_snapshot,
    unbind_live_candle_reader,
)
from service.marketdata.live_candles import LiveCandleReader as OwnerLiveCandleReader
from service.marketdata.live_candles import (
    bind_live_candle_reader as owner_bind_live_candle_reader,
)
from service.marketdata.live_candles import (
    get_live_candle_snapshot as owner_get_live_candle_snapshot,
)
from service.marketdata.live_candles import (
    unbind_live_candle_reader as owner_unbind_live_candle_reader,
)

BACKEND_DIR = Path(__file__).resolve().parents[1]

CURATED_SURFACE = [
    "LiveCandleReader",
    "bind_live_candle_reader",
    "get_live_candle_snapshot",
    "unbind_live_candle_reader",
]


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


# Value: protects=every curated marketdata export resolves through the
#     lazy surface to its owner module's own object, the surface is
#     exactly the curated list, and unknown names raise AttributeError;
#     fails_when=an export is dropped, re-exported from the wrong owner,
#     __all__ gains or loses a name, or __getattr__ stops rejecting
#     unknown names;
#     why_new=existing tests import bind/unbind/get through the surface
#     but never assert LiveCandleReader identity, __all__, or the
#     unknown-attribute branch;
#     seam=none (in-process surface access);
#     no_claim=runtime wiring or candle values.
def test_public_surface_resolves_to_owner_objects_and_is_curated() -> None:
    assert PUBLIC_SURFACE == CURATED_SURFACE
    assert LiveCandleReader is OwnerLiveCandleReader
    assert bind_live_candle_reader is owner_bind_live_candle_reader
    assert get_live_candle_snapshot is owner_get_live_candle_snapshot
    assert unbind_live_candle_reader is owner_unbind_live_candle_reader
    with pytest.raises(AttributeError, match="has no attribute"):
        service.marketdata.MissingCuratedName


# Value: protects=importing service.marketdata loads no member module
#     until a curated name is accessed;
#     fails_when=the package regrows an eager import of live_candles;
#     why_new=in-process imports are already loaded by the time any
#     test could observe sys.modules, so only a fresh interpreter pins
#     laziness;
#     seam=none (subprocess import probe);
#     no_claim=runtime wiring or candle values.
def test_importing_service_marketdata_loads_no_member_module(
    tmp_path: Path,
) -> None:
    stdout = _run_probe(
        "import sys\n"
        "import service.marketdata\n"
        "loaded = sorted(\n"
        "    name for name in sys.modules if name.startswith('service.marketdata.')\n"
        ")\n"
        "print(loaded)\n"
        "from service.marketdata import get_live_candle_snapshot\n"
        "print('service.marketdata.live_candles' in sys.modules)\n",
        tmp_path,
    )
    assert stdout == "[]\nTrue"
