"""Capital allocation, admission and risk gates for buy exposure.

This subpackage owns the admission boundary of the orders context: the
global capital budget (reservation state in ``capital_budget.py``), the
pure budget calculations behind it (``capital_budget_logic.py``), the
shared trading-pause controls (``trading_controls.py``), and the
delisting protection gate (``delisting_protection.py``). Budget
calculations stay separate from budget state; Phase 6 evaluates
consolidation under the coverage-preservation policy. It is consumed
across contexts through deep module paths (the context-root lazy surface
in ``service/orders/__init__.py`` curates the cross-context entry point
classes); the dependency arrows stay guard-tested in
backend/tests/test_context_dependency_guards.py.
"""
