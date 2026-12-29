"""Mode-neutral order contracts: lifecycle routing, payloads, and persistence.

This subpackage owns the contract boundary of the orders context: the
lifecycle mutation/snapshot/routing vocabulary, the order flow helpers
(requests, intents, payloads and close context, consolidated in Phase 6c
into ``flow`` with the dependency-free symbol normalizer in ``symbols``),
the operator mutation-result contract, and ``persistence`` (Phase 6d:
the persistence records and the transactional write helpers consolidated
into one module; ``flow`` references its record types only under
``TYPE_CHECKING`` so importing flow does not load the write boundary).
It is consumed across contexts through deep module paths (the
context-root lazy surface in ``service/orders/__init__.py`` curates the
cross-context entry point classes); the dependency arrows stay
guard-tested in backend/tests/test_context_dependency_guards.py. Phase 6
consolidation here follows the coverage-preservation policy: modules
carrying different pinned coverage floors are not merged.
"""
