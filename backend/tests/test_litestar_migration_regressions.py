"""Regression tests for Litestar migration edge cases."""

import json
import time
import warnings
from pathlib import Path
from typing import Any

import pytest
from controller import backtest as backtest_controller
from controller import config as config_controller
from controller import frontend as frontend_controller
from controller import monitoring as monitoring_controller
from controller import orders as orders_controller
from controller import statistics as statistics_controller
from controller import strategies as strategies_controller
from controller import trades as trades_controller
from litestar import Litestar
from litestar.exceptions import LitestarDeprecationWarning
from litestar.testing import TestClient
from service.log_viewer import LogReadResult
from service.order_mutation_result import (
    OrderMutationResult,
    OrderMutationStatus,
)


class _DummyConfigService:
    """Minimal config service stub for controller tests."""

    def __init__(self) -> None:
        self.last_batch: dict[str, Any] | None = None
        self.last_single: tuple[str, Any] | None = None
        self._cache: dict[str, Any] = {"signal": "asap"}

    async def batch_set(
        self, payload: dict[str, Any], *, expected_revision: int | None = None
    ) -> bool:
        self.last_batch = payload
        for key, value in payload.items():
            self._cache[key] = value.get("value") if isinstance(value, dict) else value
        return True

    async def set(self, key: str, value: Any) -> bool:
        self.last_single = (key, value)
        self._cache[key] = value.get("value") if isinstance(value, dict) else value
        return True

    def get(self, key: str, default: Any | None = None) -> Any | None:
        return self._cache.get(key, default)

    def snapshot(self) -> dict[str, Any]:
        return dict(self._cache)

    def raw_snapshot(self) -> dict[str, Any]:
        return dict(self._cache)


class _DummyOpenTradesCount:
    """OpenTrades stub exposing count() through all()."""

    count_value = 0

    @classmethod
    def all(cls) -> "_DummyOpenTradesCount":
        return cls()

    async def count(self) -> int:
        return self.count_value


def test_frontend_routes_serve_index_and_assets(tmp_path: Path, monkeypatch) -> None:
    """Ensure SPA routes serve compiled assets rather than index fallback."""
    static_dir = tmp_path / "static"
    template_dir = tmp_path / "templates"
    assets_dir = static_dir / "assets"
    assets_dir.mkdir(parents=True)
    template_dir.mkdir(parents=True)

    (template_dir / "index.html").write_text(
        (
            "<!doctype html><html><body>"
            "<script src='/assets/app-abc12345.js'></script>"
            "</body></html>"
        ),
        encoding="utf-8",
    )
    (assets_dir / "app-abc12345.js").write_text("console.log('ok');", encoding="utf-8")

    monkeypatch.setattr(frontend_controller, "STATIC_DIR", static_dir)
    monkeypatch.setattr(frontend_controller, "TEMPLATE_DIR", template_dir)

    app = Litestar(
        route_handlers=[
            frontend_controller.serve_static,
            frontend_controller.serve_vue,
            frontend_controller.serve_root,
        ]
    )
    with TestClient(app=app) as client:
        index_response = client.get("/")
        assert index_response.status_code == 200
        assert "/assets/app-abc12345.js" in index_response.text
        assert "text/html" in index_response.headers.get("content-type", "")
        assert index_response.headers.get("cache-control") == "no-cache"

        asset_response = client.get("/assets/app-abc12345.js")
        assert asset_response.status_code == 200
        assert "console.log('ok');" in asset_response.text
        assert "html" not in asset_response.text.lower()
        assert "javascript" in asset_response.headers.get("content-type", "")
        assert (
            asset_response.headers.get("cache-control")
            == "public, max-age=31536000, immutable"
        )


