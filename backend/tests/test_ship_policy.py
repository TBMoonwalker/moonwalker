"""Tests for the repository ship-policy file read by /gstack-ship.

Value: protects=the ship-policy file stays parseable JSON with bump inside the gstack enum and a min_gstack_version floor under bump=never; fails_when=an edit corrupts the JSON, sets bump outside patch/ask/never, or drops the floor while bump=never; why_new=no other test reads the policy file and gstack-ship-policy validate runs only during a ship, never in CI; seam=none; no_claim=gstack's own acceptance of the floor value (shape asserted here; schema enforced by the gstack tool).
"""

from __future__ import annotations

import json
from pathlib import Path

_POLICY_PATH = Path(__file__).resolve().parents[2] / ".gstack" / "ship-policy.json"
_BUMP_LEVELS = frozenset({"patch", "ask", "never"})


def _load_ship_policy() -> dict[str, object]:
    """Load the repo ship policy the way /gstack-ship reads it on the base branch."""
    with _POLICY_PATH.open(encoding="utf-8") as handle:
        loaded = json.load(handle)
    assert isinstance(loaded, dict)
    return loaded


def test_ship_policy_declares_a_known_bump_level() -> None:
    """The bump level must stay inside the enum /gstack-ship understands."""
    policy = _load_ship_policy()
    assert policy.get("bump") in _BUMP_LEVELS


def test_ship_policy_never_bump_pins_a_minimum_gstack_version() -> None:
    """bump=never must carry a floor so older gstack refuses it by name."""
    policy = _load_ship_policy()
    if policy.get("bump") == "never":
        floor = policy.get("min_gstack_version")
        assert isinstance(floor, str)
        assert floor
