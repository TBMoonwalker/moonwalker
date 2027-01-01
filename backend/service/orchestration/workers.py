"""Queue workers for the Watcher: DCA dispatch and OHLCV batch writing.

The two consumer loops moved out of ``engine.py`` together: the DCA loop
dequeues one symbol at a time, pops its newest pending payload and hands
it to the existing DCA instance; the OHLCV loop batches closed-candle
payloads and bulk-writes them through the SQLite retry helper. The
worker owns only its in-memory batch buffer: the queues, the pending
payload map, the queued-symbol set and the DCA instance stay in the
``Watcher``, which builds each worker task and supervises restarts.
Status and config are read through callables at use time, so a reload
between enqueue and dispatch is seen by the next dispatch. This module
imports no watcher code; backpressure stays in ``queue.py`` and task
management stays in ``tasks.py``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol

import model
from service.infra import run_sqlite_write_with_retry
from service.orchestration.queue import pop_pending_dca_payload


class _DcaProcessor(Protocol):
    """The DCA surface the dispatch worker needs: ticker processing."""

    async def process_ticker_data(
        self, ticker_price: dict[str, Any], config: dict[str, Any] | None
    ) -> None:
        """Process one queued ticker price with the current config."""


async def process_dca_queue(
    *,
    queue: asyncio.Queue[str],
    pending_payloads: dict[str, dict[str, Any]],
    queued_symbols: set[str],
    dca: _DcaProcessor,
    is_running: Callable[[], bool],
    get_config: Callable[[], dict[str, Any] | None],
    logger: Any,
) -> None:
    """Dispatch queued symbols to DCA, one pending payload per symbol.

    ``pop_pending_dca_payload`` releases the symbol before
    ``process_ticker_data`` is awaited, so a newer price for the same
    symbol can queue during the call. Exactly one ``task_done()`` is
    recorded per dequeued symbol, including missing payloads, handled
    errors and cancellation; unexpected exceptions propagate to worker
    supervision.
    """
    while is_running():
        symbol = None
        try:
            symbol = await queue.get()
            ticker_price = pop_pending_dca_payload(
                symbol,
                pending_payloads=pending_payloads,
                queued_symbols=queued_symbols,
            )
            if ticker_price is None:
                continue
            await dca.process_ticker_data(ticker_price, get_config())
        except asyncio.CancelledError:
            break
        except (RuntimeError, TypeError, ValueError, OSError) as e:
            # Known runtime failures are logged and the worker keeps going.
            logger.error("Error processing DCA queue: %s", e, exc_info=True)
        finally:
            if symbol is not None:
                queue.task_done()


async def process_ohlcv_queue(
    *,
    queue: asyncio.Queue[Any],
    is_running: Callable[[], bool],
    flush_interval: float,
    batch_size: int,
    logger: Any,
) -> None:
    """Batch closed-candle payloads and flush them on size or idle timeout.

    Each queue read waits at most ``flush_interval`` seconds, so
    continuous arrivals below ``batch_size`` reset the wait and a
    timeout flushes only what has accumulated. The buffer is local to
    this worker; when the loop ends (including cancellation during a
    pending read) any partial batch is flushed once more.
    """
    buffer: list[dict] = []
    while is_running():
        try:
            item = await asyncio.wait_for(queue.get(), timeout=flush_interval)
            buffer.append(item)
            if len(buffer) >= batch_size:
                await flush_ohlcv_buffer(buffer, logger=logger)
        except asyncio.TimeoutError:
            if buffer:
                await flush_ohlcv_buffer(buffer, logger=logger)
        except asyncio.CancelledError:
            break
        except (RuntimeError, TypeError, ValueError) as e:
            # Broad catch keeps OHLCV writer alive.
            logger.error("Error processing OHLCV queue: %s", e, exc_info=True)

    if buffer:
        await flush_ohlcv_buffer(buffer, logger=logger)


async def flush_ohlcv_buffer(buffer: list[dict], *, logger: Any) -> None:
    """Write one accumulated OHLCV batch, clearing it before the write.

    The buffer is copied and cleared before any row is built, so a
    write failure (or cancellation during the write) cannot replay the
    same batch through the final flush.
    """
    if not buffer:
        return
    payloads = list(buffer)
    buffer.clear()
    try:
        rows = [model.Tickers(**payload) for payload in payloads]
        await run_sqlite_write_with_retry(
            lambda: model.Tickers.bulk_create(rows),
            f"bulk write OHLCV batch ({len(rows)} rows)",
        )
    except (RuntimeError, TypeError, ValueError) as e:
        # Broad catch prevents write failures from crashing the worker.
        logger.error("Error writing OHLCV batch: %s", e, exc_info=True)
