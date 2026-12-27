"""AI Trust subpackage (internal to the autopilot context).

Import-safe by design: this module imports nothing, so importing
``service.autopilot.trust`` loads no member module. Callers reach AI
Trust through the lazy ``service.autopilot`` public surface; the
``trust`` member modules serve internal arrows, tests, and guards only
(backend/tests/test_autopilot_package_guards.py).
"""
