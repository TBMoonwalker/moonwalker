"""Tests for the signals-owned plugin directory scan (Phase 6k).

Value: protects=``service.signals.discovery.discover_signal_plugins`` from
    drifting from the scan ``Config`` used to own: recursion, sorted
    duplicate stems, hidden/``__pycache__`` exclusion, ``__init__`` and
    non-Python exclusion, the invalid-directory error, wrapped ``OSError``
    and propagation of unexpected exceptions;
fails_when=the scan reverts to a ``Config`` private method, stops being
    anchored to ``backend/signals/``, or starts importing plugins;
seam=temporary directory trees plus ``os.walk`` patches retargeted to the
    new owner module;
no_claim=plugin loading or supervision (covered by the runner tests).
"""

from __future__ import annotations

from pathlib import Path

import pytest
import service.signals.discovery as discovery_module
from service.signals import discover_signal_plugins


def _write(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# plugin\n", encoding="utf-8")


def test_discover_signal_plugins_uses_backend_signals_from_any_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default anchor is backend/signals/, not the working directory."""
    monkeypatch.chdir(tmp_path)
    assert discover_signal_plugins() == [
        "asap",
        "csv_signal",
        "sym_signals",
        "websocket_signal",
    ]


def test_discover_signal_plugins_anchors_to_module_backend_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-anchoring BACKEND_ROOT moves the default scan with it."""
    tree = tmp_path / "signals"
    _write(tree / "anchored_plugin.py")
    monkeypatch.setattr(discovery_module, "BACKEND_ROOT", tmp_path)
    assert discover_signal_plugins() == ["anchored_plugin"]


def test_discover_signal_plugins_scans_recursively_sorted_with_duplicates(
    tmp_path: Path,
) -> None:
    """Nested stems are kept, sorted, and duplicates are not deduplicated."""
    _write(tmp_path / "zebra.py")
    _write(tmp_path / "alpha.py")
    _write(tmp_path / "nested" / "beta.py")
    _write(tmp_path / "nested" / "alpha.py")
    _write(tmp_path / "nested" / "deeper" / "gamma.py")
    assert discover_signal_plugins(tmp_path) == [
        "alpha",
        "alpha",
        "beta",
        "gamma",
        "zebra",
    ]


def test_discover_signal_plugins_skips_hidden_pycache_init_and_non_python(
    tmp_path: Path,
) -> None:
    """Hidden directories, __pycache__, __init__.py and non-.py files are skipped."""
    _write(tmp_path / "visible.py")
    _write(tmp_path / "__init__.py")
    _write(tmp_path / "notes.txt")
    _write(tmp_path / "README.md")
    _write(tmp_path / ".hidden" / "hidden_plugin.py")
    _write(tmp_path / "__pycache__" / "cached_plugin.py")
    _write(tmp_path / "nested" / ".hidden" / "nested_hidden.py")
    _write(tmp_path / "nested" / "__pycache__" / "nested_cached.py")
    assert discover_signal_plugins(str(tmp_path)) == ["visible"]


def test_discover_signal_plugins_sort_false_preserves_walk_order(
    tmp_path: Path,
) -> None:
    """sort=False returns the same stems without sorting them."""
    _write(tmp_path / "zebra.py")
    _write(tmp_path / "alpha.py")
    result = discover_signal_plugins(tmp_path, sort=False)
    assert sorted(result) == ["alpha", "zebra"]
    assert len(result) == 2


def test_discover_signal_plugins_skips_non_files_listed_by_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A .py name that is not a regular file contributes no stem."""

    def fake_walk(_root: object, *_args: object, **_kwargs: object):
        yield (str(tmp_path), [], ["ghost.py"])

    monkeypatch.setattr(discovery_module.os, "walk", fake_walk)
    assert discover_signal_plugins(tmp_path) == []


def test_discover_signal_plugins_rejects_invalid_directory(tmp_path: Path) -> None:
    """A missing path or a file path is a ValueError, not an empty list."""
    with pytest.raises(ValueError, match="not a valid directory"):
        discover_signal_plugins(tmp_path / "missing")
    _write(tmp_path / "a_file.py")
    with pytest.raises(ValueError, match="not a valid directory"):
        discover_signal_plugins(tmp_path / "a_file.py")


def test_discover_signal_plugins_wraps_oserror(monkeypatch: pytest.MonkeyPatch) -> None:
    """An OSError from the walk is wrapped as IOError with its message."""

    def fail_walk(*_args: object, **_kwargs: object) -> object:
        raise OSError("disk failure")

    monkeypatch.setattr(discovery_module.os, "walk", fail_walk)
    with pytest.raises(IOError, match="disk failure"):
        discover_signal_plugins()


def test_discover_signal_plugins_propagates_unexpected_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only OSError is wrapped; other walker failures propagate unchanged."""

    def fail_walk(*_args: object, **_kwargs: object) -> object:
        raise TypeError("unexpected walker bug")

    monkeypatch.setattr(discovery_module.os, "walk", fail_walk)
    with pytest.raises(TypeError, match="unexpected walker bug"):
        discover_signal_plugins()


def test_discover_signal_plugins_returns_a_fresh_list(tmp_path: Path) -> None:
    """Mutating one result must not affect the next scan."""
    _write(tmp_path / "only_plugin.py")
    first = discover_signal_plugins(tmp_path)
    first.append("mutated")
    assert discover_signal_plugins(tmp_path) == ["only_plugin"]
