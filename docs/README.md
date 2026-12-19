# Documentation

Moonwalker runs as a single-node, single-instance application. Multiple
dashboard clients can connect to that instance.

## Tutorials

- [Your first DCA deal: from signal to lifecycle](tutorial-first-dca-deal.md)
- [Compare accumulation strategies before starting a holding](tutorial-accumulation-backtest.md)

## Operator guides

- [Start, manage and close an accumulation holding](howto-operate-accumulation.md)
- [Recover an accumulation holding](howto-recover-accumulation.md)
- [Operate a Dynamic DCA trade manually](howto-operate-dca.md)
- [Control trading risk: pause, denylist, delisting, and going live](howto-risk-controls.md)
- [Diagnose missing or incomplete candle history](howto-diagnose-market-data.md)
- [Run and interpret a Dynamic DCA backtest](howto-backtest-dca.md)
- [Configuration and settings reference](configuration.md)
- [Expert safeguards and safety-order sizing](dynamic-so.md)
- [AI Trust local calibration](ai-trust.md)
- [Signal plugins](signals.md)
- [Strategy Builder](strategies.md)
- [Telegram monitoring](monitoring.md)
- [Operations, backups, logs, and dashboard streams](operations.md)
- [Deny a symbol from future entries](designs/denylist-symbol-from-open-trade.md)
- [Move accumulation coins to a hardware wallet](designs/accumulation-hardware-wallet-custody.md)
- [Manual orders in both trading modes](designs/manual-order-both-modes.md)

## API and reference

- [API and WebSocket reference](api.md)
- [Analytics and statistics reference](reference-analytics.md)
- [Durable placement intents and recovery](reference-placement-recovery.md)
- [Trade ledger data model](reference-trade-ledger.md)
- [Exchange service and placement guarantees](reference-exchange.md)
- [Capital budget: admission and reservation contract](reference-capital-budget.md)
- [Accumulation mode: setup, strategy, manual exits, recovery and replay](accumulation.md)

## Architecture explanations

- [Backend architecture: the map of Moonwalker's Python side](explanation-backend-architecture.md)
- [Backend target architecture: bounded contexts and the migration plan](designs/backend-target-architecture.md)
- [How a ticker becomes a DCA order](explanation-dca-trading.md)
- [How market data flows: tickers, candles, and the watcher](explanation-market-data.md)
- [Signal admission and entry sizing](explanation-signal-admission.md)
- [Autopilot Memory: how symbol trust is learned](explanation-autopilot-memory.md)
- [Why accumulation has its own lifecycle](explanation-accumulation-lifecycle.md)
- [Frontend architecture: views, stores, and the live-data contract](explanation-frontend-architecture.md)
- [Dashboard history loading](designs/delta-loading.md)

## Developer documentation

- [Developer documentation, architecture ownership, and documentation policy](development.md)
- [How to add and recover a schema migration](howto-add-migrations.md)
- [Dependency management and supply-chain policy](dependencies.md)
- [Update dependencies after supply-chain review](howto-update-dependencies.md)
- [Product record](../PRODUCT.md)
- [Design system](../DESIGN.md)
- [Project backlog](../TODOS.md)
- [Completed-work archive](../TODOS-archive.md)
- [Release notes](../CHANGELOG.md)

This index describes maintained documentation. Temporary agent plans and local
audit reports are archived separately; their durable decisions and outstanding
work are retained in the developer notes and backlog.


For shared exchange execution ownership, see [development](development.md#shared-order-execution-ownership).
The [accumulation lifecycle](explanation-accumulation-lifecycle.md) explains the
mode-specific accounting boundary and CSV purchase history; the
[API reference](api.md) documents the additive trade-history fields.