"""Durable placement intents: journal, workflow, reconciliation, repair.

This subpackage owns the placement durability boundary of the orders
context. It may import the exchange transport (``service.orders.exchange``);
the reverse direction is forbidden and guard-tested
(backend/tests/test_context_dependency_guards.py).
"""