def test_statistics_http_endpoints_return_native_json(monkeypatch) -> None:
    """HTTP statistics endpoints should return native JSON values."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    async def _fake_profits_overall(*args: Any, **kwargs: Any) -> dict[str, float]:
        return {"2026-03-01": 1.23}

    async def _fake_profit_timeline(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"timestamp": "2026-03-01 12:00:00", "profit_overall": 1.23}]

    monkeypatch.setattr(
        statistics_controller,
        "has_unverified_manual_stop_profit",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        statistics_controller.model.UpnlHistory,
        "filter",
        lambda **_kwargs: SimpleNamespace(exists=AsyncMock(return_value=False)),
    )

    monkeypatch.setattr(
        statistics_controller.statistic, "get_profits_overall", _fake_profits_overall
    )
    monkeypatch.setattr(
        statistics_controller.statistic,
        "get_profit_overall_timeline",
        _fake_profit_timeline,
    )

    app = Litestar(
        route_handlers=[
            statistics_controller.profit_statistics,
            statistics_controller.profit_overall_timeline,
        ]
    )
    with TestClient(app=app) as client:
        profits_response = client.get("/statistic/profit/1700000000/daily")
        assert profits_response.status_code == 200
        assert profits_response.json() == {"2026-03-01": 1.23}

        timeline_response = client.get("/statistic/profit-overall/timeline")
        assert timeline_response.status_code == 200
        assert timeline_response.json() == [
            {"timestamp": "2026-03-01 12:00:00", "profit_overall": 1.23}
        ]


def test_monitoring_logs_endpoint_returns_source_metadata(monkeypatch) -> None:
    """Monitoring log metadata endpoint should return native JSON."""

    monkeypatch.setattr(
        monitoring_controller.log_viewer_service,
        "list_sources",
        lambda: [
            {"source": "watcher", "label": "Watcher", "available": True},
            {"source": "signal", "label": "Signal", "available": False},
        ],
    )

    app = Litestar(route_handlers=[monitoring_controller.get_monitoring_log_sources])
    with TestClient(app=app) as client:
        response = client.get("/monitoring/logs")

    assert response.status_code == 200
    assert response.json() == {
        "sources": [
            {"source": "watcher", "label": "Watcher", "available": True},
            {"source": "signal", "label": "Signal", "available": False},
        ]
    }


def test_monitoring_logs_endpoint_returns_log_batches(monkeypatch) -> None:
    """Monitoring log batch endpoint should pass through the log payload."""

    monkeypatch.setattr(
        monitoring_controller.log_viewer_service,
        "read_source",
        lambda source, cursor, before, limit: LogReadResult(
            source=source,
            label="Watcher",
            available=True,
            lines=["2026-03-19 - INFO - watcher : started"],
            cursor=128,
            oldest_cursor=64,
            has_more_before=True,
            rotated=False,
        ),
    )

    app = Litestar(route_handlers=[monitoring_controller.get_monitoring_log_source])
    with TestClient(app=app) as client:
        response = client.get("/monitoring/logs/watcher?cursor=64&limit=100")

    assert response.status_code == 200
    assert response.json() == {
        "source": "watcher",
        "label": "Watcher",
        "available": True,
        "lines": ["2026-03-19 - INFO - watcher : started"],
        "cursor": 128,
        "oldest_cursor": 64,
        "has_more_before": True,
        "rotated": False,
    }


def test_monitoring_logs_endpoint_rejects_unknown_source(monkeypatch) -> None:
    """Unknown log sources should return 404."""

    def _raise_unknown(*_args: Any, **_kwargs: Any) -> LogReadResult:
        raise ValueError("Unknown log source: missing")

    monkeypatch.setattr(
        monitoring_controller.log_viewer_service,
        "read_source",
        _raise_unknown,
    )

    app = Litestar(route_handlers=[monitoring_controller.get_monitoring_log_source])
    with TestClient(app=app) as client:
        response = client.get("/monitoring/logs/missing")

    assert response.status_code == 404
    assert response.json() == {"error": "Unknown log source: missing"}


def test_monitoring_logs_download_endpoint_returns_attachment(
    monkeypatch, tmp_path: Path
) -> None:
    """Monitoring log downloads should use an attachment response."""

    download_path = tmp_path / "watcher.log"
    download_path.write_text(
        "2026-03-19 - INFO - watcher : started\n",
        encoding="utf-8",
    )

    class _Source:
        source = "watcher"

    monkeypatch.setattr(
        monitoring_controller.log_viewer_service,
        "get_download_path",
        lambda source: (_Source(), download_path),
    )

    app = Litestar(
        route_handlers=[monitoring_controller.download_monitoring_log_source]
    )
    with TestClient(app=app) as client:
        response = client.get("/monitoring/logs/watcher/download")

    assert response.status_code == 200
    assert response.text == "2026-03-19 - INFO - watcher : started\n"
    assert response.headers["content-type"].startswith("text/plain")
    assert (
        response.headers["content-disposition"]
        == 'attachment; filename="moonwalker-watcher.log"'
    )


def test_monitoring_logs_download_endpoint_returns_404_for_missing_file(
    monkeypatch,
) -> None:
    """Missing current log files should return 404 on download."""

    def _raise_missing(*_args: Any, **_kwargs: Any) -> tuple[Any, Any]:
        raise FileNotFoundError("Log source file does not exist: watcher")

    monkeypatch.setattr(
        monitoring_controller.log_viewer_service,
        "get_download_path",
        _raise_missing,
    )

    app = Litestar(
        route_handlers=[monitoring_controller.download_monitoring_log_source]
    )
    with TestClient(app=app) as client:
        response = client.get("/monitoring/logs/watcher/download")

    assert response.status_code == 404
    assert response.json() == {"error": "Log source file does not exist: watcher"}


def test_config_multiple_accepts_2xx_contract(monkeypatch) -> None:
    """Ensure config batch endpoint uses a successful 2xx response."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    payload = {"timezone": {"value": "Europe/London", "type": "str"}}
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple",
            json=payload,
            headers={"X-Moonwalker-Config-Revision": "0"},
        )

    assert 200 <= response.status_code < 300
    assert response.status_code == 201
    assert response.json() == {"message": "Config updated", "config_revision": 1}
    assert service.last_batch == payload


