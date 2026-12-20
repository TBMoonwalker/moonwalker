import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# The service loggers are created at module-import time, pointing at the
# anchored production log directory. Redirect that directory to a throwaway
# location before any service module is imported so the test suite never
# appends ERROR/Traceback records to the live logs.
#
# Resolve to a canonical path: tempfile.mkdtemp() can return a symlinked
# spelling (macOS /var -> /private/var). helper.logger canonicalizes its
# targets, so _close_temp_log_handlers' startswith() match on each handler's
# baseFilename only works when both sides are canonical.
_LOG_TMP = Path(tempfile.mkdtemp(prefix="moonwalker-test-logs-")).resolve()
os.environ["MOONWALKER_LOG_DIR"] = str(_LOG_TMP)

import helper.logger as _logger_module  # noqa: E402

_logger_module.LOG_DIR = _LOG_TMP


def _close_temp_log_handlers(log_dir: Path) -> None:
    """Close file handlers that write under ``log_dir``.

    Service loggers were created at import time with handlers anchored to the
    redirected log directory. Their ``FileHandler`` objects keep the files open,
    which blocks removal on Windows, so they must be closed before the directory
    is deleted.
    """
    for logger in logging.Logger.manager.loggerDict.values():
        if not isinstance(logger, logging.Logger):
            continue
        for handler in list(logger.handlers):
            base = getattr(handler, "baseFilename", None)
            if isinstance(base, str) and str(Path(base).resolve()).startswith(
                str(log_dir)
            ):
                handler.close()
                logger.removeHandler(handler)


@pytest.fixture(scope="session", autouse=True)
def _clean_up_temp_log_dir():
    """Discard the throwaway log directory after the test session.

    Every pytest run creates its own ``moonwalker-test-logs-*`` directory; remove
    it on teardown so a long-running workstation does not accumulate temp dirs.
    """
    yield
    _close_temp_log_handlers(_LOG_TMP)
    shutil.rmtree(_LOG_TMP, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolate_lifecycle_mutation_locks():
    """Give every test fresh per-symbol mutation locks.

    The coordinator caches process-wide asyncio.Locks, and a contended
    acquisition binds a lock to the acquiring test's event loop. Tests that
    stage lock contention (queued buys, a deny landing during the lock wait)
    would otherwise inherit a lock bound to a previous test's dead loop and
    fail with a cross-loop RuntimeError.
    """
    from service.orders.contracts.lifecycle_mutation import (
        lifecycle_mutation_coordinator,
    )

    lifecycle_mutation_coordinator._locks.clear()
    yield
    lifecycle_mutation_coordinator._locks.clear()


@pytest.fixture
def classic_lifecycle_route(monkeypatch):
    """Supply DCA ownership for unit tests that already fake trade persistence.

    Opt in explicitly; real-database order and routing tests must use the actual
    ownership query, including its fail-closed behavior.
    """
    from service.orders.contracts.lifecycle_routing import (
        LifecycleRoute,
        LifecycleRoutingDecision,
    )

    async def load_classic_route(_symbol):
        return LifecycleRoutingDecision(LifecycleRoute.CLASSIC_DCA, "classic_dca")

    monkeypatch.setattr(
        "service.orders.contracts.order_routing.load_lifecycle_route",
        load_classic_route,
    )
    monkeypatch.setattr("service.dca.engine.load_lifecycle_route", load_classic_route)
