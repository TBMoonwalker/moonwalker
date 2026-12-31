"""Regression tests for versioned configuration migrations."""

from __future__ import annotations

import json

import pytest
from model import AppConfig, ConfigMigration
from service.config.migrations import (
    SIGNAL_SETTINGS_MIGRATION_VERSION,
    run_config_migrations,
)
from tortoise import Tortoise


@pytest.mark.asyncio
async def test_signal_settings_migration_canonicalizes_valid_legacy_json(
    tmp_path,
) -> None:
    """Valid legacy settings should be converted once to stable versioned JSON."""
    db_path = tmp_path / "signal-settings.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    await AppConfig.create(
        key="signal_settings",
        value='{"api_version":"v1","api_url":"https://signals.example"}',
        value_type="str",
    )

    await run_config_migrations()
    await run_config_migrations()

    assert (await AppConfig.get(key="signal_settings")).value == (
        '{"api_url":"https://signals.example","api_version":"v1","schema_version":1}'
    )
    assert (
        await ConfigMigration.filter(version=SIGNAL_SETTINGS_MIGRATION_VERSION).count()
        == 1
    )
    migration = await ConfigMigration.get(version=SIGNAL_SETTINGS_MIGRATION_VERSION)
    backup = json.loads(migration.backup_json)
    assert len(backup) == 1
    assert backup[0]["key"] == "signal_settings"
    assert (
        backup[0]["value"] == '{"api_version":"v1","api_url":"https://signals.example"}'
    )
    assert backup[0]["value_type"] == "str"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_signal_settings_migration_rewrites_non_str_stored_type(
    tmp_path,
) -> None:
    """Valid legacy JSON stored under a non-str tag is canonicalized to str.

    Value: protects=migrations staying on the untyped
        ``serialize_signal_settings`` serializer, which must rewrite the
        stored tag to ``str`` regardless of the legacy tag; fails_when=
        the migration switches to the typed write helper and feeds it
        the legacy ``value_type``; why_new=existing migration tests
        seed only ``value_type="str"``, so the rewrite of the tag itself
        was unobserved; seam=none (public ``run_config_migrations``);
        no_claim=Config write-time validation (covered in
        ``test_config_store.py``).
    """
    db_path = tmp_path / "non-str-signal-settings.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    legacy = '{"api_version":"v1","api_url":"https://signals.example"}'
    await AppConfig.create(
        key="signal_settings",
        value=legacy,
        value_type="int",
    )

    await run_config_migrations()
    await run_config_migrations()

    row = await AppConfig.get(key="signal_settings")
    assert row.value == (
        '{"api_url":"https://signals.example","api_version":"v1","schema_version":1}'
    )
    assert row.value_type == "str"
    assert (
        await ConfigMigration.filter(version=SIGNAL_SETTINGS_MIGRATION_VERSION).count()
        == 1
    )
    backup = json.loads(
        (
            await ConfigMigration.get(version=SIGNAL_SETTINGS_MIGRATION_VERSION)
        ).backup_json
    )
    assert len(backup) == 1
    assert backup[0]["key"] == "signal_settings"
    assert backup[0]["value"] == legacy
    assert backup[0]["value_type"] == "int"

    await Tortoise.close_connections()


@pytest.mark.asyncio
async def test_signal_settings_migration_preserves_malformed_source(
    tmp_path,
) -> None:
    """Malformed legacy settings stay untouched for an explicit readiness block."""
    db_path = tmp_path / "malformed-signal-settings.sqlite"
    await Tortoise.init(db_url=f"sqlite://{db_path}", modules={"models": ["model"]})
    await Tortoise.generate_schemas()
    malformed = "{'api_key': 'legacy-python-literal'}"
    await AppConfig.create(
        key="signal_settings",
        value=malformed,
        value_type="str",
    )

    await run_config_migrations()
    await run_config_migrations()

    assert (await AppConfig.get(key="signal_settings")).value == malformed
    assert (
        await ConfigMigration.filter(version=SIGNAL_SETTINGS_MIGRATION_VERSION).count()
        == 1
    )
    migration = await ConfigMigration.get(version=SIGNAL_SETTINGS_MIGRATION_VERSION)
    assert json.loads(migration.backup_json)[0]["value"] == malformed

    await Tortoise.close_connections()