def test_config_multiple_rejects_revisionless_client(monkeypatch) -> None:
    """An older client cannot silently overwrite a newer configuration."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )
    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple", json={"timezone": {"value": "UTC", "type": "str"}}
        )
    assert response.status_code == 409
    assert "revision" in response.json()["message"].lower()
    assert service.last_batch is None


@pytest.mark.parametrize("revision", ["-1", "1.0", "9" * 19])
def test_config_multiple_rejects_invalid_revisions(monkeypatch, revision) -> None:
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )
    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple",
            json={"timezone": {"value": "UTC", "type": "str"}},
            headers={"X-Moonwalker-Config-Revision": revision},
        )
    assert response.status_code == 409
    assert service.last_batch is None


def test_config_multiple_reports_a_stale_revision(monkeypatch) -> None:
    service = _DummyConfigService()

    async def stale(*args: Any, **kwargs: Any) -> bool:
        raise ValueError("Configuration changed since this form was loaded.")

    monkeypatch.setattr(service, "batch_set", stale)

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )
    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple",
            json={"timezone": {"value": "UTC", "type": "str"}},
            headers={"X-Moonwalker-Config-Revision": "1"},
        )
    assert response.status_code == 409
    assert "changed" in response.json()["message"].lower()


def test_config_multiple_rejects_unfunded_recovery_target_policy(
    monkeypatch,
) -> None:
    """Recovery-target saves must not persist a policy that can never buy."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config,
        "instance",
        classmethod(_fake_instance),
    )

    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    payload = {
        "dynamic_so_sizing_mode": {
            "value": "recovery_target",
            "type": "str",
        },
        "ss": {"value": 1.6, "type": "float"},
        "dynamic_so_max_deal_quote": {"value": 0, "type": "float"},
    }
    with TestClient(app=app) as client:
        response = client.post("/config/multiple", json=payload)

    assert response.status_code == 409
    assert response.json()["error"] == (
        "Recovery-target DCA requires a positive max deal quote."
    )
    assert service.last_batch is None


def test_config_single_accepts_success_contract(monkeypatch) -> None:
    """Ensure single-key config updates keep the established success contract."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.update_config_key])
    payload = {"value": {"value": "binance", "type": "str"}}
    with TestClient(app=app) as client:
        response = client.put(
            "/config/single/exchange",
            json=payload,
            headers={"X-Moonwalker-Config-Revision": "0"},
        )

    assert response.status_code == 200
    assert response.json() == {
        "message": "Config 'exchange' updated",
        "value": payload["value"],
        "config_revision": 1,
    }
    assert service.last_batch == {"exchange": payload["value"]}


def test_config_multiple_rejects_generic_live_activation(monkeypatch) -> None:
    """Generic config batch saves must not switch the instance live."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    payload = {"dry_run": {"value": False, "type": "bool"}}
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple",
            json=payload,
            headers={"X-Moonwalker-Config-Revision": "0"},
        )

    assert response.status_code == 409
    assert "live activation" in response.json().get("error", "").lower()
    assert service.last_batch is None


def test_config_multiple_allows_generic_save_when_live_trading_is_active(
    monkeypatch,
) -> None:
    """Generic saves should work after live activation is already active."""
    service = _DummyConfigService()
    service._cache.update({"dry_run": False, "monitoring_enabled": False})

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    payload = {
        "dry_run": {"value": False, "type": "bool"},
        "monitoring_enabled": {"value": True, "type": "bool"},
    }
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple",
            json=payload,
            headers={"X-Moonwalker-Config-Revision": "0"},
        )

    assert response.status_code == 201
    assert response.json() == {"message": "Config updated", "config_revision": 1}
    assert service.last_batch == payload


def test_config_multiple_blocks_switch_to_csv_signal_when_open_trades_exist(
    monkeypatch,
) -> None:
    """Switching to csv_signal must be blocked while open trades exist."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )
    _DummyOpenTradesCount.count_value = 2
    monkeypatch.setattr(config_controller, "OpenTrades", _DummyOpenTradesCount)

    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    payload = {"signal": {"value": "csv_signal", "type": "str"}}
    with TestClient(app=app) as client:
        response = client.post("/config/multiple", json=payload)

    assert response.status_code == 409
    assert "csv_signal" in response.json().get("error", "")
    assert service.last_batch is None


def test_config_single_blocks_switch_to_csv_signal_when_open_trades_exist(
    monkeypatch,
) -> None:
    """Single-key signal update must also block csv_signal switch."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )
    _DummyOpenTradesCount.count_value = 1
    monkeypatch.setattr(config_controller, "OpenTrades", _DummyOpenTradesCount)

    app = Litestar(route_handlers=[config_controller.update_config_key])
    payload = {"value": {"value": "csv_signal", "type": "str"}}
    with TestClient(app=app) as client:
        response = client.put("/config/single/signal", json=payload)

    assert response.status_code == 409
    assert "open trades" in response.json().get("error", "").lower()
    assert service.last_batch is None


def test_config_multiple_rejects_recovery_target_without_positive_step_scale(
    monkeypatch,
) -> None:
    """Recovery-target updates must carry a positive safety-order step scale."""
    service = _DummyConfigService()
    service._cache["dynamic_so_sizing_mode"] = "recovery_target"

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    payload = {"ss": {"value": 0, "type": "int"}}
    with TestClient(app=app) as client:
        response = client.post("/config/multiple", json=payload)

    assert response.status_code == 409
    assert "positive safety-order step scale" in response.json().get("error", "")
    assert service.last_batch is None


