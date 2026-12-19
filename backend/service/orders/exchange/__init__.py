"""Exchange transport: CCXT clients, managers, and order-evidence types.

This subpackage owns the exchange transport boundary of the orders
context. It must not import the placement durability subpackage
(``service.orders.placement``); the one-way placement -> exchange arrow
is guard-tested (backend/tests/test_context_dependency_guards.py).
"""
