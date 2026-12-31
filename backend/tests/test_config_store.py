import asyncio
import os
from collections.abc import AsyncIterator, Sequence
from typing import Any

import pytest
import service.config.settings as config_module
from service.config import Config, StaleConfigRevision
from service.config.persistence import should_persist_config_value
from tortoise import Tortoise


class DummyRedis:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    async def publish(self, channel, message) -> int:
        self.messages.append((channel, message))
        return 1


@pytest.mark.asyncio
async def test_config_revision_rejects_concurrent_stale_edits(tmp_path, monkeypatch):
    db_path = tmp_path / "revision.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())
    config = Config()
    await config.load_all()
    _, revision = await config.snapshot_with_revision()

    async def save(value):
        return await config.batch_set(
            {"timezone": {"value": value, "type": "str"}},
            expected_revision=revision,
        )

    results = await asyncio.gather(
        save("Europe/Vienna"), save("Europe/London"), return_exceptions=True
    )
    assert sum(result is True for result in results) == 1
    assert sum(isinstance(result, StaleConfigRevision) for result in results) == 1
    _, next_revision = await config.snapshot_with_revision()
    assert next_revision == revision + 1

    await config.set("timezone", {"value": "UTC", "type": "str"})
    with pytest.raises(StaleConfigRevision):
        await save("Europe/Berlin")
    assert config.get("timezone") == "UTC"
    _, before_silent_update = await config.snapshot_with_revision()
    await config.batch_set(
        {"timezone": {"value": "Europe/Paris", "type": "str"}},
        notify_subscribers=False,
    )
    with pytest.raises(StaleConfigRevision):
        await config.batch_set(
            {"timezone": {"value": "UTC", "type": "str"}},
            expected_revision=before_silent_update,
        )
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_set_and_load(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.set("timezone", {"value": "Europe/London", "type": "str"})
    await config.load_all()

    assert config.get("timezone") == "Europe/London"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_batch_set_persists_false_bool(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.batch_set({"dry_run": {"value": False, "type": "bool"}})
    await config.load_all()

    assert config.get("dry_run") is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_set_persists_canonical_signal_settings(
    tmp_path,
    monkeypatch,
) -> None:
    """Signal settings should have deterministic versioned JSON storage."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.load_all()
    await config.set(
        "signal_settings",
        {
            "value": {
                "allowed_signals": ["LONG", "STRONG_LONG"],
                "api_key": "secret",
                "api_url": "https://signals.example",
            },
            "type": "str",
        },
    )

    import model

    row = await model.AppConfig.get(key="signal_settings")
    assert row.value == (
        '{"allowed_signals":["LONG","STRONG_LONG"],"api_key":"secret",'
        '"api_url":"https://signals.example","schema_version":1}'
    )
    assert config.get("signal_settings") == row.value

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_batch_set_clears_false_string_value(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.set("signal_strategy", {"value": "ema_low", "type": "str"})
    await config.batch_set({"signal_strategy": {"value": False, "type": "str"}})
    await config.load_all()

    assert config.get("signal_strategy") is None

    import model

    assert await model.AppConfig.filter(key="signal_strategy").exists() is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_batch_set_clears_null_string_value(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.set("timezone", {"value": "Europe/Vienna", "type": "str"})
    await config.batch_set({"timezone": {"value": None, "type": "str"}})
    await config.load_all()

    assert config.get("timezone") is None

    import model

    assert await model.AppConfig.filter(key="timezone").exists() is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_set_updates_cache_without_reload(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.set("timezone", {"value": "Europe/Vienna", "type": "str"})

    assert config.get("timezone") == "Europe/Vienna"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_batch_set_updates_cache_without_reload(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.batch_set(
        {
            "exchange": {"value": "binance", "type": "str"},
            "dry_run": {"value": False, "type": "bool"},
        }
    )

    assert config.get("exchange") == "binance"
    assert config.get("dry_run") is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_batch_set_can_skip_subscriber_notifications(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    redis = DummyRedis()
    monkeypatch.setattr(config_module, "redis_client", redis)

    notified_snapshots: list[dict[str, object]] = []
    config = Config()
    config.subscribe(lambda snapshot: notified_snapshots.append(snapshot))

    await config.batch_set(
        {"ai_trust_runtime_status": {"value": "provider_unavailable", "type": "str"}},
        notify_subscribers=False,
    )

    assert config.get("ai_trust_runtime_status") == "provider_unavailable"
    assert notified_snapshots == []
    assert redis.messages == []

    import model

    row = await model.AppConfig.get(key="ai_trust_runtime_status")
    assert row.value == "provider_unavailable"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_handle_change_message_ignores_same_instance(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    redis = DummyRedis()
    monkeypatch.setattr(config_module, "redis_client", redis)

    config = Config()
    await config.set("timezone", {"value": "Europe/Vienna", "type": "str"})

    await config._handle_change_message(
        '{"source": "%s", "keys": ["timezone"]}' % config._instance_id
    )

    assert config.get("timezone") == "Europe/Vienna"
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_snapshot_returns_defensive_copy(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.load_all()

    snapshot = config.snapshot()
    snapshot["signal_plugins"].append("fake_plugin")

    assert "fake_plugin" not in config.snapshot()["signal_plugins"]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_subscribers_receive_defensive_snapshot(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    received_configs: list[dict[str, object]] = []

    def subscriber(snapshot: dict[str, object]) -> None:
        received_configs.append(snapshot)

    config.subscribe(subscriber)
    await config.set("timezone", {"value": "Europe/Vienna", "type": "str"})

    assert received_configs
    assert received_configs[-1]["timezone"] == "Europe/Vienna"

    received_configs[-1]["timezone"] = "mutated"

    assert config.get("timezone") == "Europe/Vienna"
    assert config.snapshot()["timezone"] == "Europe/Vienna"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_reload_updates_only_changed_keys(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    redis = DummyRedis()
    monkeypatch.setattr(config_module, "redis_client", redis)

    import model

    await model.AppConfig.create(
        key="timezone", value="Europe/Vienna", value_type="str"
    )
    await model.AppConfig.create(key="exchange", value="binance", value_type="str")

    config = Config()
    await config.load_all()

    await model.AppConfig.filter(key="timezone").update(value="Europe/London")
    await config._handle_change_message('{"source": "remote", "keys": ["timezone"]}')

    assert config.get("timezone") == "Europe/London"
    assert config.get("exchange") == "binance"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_load_all_applies_tp_spike_defaults(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.load_all()

    assert config.get("tp_spike_confirm_enabled") is False
    assert config.get("tp_spike_confirm_seconds") == 3.0
    assert config.get("tp_spike_confirm_ticks") == 0
    assert config.get("tp_limit_prearm_enabled") is False
    assert config.get("tp_limit_prearm_margin_percent") == 0.25
    assert config.get("capital_reserve_safety_orders") is False
    snapshot = config.snapshot()
    assert snapshot["tp_spike_confirm_enabled"] is False
    assert snapshot["tp_spike_confirm_seconds"] == 3.0
    assert snapshot["tp_spike_confirm_ticks"] == 0
    assert snapshot["tp_limit_prearm_enabled"] is False
    assert snapshot["tp_limit_prearm_margin_percent"] == 0.25
    assert snapshot["capital_reserve_safety_orders"] is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_load_all_replaces_snapshot_from_db(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    await model.AppConfig.create(
        key="timezone", value="Europe/Vienna", value_type="str"
    )

    config = Config()
    await config.load_all()
    assert config.get("timezone") == "Europe/Vienna"

    await model.AppConfig.filter(key="timezone").delete()
    await config.load_all()

    assert config.get("timezone") is None

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_load_all_discovers_runtime_metadata_from_outside_checkout(
    tmp_path, monkeypatch
) -> None:
    """Phase 6k: both discovery lists refresh through public reads on load.

    The scan is anchored to backend/, not the working directory, and
    discovery writes nothing to AppConfig.
    """
    monkeypatch.chdir(tmp_path)
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    await config.load_all()

    assert config.snapshot()["strategies"] == [
        "regime_accumulation",
        "ema_down",
        "ema20_swing",
        "ema20_swing_reverse",
        "ema_low",
        "ema_swing",
        "bollinger_buy",
    ]
    assert config.snapshot()["signal_plugins"] == [
        "asap",
        "csv_signal",
        "sym_signals",
        "websocket_signal",
    ]
    assert config.get("strategies") == config.snapshot()["strategies"]
    assert config.get("signal_plugins") == config.snapshot()["signal_plugins"]
    # Public reads are defensive copies: mutating one must not leak back.
    config.get("signal_plugins").append("mutated")
    config.snapshot()["strategies"].append("mutated")
    assert "mutated" not in config.get("signal_plugins")
    assert "mutated" not in config.get("strategies")
    assert (
        await model.AppConfig.filter(key__in=("strategies", "signal_plugins")).exists()
        is False
    )

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_keyed_reload_refreshes_discovery_metadata(
    tmp_path, monkeypatch
) -> None:
    """A nonempty keyed reload refreshes both lists through the new owners."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    await model.AppConfig.create(key="timezone", value="UTC", value_type="str")
    config = Config()
    await config.load_all()
    assert config.get("signal_plugins")

    monkeypatch.setattr(
        config_module, "get_supported_public_builtin_strategies", lambda: ["patched"]
    )
    monkeypatch.setattr(
        config_module, "discover_signal_plugins", lambda: ["patched_plugin"]
    )
    await config.reload(["timezone"])

    assert config.get("timezone") == "UTC"
    assert config.get("strategies") == ["patched"]
    assert config.get("signal_plugins") == ["patched_plugin"]

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_failed_discovery_does_not_publish_half_refreshed_metadata(
    tmp_path, monkeypatch
) -> None:
    """A failed scan leaves the previous metadata pair in place."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    await model.AppConfig.create(key="timezone", value="UTC", value_type="str")
    config = Config()
    await config.load_all()
    strategies_before = config.get("strategies")
    plugins_before = config.get("signal_plugins")

    monkeypatch.setattr(
        config_module, "get_supported_public_builtin_strategies", lambda: ["patched"]
    )

    def fail_discovery() -> list[str]:
        raise IOError("disk failure")

    monkeypatch.setattr(config_module, "discover_signal_plugins", fail_discovery)
    with pytest.raises(IOError, match="disk failure"):
        await config.reload(["timezone"])

    assert config.get("strategies") == strategies_before
    assert config.get("signal_plugins") == plugins_before

    await Tortoise.close_connections()


def test_should_persist_config_value_matches_existing_semantics() -> None:
    assert should_persist_config_value("str", "binance") is True
    assert should_persist_config_value("str", None) is False
    assert should_persist_config_value("str", False) is False
    assert should_persist_config_value("bool", False) is True
    assert should_persist_config_value("int", 0) is True
    assert should_persist_config_value("float", 0.0) is True


@pytest.mark.asyncio
async def test_config_snapshot_keeps_defaults_and_metadata_out_of_persisted_entries(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(os.path.join(os.path.dirname(__file__), ".."))
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()

    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    config = Config()
    await config.load_all()

    assert "tp_spike_confirm_enabled" not in config._store._entries
    assert "tp_limit_prearm_enabled" not in config._store._entries
    assert "capital_reserve_safety_orders" not in config._store._entries
    assert "signal_plugins" not in config._store._entries
    assert config.snapshot()["tp_spike_confirm_enabled"] is False
    assert config.snapshot()["tp_limit_prearm_enabled"] is False
    assert config.snapshot()["capital_reserve_safety_orders"] is False
    assert "asap" in config.snapshot()["signal_plugins"]

    await Tortoise.close_connections()


class _ListenerPubSub:
    """Controllable subscription for listener lifecycle regressions."""

    def __init__(
        self, messages: Sequence[str] = (), error: Exception | None = None
    ) -> None:
        import asyncio

        self.messages = messages
        self.error = error
        self.subscribed = asyncio.Event()
        self.closed = False
        self.block = asyncio.Event()

    async def __aenter__(self) -> "_ListenerPubSub":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        self.closed = True

    async def subscribe(self, channel: str) -> None:
        assert channel == config_module.CONFIG_CHANNEL
        self.subscribed.set()
        if self.error:
            raise self.error

    async def listen(self) -> AsyncIterator[dict[str, str]]:
        yield {"type": "subscribe", "data": "1"}
        for message in self.messages:
            yield {"type": "message", "data": message}
        await self.block.wait()


@pytest.mark.asyncio
async def test_config_instance_does_not_spawn_unowned_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Loading config must not create subscriptions outside its lifespan."""
    import asyncio
    from unittest.mock import AsyncMock

    monkeypatch.setattr(Config, "_instance", None)
    monkeypatch.setattr(Config, "_lock", asyncio.Lock())
    monkeypatch.setattr(Config, "load_all", AsyncMock())
    config = await Config.instance()
    try:
        assert config._listener_task is None
    finally:
        if config._listener_task is not None:
            config._listener_task.cancel()
            await asyncio.gather(config._listener_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_config_listener_reconnects_and_reloads_then_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconnect and resync before handling new change notifications."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from redis.exceptions import ConnectionError

    first = _ListenerPubSub(error=ConnectionError("injected disconnect"))
    recovered = _ListenerPubSub(messages=['{"keys":["timezone"]}'])
    monkeypatch.setattr(
        config_module.redis_client, "pubsub", Mock(side_effect=[first, recovered])
    )
    monkeypatch.setattr(Config, "LISTENER_RETRY_INITIAL_SECONDS", 0.001, raising=False)
    config = Config()
    received = asyncio.Event()

    async def reload(keys: list[str] | None = None) -> None:
        if keys is not None:
            assert keys == ["timezone"]
            received.set()

    reload_mock = AsyncMock(side_effect=reload)
    monkeypatch.setattr(config, "reload", reload_mock)
    task = asyncio.create_task(config._listen())
    try:
        await asyncio.wait_for(received.wait(), timeout=0.5)
        assert first.closed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert recovered.closed
    assert config._listener_task is None
    assert reload_mock.await_args_list[0].args == ()


@pytest.mark.asyncio
async def test_config_listener_closes_on_cancellation_and_can_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each lifetime must release its subscription on cancellation."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    subscriptions = [_ListenerPubSub(), _ListenerPubSub()]
    monkeypatch.setattr(
        config_module.redis_client, "pubsub", Mock(side_effect=subscriptions)
    )
    config = Config()
    monkeypatch.setattr(config, "reload", AsyncMock())
    for subscription in subscriptions:
        task = asyncio.create_task(config._listen())
        await subscription.subscribed.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert subscription.closed
        assert config._listener_task is None


@pytest.mark.asyncio
async def test_config_listener_unexpected_failure_reaches_task_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected faults must reach the supervising lifespan."""
    import asyncio
    from unittest.mock import Mock

    subscription = _ListenerPubSub(error=ValueError("bad subscription"))
    monkeypatch.setattr(
        config_module.redis_client, "pubsub", Mock(return_value=subscription)
    )
    config = Config()
    with pytest.raises(ExceptionGroup) as caught:
        async with asyncio.TaskGroup() as group:
            group.create_task(config._listen())
    assert isinstance(caught.value.exceptions[0], ValueError)
    assert subscription.closed


@pytest.mark.asyncio
async def test_config_stop_listener_closes_subscription_before_returning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shutdown joins subscription cleanup and tolerates repeated calls."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    subscription = _ListenerPubSub()
    monkeypatch.setattr(
        config_module.redis_client, "pubsub", Mock(return_value=subscription)
    )
    config = Config()
    monkeypatch.setattr(config, "reload", AsyncMock())
    task = asyncio.create_task(config._listen())
    await subscription.subscribed.wait()
    await config.stop_listener()
    assert task.done()
    assert subscription.closed
    assert config._listener_task is None
    await config.stop_listener()


@pytest.mark.asyncio
async def test_config_listener_retry_delay_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repeated transport failures must respect the backoff ceiling."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from redis.exceptions import ConnectionError

    failed = [
        _ListenerPubSub(error=ConnectionError("injected disconnect")) for _ in range(3)
    ]
    healthy = _ListenerPubSub()
    monkeypatch.setattr(
        config_module.redis_client, "pubsub", Mock(side_effect=[*failed, healthy])
    )
    monkeypatch.setattr(Config, "LISTENER_RETRY_INITIAL_SECONDS", 1.0)
    monkeypatch.setattr(Config, "LISTENER_RETRY_MAX_SECONDS", 2.0)
    delays = []
    original_sleep = asyncio.sleep

    async def record_delay(delay: float) -> None:
        delays.append(delay)
        await original_sleep(0)

    monkeypatch.setattr(config_module.asyncio, "sleep", record_delay)
    config = Config()
    monkeypatch.setattr(config, "reload", AsyncMock())
    task = asyncio.create_task(config._listen())
    try:
        await asyncio.wait_for(healthy.subscribed.wait(), timeout=0.5)
        assert delays == [1.0, 2.0, 2.0]
        assert all(subscription.closed for subscription in failed)
    finally:
        await config.stop_listener()
        assert task.done()


@pytest.mark.asyncio
async def test_config_listener_resyncs_after_client_resubscribe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Client-internal reconnection must refresh changes whose messages were lost."""
    import asyncio
    from unittest.mock import AsyncMock, Mock

    reconnect = asyncio.Event()
    initial_reload = asyncio.Event()
    resynced = asyncio.Event()
    persisted = {"timezone": "UTC"}
    snapshots: list[str] = []

    class ResubscribingPubSub(_ListenerPubSub):
        async def listen(self) -> AsyncIterator[dict[str, str]]:
            yield {"type": "subscribe", "data": "1"}
            await reconnect.wait()
            yield {"type": "subscribe", "data": "1"}
            await self.block.wait()

    async def reload(keys: list[str] | None = None) -> None:
        assert keys is None
        snapshots.append(persisted["timezone"])
        (initial_reload if len(snapshots) == 1 else resynced).set()

    subscription = ResubscribingPubSub()
    monkeypatch.setattr(
        config_module.redis_client, "pubsub", Mock(return_value=subscription)
    )
    config = Config()
    monkeypatch.setattr(config, "reload", AsyncMock(side_effect=reload))
    task = asyncio.create_task(config._listen())
    try:
        await asyncio.wait_for(initial_reload.wait(), timeout=0.5)
        persisted["timezone"] = "Europe/Vienna"
        reconnect.set()
        await asyncio.wait_for(resynced.wait(), timeout=0.5)
        assert snapshots == ["UTC", "Europe/Vienna"]
    finally:
        await config.stop_listener()
        assert task.done()


@pytest.mark.asyncio
async def test_config_read_only_key_is_rejected_before_payload_parsing(
    tmp_path, monkeypatch
) -> None:
    """The server-owned key fails before any payload shape is inspected."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    with pytest.raises(ValueError, match="read-only"):
        await config.set("accumulation_available", "not-a-payload")
    with pytest.raises(ValueError, match="read-only"):
        await config.set(" accumulation_available ", {"value": True, "type": "bool"})
    with pytest.raises(ValueError, match="read-only"):
        await config.batch_set(
            {
                "accumulation_available": "not-a-payload",
                "timezone": {"value": "Europe/Vienna", "type": "str"},
            }
        )
    # Per-item order is preserved: a malformed earlier payload beats a
    # later read-only key, and nothing from either batch is persisted.
    with pytest.raises(TypeError):
        await config.batch_set(
            {
                "timezone": "not-a-payload",
                "accumulation_available": {"value": True, "type": "bool"},
            }
        )
    assert await model.AppConfig.all().exists() is False
    assert config.get("timezone") is None

    await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,payload,match",
    [
        (
            "trade_mode",
            {"value": "accumulation", "type": "int"},
            "trade_mode must use config type 'str'",
        ),
        (
            "accumulation_strategy_version_id",
            {"value": 1, "type": "str"},
            "exact positive integer",
        ),
        (
            "accumulation_strategy_version_id",
            {"value": 2**63, "type": "int"},
            "exact positive integer",
        ),
        (
            "accumulation_strategy_version_id",
            {"value": 2**63 + 1, "type": "int"},
            "exact positive integer",
        ),
    ],
)
async def test_config_entry_mode_type_tags_rejected_via_set_and_batch(
    tmp_path, monkeypatch, key, payload, match
) -> None:
    """Raw type tags are checked before persistence or coercion."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    with pytest.raises(ValueError, match=match):
        await config.set(key, payload)
    with pytest.raises(ValueError, match=match):
        await config.batch_set({key: payload})
    assert await model.AppConfig.all().exists() is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_null_entry_mode_values_clear_regardless_of_type_tag(
    tmp_path, monkeypatch
) -> None:
    """A null pin or mode clears the stored row instead of failing the tag check."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    await config.set("timezone", {"value": "Europe/Vienna", "type": "str"})
    await config.batch_set(
        {
            "accumulation_strategy_version_id": {"value": None, "type": "str"},
            "trade_mode": {"value": None, "type": "int"},
        }
    )
    assert config.get("accumulation_strategy_version_id") is None
    assert config.get("trade_mode") == "dynamic_dca"
    assert (
        await model.AppConfig.filter(
            key__in=("accumulation_strategy_version_id", "trade_mode")
        ).exists()
        is False
    )
    assert config.get("timezone") == "Europe/Vienna"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_rejected_second_update_writes_nothing(
    tmp_path, monkeypatch
) -> None:
    """Validation of the whole batch precedes the transaction."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    redis = DummyRedis()
    monkeypatch.setattr(config_module, "redis_client", redis)

    config = Config()
    notified: list[dict[str, Any]] = []
    config.subscribe(lambda snapshot: notified.append(snapshot))
    _, revision_before = await config.snapshot_with_revision()
    with pytest.raises(ValueError, match="exact positive integer"):
        await config.batch_set(
            {
                "timezone": {"value": "Europe/Vienna", "type": "str"},
                "accumulation_strategy_version_id": {"value": 0, "type": "int"},
            }
        )
    assert config.get("timezone") is None
    _, revision_after = await config.snapshot_with_revision()
    assert revision_after == revision_before
    assert notified == []
    assert redis.messages == []

    import model

    assert await model.AppConfig.all().exists() is False
    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_forced_write_failure_rolls_back_revision_and_cache(
    tmp_path, monkeypatch
) -> None:
    """A failure inside the transaction leaves DB, revision and cache unchanged."""
    from unittest.mock import AsyncMock

    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    redis = DummyRedis()
    monkeypatch.setattr(config_module, "redis_client", redis)

    config = Config()
    await config.set("timezone", {"value": "Europe/Vienna", "type": "str"})
    notified: list[dict[str, Any]] = []
    config.subscribe(lambda snapshot: notified.append(snapshot))
    redis.messages.clear()
    _, revision_before = await config.snapshot_with_revision()
    monkeypatch.setattr(
        config_module.AppConfig,
        "update_or_create",
        AsyncMock(side_effect=RuntimeError("forced write failure")),
    )
    with pytest.raises(RuntimeError, match="forced write failure"):
        await config.batch_set({"exchange": {"value": "binance", "type": "str"}})
    assert config.get("timezone") == "Europe/Vienna"
    assert config.get("exchange") is None
    _, revision_after = await config.snapshot_with_revision()
    assert revision_after == revision_before
    assert notified == []
    assert redis.messages == []

    import model

    assert (await model.AppConfig.get(key="timezone")).value == "Europe/Vienna"
    assert await model.AppConfig.filter(key="exchange").exists() is False
    await Tortoise.close_connections()


# Value: protects=_batch_set_locked's original per-item error order
#     after Phase 6i: an earlier item's payload error must beat a later
#     read-only key, and a read-only key must beat its own malformed
#     payload (trimmed before comparison); fails_when=a whole-batch
#     read-only pre-scan is reintroduced (the later read-only error wins
#     over the earlier payload error), or the key trim is lost; seam=real
#     Config with isolated SQLite; no_claim=revision / notification side
#     effects of a rejected batch (covered by
#     test_config_rejected_second_update_writes_nothing).
@pytest.mark.asyncio
async def test_config_batch_preserves_per_item_error_order(
    tmp_path, monkeypatch
) -> None:
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    with pytest.raises(TypeError):
        await config.batch_set(
            {
                "timezone": "not-a-payload",
                " accumulation_available ": {"value": True, "type": "bool"},
            }
        )
    assert await model.AppConfig.all().exists() is False
    assert config.get("timezone") is None

    with pytest.raises(ValueError, match="read-only"):
        await config.batch_set({" accumulation_available ": "not-a-payload"})
    assert await model.AppConfig.all().exists() is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_set_and_batch_reject_signal_settings_wrong_type_tag(
    tmp_path, monkeypatch
) -> None:
    """A persisted signal_settings value requires the str type tag."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    with pytest.raises(ValueError, match="signal_settings must use config type 'str'"):
        await config.set("signal_settings", {"value": {"api_key": "x"}, "type": "int"})
    with pytest.raises(ValueError, match="signal_settings must use config type 'str'"):
        await config.batch_set(
            {"signal_settings": {"value": '{"api_key":"x"}', "type": "float"}}
        )
    assert await model.AppConfig.filter(key="signal_settings").exists() is False
    assert config.get("signal_settings") is None

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_rejected_signal_settings_batch_writes_nothing(
    tmp_path, monkeypatch
) -> None:
    """A wrong-type signal_settings entry rejects the whole batch atomically."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    redis = DummyRedis()
    monkeypatch.setattr(config_module, "redis_client", redis)

    import model

    config = Config()
    notified: list[dict[str, Any]] = []
    config.subscribe(lambda snapshot: notified.append(snapshot))
    _, revision_before = await config.snapshot_with_revision()
    with pytest.raises(ValueError, match="signal_settings must use config type 'str'"):
        await config.batch_set(
            {
                "timezone": {"value": "Europe/Vienna", "type": "str"},
                "signal_settings": {"value": {"api_key": "x"}, "type": "int"},
            }
        )
    assert config.get("timezone") is None
    assert config.get("signal_settings") is None
    _, revision_after = await config.snapshot_with_revision()
    assert revision_after == revision_before
    assert notified == []
    assert redis.messages == []
    assert await model.AppConfig.all().exists() is False

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_signal_settings_persistable_wrong_type_values_are_rejected(
    tmp_path, monkeypatch
) -> None:
    """Persistable zero/false values with a wrong tag reject, not clear.

    Value: protects=the should-persist decision running before the
        typed signal_settings check, so numeric zero and a bool-tagged
        False are persisted attempts and must fail the ``str`` tag check
        instead of being silently deleted; fails_when=dispatch moves
        before ``should_persist_config_value`` or the helper accepts
        these tags; why_new=existing wrong-type tests use truthy
        dict/JSON payloads, which never exercise the persistable-zero
        branch; seam=none (public ``Config.set``);
        no_claim=batch ordering (covered by the batch atomicity test).
    """
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    await config.set("signal_settings", {"value": {"api_key": "x"}, "type": "str"})
    seeded = '{"api_key":"x","schema_version":1}'
    assert (await model.AppConfig.get(key="signal_settings")).value == seeded
    for persistable_payload in [
        {"value": 0, "type": "int"},
        {"value": 0.0, "type": "float"},
        {"value": False, "type": "bool"},
    ]:
        with pytest.raises(
            ValueError, match="signal_settings must use config type 'str'"
        ):
            await config.set("signal_settings", persistable_payload)
        row = await model.AppConfig.get(key="signal_settings")
        assert row.value == seeded
        assert row.value_type == "str"
        assert config.get("signal_settings") == seeded

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_set_clears_signal_settings_bypassing_type_tag(
    tmp_path, monkeypatch
) -> None:
    """``Config.set`` clearing values bypass the type tag, as ``batch_set`` does.

    Value: protects=the single-key delete path in ``_set_locked`` from
        re-checking the storage type for clearing values; fails_when=
        ``__build_update_action`` type-checks before
        ``should_persist_config_value``; why_new=the batch clearing test
        exercises only ``batch_set``; seam=none (public ``Config.set``);
        no_claim=notification/Redis counts on clear.
    """
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    for clearing_value, clearing_type in [
        (None, "int"),
        ("", "int"),
        ({}, "float"),
        (False, "str"),
    ]:
        await config.set("signal_settings", {"value": {"api_key": "x"}, "type": "str"})
        await config.set(
            "signal_settings", {"value": clearing_value, "type": clearing_type}
        )
        assert config.get("signal_settings") is None
        assert await model.AppConfig.filter(key="signal_settings").exists() is False
        await config.load_all()
        assert config.get("signal_settings") is None

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_signal_settings_clearing_values_bypass_type_tag(
    tmp_path, monkeypatch
) -> None:
    """Null, empty string, empty dict and false clear without a type check."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    for clearing_value, clearing_type in [
        (None, "int"),
        ("", "int"),
        ({}, "float"),
        (False, "str"),
    ]:
        await config.set("signal_settings", {"value": {"api_key": "x"}, "type": "str"})
        await config.batch_set(
            {"signal_settings": {"value": clearing_value, "type": clearing_type}}
        )
        assert config.get("signal_settings") is None
        assert await model.AppConfig.filter(key="signal_settings").exists() is False
        await config.load_all()
        assert config.get("signal_settings") is None

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_signal_settings_whitespace_and_empty_json_persist_v1(
    tmp_path, monkeypatch
) -> None:
    """Whitespace-only text and '{}' persist canonical schema version 1."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    for raw_value in ["   ", "{}", {"feedback_enabled": True}]:
        await config.set("signal_settings", {"value": raw_value, "type": "str"})
        row = await model.AppConfig.get(key="signal_settings")
        assert row.value == '{"schema_version":1}'
        assert row.value_type == "str"
        assert config.get("signal_settings") == '{"schema_version":1}'

    await config.load_all()
    assert config.get("signal_settings") == '{"schema_version":1}'

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_signal_settings_equivalent_dict_and_json_bytes_match(
    tmp_path, monkeypatch
) -> None:
    """Equivalent dict and JSON-string payloads produce identical bytes."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    await config.set(
        "signal_settings",
        {
            "value": {
                "api_url": "https://signals.example",
                "allowed_signals": ["LONG"],
            },
            "type": "str",
        },
    )
    dict_bytes = (await model.AppConfig.get(key="signal_settings")).value
    await config.set(
        "signal_settings",
        {
            "value": '{"allowed_signals":["LONG"],"api_url":"https://signals.example"}',
            "type": "str",
        },
    )
    assert (await model.AppConfig.get(key="signal_settings")).value == dict_bytes

    await Tortoise.close_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,match",
    [
        ({"value": "{not json", "type": "str"}, "valid JSON"),
        ({"value": {"unknown": "field"}, "type": "str"}, "unknown fields"),
        ({"value": {"schema_version": 2}, "type": "str"}, "schema_version"),
        ({"value": {"api_key": 42}, "type": "str"}, "api_key must be a string"),
    ],
)
async def test_config_signal_settings_invalid_payloads_keep_distinct_errors(
    tmp_path, monkeypatch, payload, match
) -> None:
    """Str-tagged invalid payloads surface the contract error, not the tag error."""
    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import model

    config = Config()
    with pytest.raises(ValueError, match=match):
        await config.set("signal_settings", payload)
    assert await model.AppConfig.filter(key="signal_settings").exists() is False
    assert config.get("signal_settings") is None

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_config_signal_settings_reload_masks_secret_and_keeps_plugin(
    tmp_path, monkeypatch
) -> None:
    """A successful write reloads masked publicly and keeps the plugin choice."""
    from service.config import REDACTED_SECRET_VALUE

    db_path = tmp_path / "test.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    monkeypatch.setattr(config_module, "redis_client", DummyRedis())

    import json

    import model

    config = Config()
    await config.batch_set(
        {
            "signal": {"value": "asap", "type": "str"},
            "signal_settings": {
                "value": {
                    "api_url": "https://signals.example",
                    "api_key": "synthetic-secret",
                },
                "type": "str",
            },
        }
    )
    await config.load_all()
    assert config.get("signal") == "asap"
    row = await model.AppConfig.get(key="signal_settings")
    assert json.loads(row.value)["api_key"] == "synthetic-secret"
    public = json.loads(config.public_snapshot()["signal_settings"])
    assert public["api_key"] == REDACTED_SECRET_VALUE
    assert public["api_url"] == "https://signals.example"

    await Tortoise.close_connections()
