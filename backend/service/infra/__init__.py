"""Infrastructure public surface, kept lazy.

Importing this package must not load its member modules (principle 4 of
docs/designs/backend-target-architecture.md): the curated names resolve
on first attribute access, while deep paths serve internal arrows,
tests, and guards. Internal modules import their siblings directly;
production code outside this context reaches infrastructure through this
public surface (backend/tests/test_infra_package_guards.py).
"""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from service.infra.database import Database as Database
    from service.infra.database import (
        optimize_sqlite_connection as optimize_sqlite_connection,
    )
    from service.infra.database import (
        run_sqlite_write_with_retry as run_sqlite_write_with_retry,
    )
    from service.infra.msv import MINIMUM_SUPPORTED_VERSION as MINIMUM_SUPPORTED_VERSION
    from service.infra.msv import get_msv_baseline as get_msv_baseline
    from service.infra.origin_policy import (
        TrustedLanHttpMiddleware as TrustedLanHttpMiddleware,
    )
    from service.infra.origin_policy import (
        WebSocketOriginMiddleware as WebSocketOriginMiddleware,
    )
    from service.infra.origin_policy import parse_allowed_hosts as parse_allowed_hosts
    from service.infra.origin_policy import (
        parse_allowed_origins as parse_allowed_origins,
    )
    from service.infra.redis import CONFIG_CHANNEL as CONFIG_CHANNEL
    from service.infra.redis import redis_client as redis_client
    from service.infra.redis import start_redis as start_redis
    from service.infra.sqlite_timestamps import (
        build_normalized_text_timestamp_sql as build_normalized_text_timestamp_sql,
    )
    from service.infra.sqlite_timestamps import (
        coerce_timestamp_like_to_ms as coerce_timestamp_like_to_ms,
    )
    from service.infra.websocket_fanout import (
        CurrentStateProjection as CurrentStateProjection,
    )
    from service.infra.websocket_fanout import WebSocketFanout as WebSocketFanout
    from service.infra.work_queue import BoundedWorkQueue as BoundedWorkQueue

__all__ = [
    "CONFIG_CHANNEL",
    "BoundedWorkQueue",
    "CurrentStateProjection",
    "Database",
    "MINIMUM_SUPPORTED_VERSION",
    "TrustedLanHttpMiddleware",
    "WebSocketFanout",
    "WebSocketOriginMiddleware",
    "build_normalized_text_timestamp_sql",
    "coerce_timestamp_like_to_ms",
    "get_msv_baseline",
    "optimize_sqlite_connection",
    "parse_allowed_hosts",
    "parse_allowed_origins",
    "redis_client",
    "run_sqlite_write_with_retry",
    "start_redis",
]

_LAZY_EXPORTS = {
    "CONFIG_CHANNEL": "service.infra.redis",
    "BoundedWorkQueue": "service.infra.work_queue",
    "CurrentStateProjection": "service.infra.websocket_fanout",
    "Database": "service.infra.database",
    "MINIMUM_SUPPORTED_VERSION": "service.infra.msv",
    "TrustedLanHttpMiddleware": "service.infra.origin_policy",
    "WebSocketFanout": "service.infra.websocket_fanout",
    "WebSocketOriginMiddleware": "service.infra.origin_policy",
    "build_normalized_text_timestamp_sql": "service.infra.sqlite_timestamps",
    "coerce_timestamp_like_to_ms": "service.infra.sqlite_timestamps",
    "get_msv_baseline": "service.infra.msv",
    "optimize_sqlite_connection": "service.infra.database",
    "parse_allowed_hosts": "service.infra.origin_policy",
    "parse_allowed_origins": "service.infra.origin_policy",
    "redis_client": "service.infra.redis",
    "run_sqlite_write_with_retry": "service.infra.database",
    "start_redis": "service.infra.redis",
}


def __getattr__(name: str) -> object:
    """Load a curated infrastructure export only when it is requested."""
    module_path = _LAZY_EXPORTS.get(name)
    if module_path is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(import_module(module_path), name)