def test_config_multiple_rejects_recovery_target_drift_when_max_below_min(
    monkeypatch,
) -> None:
    """Recovery-target drift bounds must keep max >= min."""
    service = _DummyConfigService()
    service._cache["dynamic_so_sizing_mode"] = "recovery_target"
    service._cache["ss"] = 1.5

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    payload = {
        "dynamic_so_max_deal_quote": {"value": 10, "type": "int"},
        "dynamic_so_execution_drift_min_pct": {"value": 0.5, "type": "float"},
        "dynamic_so_execution_drift_max_pct": {"value": 0.2, "type": "float"},
    }
    with TestClient(app=app) as client:
        response = client.post("/config/multiple", json=payload)

    assert response.status_code == 409
    assert "greater than or equal" in response.json().get("error", "")
    assert service.last_batch is None


def test_config_single_rejects_generic_live_activation(monkeypatch) -> None:
    """Single-key config saves must not switch the instance live."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.update_config_key])
    payload = {"value": {"value": False, "type": "bool"}}
    with TestClient(app=app) as client:
        response = client.put("/config/single/dry_run", json=payload)

    assert response.status_code == 409
    assert "live activation" in response.json().get("error", "").lower()
    assert service.last_single is None


@pytest.mark.parametrize(
    (
        "route_handler",
        "method_name",
        "path",
        "payload",
        "open_trade_count",
        "expected_message",
    ),
    [
        (
            config_controller.update_config_key,
            "put",
            "/config/single/dry_run",
            {"value": {"value": False, "type": "bool"}},
            None,
            config_controller.LIVE_ACTIVATION_DENIED_MESSAGE,
        ),
        (
            config_controller.update_multiple_config_keys,
            "post",
            "/config/multiple",
            {"dry_run": {"value": False, "type": "bool"}},
            None,
            config_controller.LIVE_ACTIVATION_DENIED_MESSAGE,
        ),
        (
            config_controller.update_config_key,
            "put",
            "/config/single/signal",
            {"value": {"value": "csv_signal", "type": "str"}},
            1,
            (
                "Cannot switch signal plugin to 'csv_signal' while open trades exist. "
                "Close all open trades first."
            ),
        ),
        (
            config_controller.update_multiple_config_keys,
            "post",
            "/config/multiple",
            {"signal": {"value": "csv_signal", "type": "str"}},
            2,
            (
                "Cannot switch signal plugin to 'csv_signal' while open trades exist. "
                "Close all open trades first."
            ),
        ),
    ],
)
def test_config_update_routes_share_conflict_response_shape(
    monkeypatch,
    route_handler,
    method_name: str,
    path: str,
    payload: dict[str, Any],
    open_trade_count: int | None,
    expected_message: str,
) -> None:
    """Single and batch config updates should share the same conflict contract."""
    service = _DummyConfigService()

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )
    if open_trade_count is not None:
        _DummyOpenTradesCount.count_value = open_trade_count
        monkeypatch.setattr(config_controller, "OpenTrades", _DummyOpenTradesCount)

    app = Litestar(route_handlers=[route_handler])
    with TestClient(app=app) as client:
        response = getattr(client, method_name)(path, json=payload)

    assert response.status_code == 409
    assert response.json() == {
        "error": expected_message,
        "message": expected_message,
    }


def test_live_activation_endpoint_blocks_when_setup_is_incomplete(monkeypatch) -> None:
    """Dedicated live activation must enforce readiness checks."""
    service = _DummyConfigService()
    service._cache.update(
        {
            "dry_run": True,
            "signal": "asap",
            "exchange": "binance",
            "timeframe": "1h",
            "currency": "USDT",
        }
    )

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.activate_live_trading])
    with TestClient(app=app) as client:
        response = client.post("/config/live/activate", json={"confirm": True})

    assert response.status_code == 409
    payload = response.json()
    assert payload["error"] == "Live activation blocked until setup is complete."
    assert any(blocker["key"] == "key" for blocker in payload["blockers"])
    assert service.last_single is None


@pytest.mark.parametrize(
    ("route_handler", "path", "field", "payload"),
    [
        (
            config_controller.activate_live_trading,
            "/config/live/activate",
            "confirm",
            {"confirm": "false"},
        ),
        (
            config_controller.pause_trading,
            "/config/trading/pause",
            "confirm",
            {"confirm": 1},
        ),
        (
            config_controller.resume_trading,
            "/config/trading/resume",
            "confirm",
            {"confirm": "true"},
        ),
        (
            config_controller.restore_backup,
            "/config/backup/restore",
            "restore_trade_data",
            {"backup": {}, "restore_trade_data": 1, "confirm": True},
        ),
    ],
)
def test_operational_config_routes_reject_coerced_booleans(
    route_handler: Any,
    path: str,
    field: str,
    payload: dict[str, Any],
) -> None:
    """Operational mutations must accept JSON booleans only."""
    app = Litestar(route_handlers=[route_handler])
    with TestClient(app=app) as client:
        response = client.post(path, json=payload)

    message = f"Field '{field}' must be a JSON boolean."
    assert response.status_code == 400
    assert response.json() == {"error": message, "message": message}


@pytest.mark.parametrize(
    ("route_handler", "path", "payload"),
    [
        (
            config_controller.activate_live_trading,
            "/config/live/activate",
            {"confirm": True, "unexpected": "value"},
        ),
        (
            config_controller.pause_trading,
            "/config/trading/pause",
            {"confirm": True, "unexpected": "value"},
        ),
        (
            config_controller.resume_trading,
            "/config/trading/resume",
            {"confirm": True, "unexpected": "value"},
        ),
        (
            config_controller.restore_backup,
            "/config/backup/restore",
            {
                "backup": {},
                "restore_trade_data": False,
                "confirm": True,
                "unexpected": "value",
            },
        ),
    ],
)
def test_operational_config_routes_reject_unknown_fields(
    route_handler: Any,
    path: str,
    payload: dict[str, Any],
) -> None:
    """Operational mutation DTOs must reject unrecognized input."""
    app = Litestar(route_handlers=[route_handler])
    with TestClient(app=app) as client:
        response = client.post(path, json=payload)

    assert response.status_code == 400
    assert response.json()["detail"] == f"Validation failed for POST {path}"
    assert response.json()["extra"] == [
        {
            "message": "Object contains unknown field `unexpected`",
            "key": "data",
            "source": "body",
        }
    ]


def test_backup_restore_requires_explicit_confirmation() -> None:
    """Destructive restore must stop before parsing or replacing backup data."""
    app = Litestar(route_handlers=[config_controller.restore_backup])
    with TestClient(app=app) as client:
        response = client.post(
            "/config/backup/restore",
            json={"backup": {}, "restore_trade_data": False, "confirm": False},
        )

    assert response.status_code == 400
    assert response.json() == {
        "error": "This action requires an explicit confirm flag.",
        "message": "This action requires an explicit confirm flag.",
    }


def test_live_activation_endpoint_blocks_missing_global_max_fund(monkeypatch) -> None:
    """Dedicated live activation must require a positive global max fund."""
    service = _DummyConfigService()
    service._cache.update(
        {
            "dry_run": True,
            "timezone": "Europe/Vienna",
            "signal": "asap",
            "exchange": "binance",
            "timeframe": "1h",
            "key": "api-key",
            "secret": "api-secret",
            "currency": "USDT",
            "max_bots": 2,
            "bo": 20,
            "tp": 1.5,
            "capital_max_fund": 0,
            "history_lookback_time": "180d",
            "symbol_list": "BTC/USDT",
        }
    )

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.activate_live_trading])
    with TestClient(app=app) as client:
        response = client.post("/config/live/activate", json={"confirm": True})

    assert response.status_code == 409
    payload = response.json()
    assert payload["error"] == "Live activation blocked until setup is complete."
    assert {
        "key": "capital_max_fund",
        "message": "Set a positive global max fund.",
    } in payload["blockers"]
    assert service.last_single is None


def test_live_activation_blocks_unbounded_recovery_target_policy() -> None:
    """Recovery target mode must fail closed without positive deal controls."""
    blockers = config_controller._find_live_activation_blockers(
        {
            "dry_run": True,
            "timezone": "Europe/Vienna",
            "signal": "asap",
            "exchange": "binance",
            "timeframe": "1h",
            "key": "api-key",
            "secret": "api-secret",
            "currency": "USDC",
            "max_bots": 2,
            "bo": 12,
            "tp": 0.75,
            "capital_max_fund": 1_000,
            "history_lookback_time": "180d",
            "symbol_list": "0G/USDC",
            "dca": True,
            "trade_mode": "dynamic_dca",
            "mstc": 5,
            "sos": 5,
            "ss": 0,
            "dynamic_so_sizing_mode": "recovery_target",
            "dynamic_so_max_deal_quote": 0,
        }
    )

    assert {
        "key": "ss",
        "message": "Set a positive recovery SO spacing scale.",
    } in blockers
    assert {
        "key": "dynamic_so_max_deal_quote",
        "message": "Set a positive recovery-mode max deal quote.",
    } in blockers


def test_live_activation_reports_malformed_signal_settings() -> None:
    """Malformed persisted settings must be an explicit readiness blocker."""
    blockers = config_controller._find_live_activation_blockers(
        {
            "signal": "sym_signals",
            "signal_settings": "{'api_key': 'legacy'}",
        }
    )

    assert {
        "key": "signal_settings",
        "message": "signal_settings must contain valid JSON.",
    } in blockers


def test_live_activation_requires_websocket_signal_url() -> None:
    """Backend readiness must match the WebSocket signal form requirements."""
    blockers = config_controller._find_live_activation_blockers(
        {
            "signal": "websocket_signal",
            "signal_settings": "{}",
        }
    )

    assert {
        "key": "signal_settings.websocket_url",
        "message": "Add the WebSocket stream URL.",
    } in blockers


def test_live_activation_endpoint_switches_dry_run_off(monkeypatch) -> None:
    """Dedicated live activation should persist dry_run=false when ready."""
    service = _DummyConfigService()
    service._cache.update(
        {
            "dry_run": True,
            "timezone": "Europe/Vienna",
            "signal": "asap",
            "exchange": "binance",
            "timeframe": "1h",
            "key": "api-key",
            "secret": "api-secret",
            "currency": "USDT",
            "max_bots": 2,
            "bo": 20,
            "tp": 1.5,
            "capital_max_fund": 250,
            "history_lookback_time": "180d",
            "symbol_list": "BTC/USDT",
        }
    )

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    monkeypatch.setattr(
        config_controller.Config, "instance", classmethod(_fake_instance)
    )

    app = Litestar(route_handlers=[config_controller.activate_live_trading])
    with TestClient(app=app) as client:
        response = client.post("/config/live/activate", json={"confirm": True})

    assert response.status_code == 201
    assert response.json() == {
        "message": "Live trading activated.",
        "already_live": False,
    }
    assert service.last_single == (
        "dry_run",
        {"value": False, "type": "bool"},
    )


def test_config_single_invalid_json_returns_validation_error() -> None:
    """Invalid JSON for single-key config update should return the legacy error."""
    app = Litestar(route_handlers=[config_controller.update_config_key])
    with TestClient(app=app) as client:
        response = client.put(
            "/config/single/signal",
            content="{invalid",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    assert response.json() == {"error": "Payload must be a JSON object"}


def test_config_multiple_invalid_json_returns_validation_error() -> None:
    """Invalid JSON for batch config update should return the legacy error."""
    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple",
            content="{invalid",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    assert response.json() == {"error": "'data' must be a JSON object"}


def test_config_single_rejects_legacy_stringified_update_payload() -> None:
    """Single-key config updates should reject legacy string payloads."""
    app = Litestar(route_handlers=[config_controller.update_config_key])
    with TestClient(app=app) as client:
        response = client.put(
            "/config/single/signal",
            json={"value": '{"value":"csv_signal","type":"str"}'},
        )

    assert response.status_code == 400
    assert response.json() == {
        "error": "Config value must be an object with 'value' and 'type'."
    }


def test_config_multiple_rejects_legacy_stringified_update_payloads() -> None:
    """Batch config updates should reject legacy string payloads."""
    app = Litestar(route_handlers=[config_controller.update_multiple_config_keys])
    with TestClient(app=app) as client:
        response = client.post(
            "/config/multiple",
            json={"dry_run": '{"value": false, "type": "bool"}'},
        )

    assert response.status_code == 400
    assert response.json() == {
        "error": (
            "Config updates must be objects with 'value' and 'type'. "
            "Invalid keys: dry_run"
        )
    }


def test_trades_websocket_disconnect_is_not_logged_as_error(monkeypatch) -> None:
    """Expected WebSocket disconnect should not trigger error logging."""
    errors: list[tuple[Any, ...]] = []

    async def _fake_open_trades() -> list[dict[str, Any]]:
        return [{"id": 1}]

    monkeypatch.setattr(trades_controller, "_get_open_trades_cached", _fake_open_trades)
    monkeypatch.setattr(
        trades_controller.logging, "error", lambda *args, **kwargs: errors.append(args)
    )

    app = Litestar(route_handlers=[trades_controller.open_trades])
    with TestClient(app=app) as client:
        with client.websocket_connect("/trades/open") as socket:
            payload = json.loads(socket.receive_text())
            assert payload == [{"id": 1}]

    # Give server side a short window to process close callback paths.
    time.sleep(0.05)

    assert errors == []


def test_recovery_websocket_routes_use_fresh_producers(monkeypatch) -> None:
    """Recovery query parameters select fresh producers on the real routes."""
    from unittest.mock import AsyncMock

    open_producer = AsyncMock(return_value='[{"symbol":"fresh"}]')
    profit_producer = AsyncMock(return_value='{"funds_available":123}')
    monkeypatch.setattr(
        trades_controller._open_trades_fanout, "_fresh_producer", open_producer
    )
    monkeypatch.setattr(
        statistics_controller._profit_fanout, "_fresh_producer", profit_producer
    )
    app = Litestar(
        route_handlers=[trades_controller.open_trades, statistics_controller.profit]
    )
    with TestClient(app=app) as client:
        with client.websocket_connect("/trades/open?recovery=true") as socket:
            assert json.loads(socket.receive_text()) == [{"symbol": "fresh"}]
        with client.websocket_connect("/statistic/profit?recovery=true") as socket:
            assert json.loads(socket.receive_text()) == {"funds_available": 123}
    assert open_producer.await_count >= 1
    assert profit_producer.await_count >= 1


def test_closed_trades_websocket_disconnect_is_not_logged_as_error(
    monkeypatch,
) -> None:
    """Expected closed-trades WebSocket disconnect should not log errors."""
    errors: list[tuple[Any, ...]] = []

    async def _fake_closed_trades() -> list[dict[str, Any]]:
        return [{"id": 2}]

    monkeypatch.setattr(
        trades_controller, "_get_closed_trades_cached", _fake_closed_trades
    )
    monkeypatch.setattr(
        trades_controller.logging, "error", lambda *args, **kwargs: errors.append(args)
    )

    app = Litestar(route_handlers=[trades_controller.closed_trades])
    with TestClient(app=app) as client:
        with client.websocket_connect("/trades/closed") as socket:
            payload = json.loads(socket.receive_text())
            assert payload == [{"id": 2}]

    time.sleep(0.05)

    assert errors == []


def test_statistics_websocket_disconnect_is_not_logged_as_error(monkeypatch) -> None:
    """Expected WebSocket disconnect should not trigger error logging."""
    errors: list[tuple[Any, ...]] = []

    async def _fake_profit() -> dict[str, Any]:
        return {"upnl": 1.0}

    monkeypatch.setattr(statistics_controller, "_get_profit_cached", _fake_profit)
    monkeypatch.setattr(
        statistics_controller.logging,
        "error",
        lambda *args, **kwargs: errors.append(args),
    )

    app = Litestar(route_handlers=[statistics_controller.profit])
    with TestClient(app=app) as client:
        with client.websocket_connect("/statistic/profit") as socket:
            payload = json.loads(socket.receive_text())
            assert payload == {"upnl": 1.0}

    # Give server side a short window to process close callback paths.
    time.sleep(0.05)

    assert errors == []


def test_manual_buy_invalid_json_returns_validation_error() -> None:
    """Invalid JSON for manual buy should return the legacy validation payload."""
    app = Litestar(route_handlers=[orders_controller.add_manual_buy])
    with TestClient(app=app) as client:
        response = client.post(
            "/orders/buy/manual",
            content="{invalid",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    assert response.json() == {
        "result": "",
        "error": "Payload must be a JSON object",
    }


def test_order_mutations_require_post(monkeypatch) -> None:
    """Sell, buy, and stop endpoints must reject GET and accept POST."""
    service = _DummyConfigService()
    captured_calls: list[tuple[str, tuple[Any, ...]]] = []
    captured_operation_ids: list[str | None] = []

    async def _fake_instance(cls: type[Any]) -> _DummyConfigService:  # noqa: ANN001
        return service

    def _result(symbol: str, action: str) -> OrderMutationResult:
        return OrderMutationResult(
            operation_id=f"{action}-1",
            symbol=symbol,
            action=action,
            status=OrderMutationStatus.APPLIED,
            reason_code="mutation_applied",
            user_message="Applied.",
        )

    async def _fake_sell(
        symbol: str,
        _config: Any,
        *,
        operation_id: str | None = None,
    ) -> OrderMutationResult:
        captured_calls.append(("sell", (symbol,)))
        captured_operation_ids.append(operation_id)
        return _result(symbol, "manual_sell")

    async def _fake_buy(
        symbol: str,
        ordersize: str,
        _config: Any,
        *,
        operation_id: str | None = None,
        order_type: str = "market",
        limit_price: float | None = None,
    ) -> OrderMutationResult:
        captured_calls.append(("buy", (symbol, ordersize)))
        captured_operation_ids.append(operation_id)
        return _result(symbol, "manual_buy")

    async def _fake_stop(symbol: str, _config: Any) -> OrderMutationResult:
        captured_calls.append(("stop", (symbol,)))
        return _result(symbol, "manual_stop")

    monkeypatch.setattr(
        orders_controller.Config, "instance", classmethod(_fake_instance)
    )
    monkeypatch.setattr(
        orders_controller.order_lifecycle,
        "receive_sell_signal_result",
        _fake_sell,
    )
    monkeypatch.setattr(
        orders_controller.order_lifecycle,
        "receive_buy_signal_result",
        _fake_buy,
    )
    monkeypatch.setattr(
        orders_controller.order_lifecycle,
        "receive_stop_signal_result",
        _fake_stop,
    )

    app = Litestar(
        route_handlers=[
            orders_controller.sell_order,
            orders_controller.buy_order,
            orders_controller.stop_order,
        ]
    )

    with TestClient(app=app) as client:
        assert client.get("/orders/sell/btc-usdt").status_code == 405
        assert client.get("/orders/buy/btc-usdt/10").status_code == 405
        assert client.get("/orders/stop/btc-usdt").status_code == 405

        sell_response = client.post(
            "/orders/sell/btc-usdt",
            headers={"X-Moonwalker-Operation-Id": "manual_sell-client-1"},
        )
        buy_response = client.post(
            "/orders/buy/btc-usdt/10",
            headers={"X-Moonwalker-Operation-Id": "manual_buy-client-1"},
        )
        stop_response = client.post("/orders/stop/btc-usdt")
        invalid_response = client.post(
            "/orders/sell/btc-usdt",
            headers={"X-Moonwalker-Operation-Id": "invalid operation id"},
        )

    assert sell_response.status_code == 200
    assert sell_response.json()["result"] == "sell"
    assert sell_response.json()["mutation"]["status"] == "applied"
    assert buy_response.status_code == 200
    assert buy_response.json()["result"] == "new_so"
    assert buy_response.json()["mutation"]["status"] == "applied"
    assert stop_response.status_code == 200
    assert stop_response.json()["result"] == "stop"
    assert stop_response.json()["mutation"]["status"] == "applied"
    assert invalid_response.status_code == 400
    assert captured_operation_ids == [
        "manual_sell-client-1",
        "manual_buy-client-1",
    ]
    assert captured_calls == [
        ("sell", ("btc-usdt",)),
        ("buy", ("btc-usdt", 10.0)),
        ("stop", ("btc-usdt",)),
    ]


def test_bulk_unsellable_resolution_requires_post(monkeypatch) -> None:
    """Bulk unsellable resolution should stay POST-only and return a count."""
    captured_calls: list[str] = []

    async def _fake_delete_all() -> int | None:
        captured_calls.append("delete_all")
        return 3

    monkeypatch.setattr(
        trades_controller.trades,
        "delete_all_unsellable_trades",
        _fake_delete_all,
    )

    app = Litestar(route_handlers=[trades_controller.unsellable_trades_delete_all])

    with TestClient(app=app) as client:
        assert client.get("/trades/unsellable/delete/all").status_code == 405
        response = client.post("/trades/unsellable/delete/all")

    assert response.status_code == 201
    assert response.json() == {"result": "deleted", "count": 3}
    assert captured_calls == ["delete_all"]


def test_changed_controllers_emit_no_reserved_kwarg_deprecations() -> None:
    """Marked body params must keep app creation free of reserved-kwarg warnings."""
    handlers = (
        backtest_controller.route_handlers
        + config_controller.route_handlers
        + strategies_controller.route_handlers
    )

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        Litestar(route_handlers=handlers)

    reserved = [
        warning
        for warning in caught
        if issubclass(warning.category, LitestarDeprecationWarning)
        and "Reserved kwarg" in str(warning.message)
    ]
    assert reserved == []


def test_strategy_create_route_decodes_valid_body(monkeypatch) -> None:
    """POST /strategies must decode a valid JSON object body."""
    captured: list[dict[str, Any]] = []

    async def _fake_create_blank_strategy(name: str) -> dict[str, Any]:
        captured.append({"name": name})
        return {"slug": f"custom-{name}", "version": 1}

    monkeypatch.setattr(
        strategies_controller, "create_blank_strategy", _fake_create_blank_strategy
    )

    app = Litestar(route_handlers=[strategies_controller.create_strategy_endpoint])
    with TestClient(app=app) as client:
        response = client.post("/strategies", json={"name": "demo"})

    assert response.status_code == 201
    assert response.json() == {"slug": "custom-demo", "version": 1}
    assert captured == [{"name": "demo"}]


def test_strategy_create_route_rejects_malformed_json() -> None:
    """POST /strategies must reject malformed JSON with a validation 400."""
    app = Litestar(route_handlers=[strategies_controller.create_strategy_endpoint])
    with TestClient(app=app) as client:
        response = client.post(
            "/strategies",
            content="{invalid",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    assert str(response.json()["detail"]).startswith("JSON is malformed")


def test_strategy_create_route_rejects_non_object_body() -> None:
    """POST /strategies must reject non-object JSON with a body validation 400."""
    app = Litestar(route_handlers=[strategies_controller.create_strategy_endpoint])
    with TestClient(app=app) as client:
        response = client.post(
            "/strategies",
            content="[1, 2]",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == "Validation failed for POST /strategies"
    assert response.json()["extra"] == [
        {
            "message": "Expected `object`, got `array`",
            "key": "data",
            "source": "body",
        }
    ]


def test_strategy_validate_route_decodes_valid_body(monkeypatch) -> None:
    """POST /strategies/validate must decode a valid IR body."""
    captured: list[dict[str, Any]] = []

    def _fake_validate_strategy_ir(ir: dict[str, Any]) -> dict[str, Any]:
        captured.append(ir)
        return {"valid": True}

    monkeypatch.setattr(
        strategies_controller, "validate_strategy_ir", _fake_validate_strategy_ir
    )

    app = Litestar(route_handlers=[strategies_controller.validate_strategy_endpoint])
    with TestClient(app=app) as client:
        response = client.post("/strategies/validate", json={"ir": {"nodes": []}})

    assert response.status_code == 201
    assert response.json() == {"valid": True}
    assert captured == [{"nodes": []}]


def test_strategy_validate_route_rejects_malformed_json() -> None:
    """POST /strategies/validate must reject malformed JSON with a 400."""
    app = Litestar(route_handlers=[strategies_controller.validate_strategy_endpoint])
    with TestClient(app=app) as client:
        response = client.post(
            "/strategies/validate",
            content="{invalid",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    assert str(response.json()["detail"]).startswith("JSON is malformed")


def test_strategy_save_route_binds_path_and_body(monkeypatch) -> None:
    """PUT /strategies/{slug} must bind the path slug together with the body."""
    captured: list[tuple[str, dict[str, Any], int]] = []

    async def _fake_promote_strategy_version(
        slug: str, ir: dict[str, Any], base_lock_version: int
    ) -> tuple[dict[str, Any], int]:
        captured.append((slug, ir, base_lock_version))
        return {"slug": slug, "version": 2}, 200

    monkeypatch.setattr(
        strategies_controller,
        "promote_strategy_version",
        _fake_promote_strategy_version,
    )

    app = Litestar(route_handlers=[strategies_controller.save_strategy])
    with TestClient(app=app) as client:
        response = client.put(
            "/strategies/demo-strategy",
            json={"ir": {"nodes": []}, "base_lock_version": 1},
        )

    assert response.status_code == 200
    assert response.json() == {"slug": "demo-strategy", "version": 2}
    assert captured == [("demo-strategy", {"nodes": []}, 1)]


def test_strategy_save_route_rejects_malformed_json() -> None:
    """PUT /strategies/{slug} must reject malformed JSON with a 400."""
    app = Litestar(route_handlers=[strategies_controller.save_strategy])
    with TestClient(app=app) as client:
        response = client.put(
            "/strategies/demo-strategy",
            content="{invalid",
            headers={"content-type": "application/json"},
        )

    assert response.status_code == 400
    assert str(response.json()["detail"]).startswith("JSON is malformed")
