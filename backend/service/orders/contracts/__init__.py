"""Mode-neutral order contracts: lifecycle routing, payloads, and persistence.

This subpackage owns the contract boundary of the orders context: the
lifecycle mutation/snapshot/routing vocabulary, the order flow helpers
(requests, intents, payloads and close context, consolidated in Phase 6c
into ``flow`` with the dependency-free symbol normalizer in ``symbols``),
the operator mutation-result contract, and the persistence records that
bind order writes to the trade ledger. It is consumed across contexts
through deep module paths (the context-root lazy surface in
``service/orders/__init__.py`` curates the cross-context entry point
classes); the dependency arrows stay guard-tested in
backend/tests/test_context_dependency_guards.py. Phase 6 consolidation
here follows the coverage-preservation policy: modules carrying
different pinned coverage floors are not merged.
"""
