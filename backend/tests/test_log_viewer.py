import os
import subprocess
import sys
from pathlib import Path

import helper.logger
from service.operations.logs import DEFAULT_LOG_SOURCES, LogSource, LogViewerService

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent

_EXPECTED_SOURCES = [
    ("watcher", "Watcher"),
    ("exchange", "Exchange"),
    ("orders", "Orders"),
    ("signal", "Signal"),
    ("delisting_protection", "Delisting Protection"),
    ("monitoring", "Monitoring"),
    ("statistics", "Statistics"),
    ("dca", "DCA"),
    ("database", "Database"),
    ("housekeeper", "Housekeeper"),
    ("trades", "Trades"),
    ("data", "Data"),
    ("green_phase", "Green Phase"),
    ("autopilot", "Autopilot"),
    ("ath", "ATH"),
    ("filter", "Filter"),
    ("strategies", "Strategies"),
    ("config", "Config"),
    ("controller", "Controller"),
    ("run", "Run Output"),
]


_DISCOVERY_CODE = (
    "import helper.logger\n"
    "from service.operations.logs import DEFAULT_LOG_SOURCES\n"
    "for _source in DEFAULT_LOG_SOURCES:\n"
    "    print(_source.source + '\\t' + _source.label + '\\t' + str(_source.path))\n"
    "print('LOG_DIR\\t' + str(helper.logger.LOG_DIR))\n"
    "print('REPO_ROOT\\t' + str(helper.logger.REPO_ROOT))\n"
)


def _discovery_probe(cwd: Path, log_dir: str | None) -> list[tuple[str, str, Path]]:
    """Import the real log sources in a fresh process from an unrelated CWD."""
    env = {**os.environ, "PYTHONPATH": str(BACKEND_DIR)}
    env.pop("PYTHONOPTIMIZE", None)
    if log_dir is None:
        env.pop("MOONWALKER_LOG_DIR", None)
    else:
        env["MOONWALKER_LOG_DIR"] = log_dir
    result = subprocess.run(
        [sys.executable, "-c", _DISCOVERY_CODE],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd),
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 22, result.stdout
    sources = [
        (name, label, Path(path))
        for name, label, path in (line.split("\t") for line in lines[:20])
    ]
    assert sources[-1][0] == "run"
    return sources


def _build_service(log_path: Path) -> LogViewerService:
    return LogViewerService(
        (
            LogSource("watcher", "Watcher", log_path),
            LogSource("missing", "Missing", log_path.parent / "missing.log"),
        )
    )


def test_default_log_sources_keep_names_labels_and_anchor_run_to_repo_root() -> None:
    """All 20 real sources keep names/labels; only ``run`` leaves LOG_DIR."""
    assert [(s.source, s.label) for s in DEFAULT_LOG_SOURCES] == _EXPECTED_SOURCES
    assert helper.logger.REPO_ROOT == REPO_ROOT
    for source in DEFAULT_LOG_SOURCES:
        if source.source == "run":
            assert source.path == REPO_ROOT / "run.log"
        else:
            assert source.path.parent == helper.logger.LOG_DIR
            assert source.path.name == f"{source.source}.log"
    assert len(DEFAULT_LOG_SOURCES) == 20


def test_default_log_sources_discovery_with_log_dir_override(tmp_path: Path) -> None:
    """With MOONWALKER_LOG_DIR set, the 19 sources follow it; run.log does not."""
    override = tmp_path / "custom-logs"
    sources = _discovery_probe(tmp_path, str(override))
    assert [(name, label) for name, label, _ in sources] == _EXPECTED_SOURCES
    for name, _label, path in sources:
        if name == "run":
            assert path == REPO_ROOT / "run.log"
        else:
            assert path == override.resolve() / path.name


def test_default_log_sources_discovery_without_log_dir_override(tmp_path: Path) -> None:
    """Without the override, sources anchor under backend/logs from any CWD."""
    sources = _discovery_probe(tmp_path, None)
    assert [(name, label) for name, label, _ in sources] == _EXPECTED_SOURCES
    for name, _label, path in sources:
        if name == "run":
            assert path == REPO_ROOT / "run.log"
        else:
            assert path.parent == REPO_ROOT / "backend" / "logs"


# Value: protects=LogViewerService() with no arguments (the construction
#     runtime_services uses) serves exactly the 20 default sources;
#     fails_when=the __init__ default stops binding DEFAULT_LOG_SOURCES
#     (empty or partial tuple), which every explicit-tuple test would miss;
#     why_new=all existing service tests inject an explicit LogSource tuple;
#     seam=none (in-process construction); no_claim=file availability or
#     contents, which depend on the ambient MOONWALKER_LOG_DIR.
def test_log_viewer_default_construction_uses_all_default_sources() -> None:
    """Default construction lists all 20 default sources, in order."""
    listed = LogViewerService().list_sources()
    assert [(entry["source"], entry["label"]) for entry in listed] == (
        _EXPECTED_SOURCES
    )
    assert len(listed) == 20


# Value: protects=a whitespace-only MOONWALKER_LOG_DIR falls back to
#     REPO_ROOT/backend/logs instead of becoming a literal directory;
#     fails_when=_resolve_log_dir drops its strip/empty check, so the
#     19 sources resolve under a directory named by the whitespace;
#     why_new=discovery coverage only exercised the override set and unset,
#     not the whitespace-only input class;
#     seam=none (fresh-process import probe from an unrelated CWD);
#     no_claim=non-empty override expansion or resolution.
def test_default_log_sources_discovery_with_whitespace_log_dir_override(
    tmp_path: Path,
) -> None:
    """Whitespace-only override behaves like no override at all."""
    sources = _discovery_probe(tmp_path, "   ")
    assert [(name, label) for name, label, _ in sources] == _EXPECTED_SOURCES
    for name, _label, path in sources:
        if name == "run":
            assert path == REPO_ROOT / "run.log"
        else:
            assert path.parent == REPO_ROOT / "backend" / "logs"


def test_log_viewer_lists_allowlisted_sources_with_availability(tmp_path: Path) -> None:
    log_path = tmp_path / "watcher.log"
    log_path.write_text("2026-03-19 - INFO - watcher : started\n", encoding="utf-8")

    service = _build_service(log_path)

    assert service.list_sources() == [
        {"source": "watcher", "label": "Watcher", "available": True},
        {"source": "missing", "label": "Missing", "available": False},
    ]


def test_log_viewer_reads_latest_complete_lines_only(tmp_path: Path) -> None:
    log_path = tmp_path / "watcher.log"
    log_path.write_text(
        "2026-03-19 - INFO - watcher : line 1\n"
        "2026-03-19 - INFO - watcher : line 2\n"
        "2026-03-19 - INFO - watcher : partial",
        encoding="utf-8",
    )

    result = _build_service(log_path).read_source("watcher", limit=10)

    assert result.lines == [
        "2026-03-19 - INFO - watcher : line 1",
        "2026-03-19 - INFO - watcher : line 2",
    ]
    assert result.cursor < log_path.stat().st_size
    assert result.oldest_cursor == 0
    assert result.has_more_before is False


def test_log_viewer_reads_incremental_updates_without_consuming_partial_lines(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "watcher.log"
    log_path.write_text(
        "2026-03-19 - INFO - watcher : first\n",
        encoding="utf-8",
    )
    service = _build_service(log_path)
    initial = service.read_source("watcher", limit=10)

    with log_path.open("a", encoding="utf-8") as file_handle:
        file_handle.write("2026-03-19 - INFO - watcher : second\n")
        file_handle.write("2026-03-19 - INFO - watcher : third")

    update = service.read_source("watcher", cursor=initial.cursor, limit=10)
    assert update.lines == ["2026-03-19 - INFO - watcher : second"]

    with log_path.open("a", encoding="utf-8") as file_handle:
        file_handle.write(" completed\n")

    update_after_completion = service.read_source(
        "watcher", cursor=update.cursor, limit=10
    )
    assert update_after_completion.lines == [
        "2026-03-19 - INFO - watcher : third completed"
    ]


def test_log_viewer_supports_backfill_and_more_before_state(tmp_path: Path) -> None:
    log_path = tmp_path / "watcher.log"
    log_path.write_text(
        "".join(
            f"2026-03-19 - INFO - watcher : line {index}\n" for index in range(1, 7)
        ),
        encoding="utf-8",
    )
    service = _build_service(log_path)

    latest = service.read_source("watcher", limit=2)
    older = service.read_source("watcher", before=latest.oldest_cursor, limit=2)

    assert latest.lines == [
        "2026-03-19 - INFO - watcher : line 5",
        "2026-03-19 - INFO - watcher : line 6",
    ]
    assert older.lines == [
        "2026-03-19 - INFO - watcher : line 3",
        "2026-03-19 - INFO - watcher : line 4",
    ]
    assert older.has_more_before is True


def test_log_viewer_marks_rotation_when_cursor_is_past_current_file_size(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "watcher.log"
    log_path.write_text(
        "2026-03-19 - INFO - watcher : before rotate\n",
        encoding="utf-8",
    )
    service = _build_service(log_path)
    initial = service.read_source("watcher", limit=10)

    log_path.write_text(
        "2026-03-19 - INFO - watcher : after rotate\n",
        encoding="utf-8",
    )

    rotated = service.read_source("watcher", cursor=initial.cursor + 100, limit=10)
    assert rotated.rotated is True
    assert rotated.lines == ["2026-03-19 - INFO - watcher : after rotate"]


def test_log_viewer_returns_empty_payload_for_known_missing_source(
    tmp_path: Path,
) -> None:
    service = _build_service(tmp_path / "watcher.log")

    result = service.read_source("missing", limit=10)

    assert result.available is False
    assert result.lines == []
    assert result.cursor == 0


def test_log_viewer_resolves_download_path_for_existing_source(tmp_path: Path) -> None:
    log_path = tmp_path / "watcher.log"
    log_path.write_text("2026-03-19 - INFO - watcher : download\n", encoding="utf-8")
    service = _build_service(log_path)

    source, resolved_path = service.get_download_path("watcher")

    assert source.source == "watcher"
    assert resolved_path == log_path


def test_log_viewer_rejects_download_for_missing_file(tmp_path: Path) -> None:
    service = _build_service(tmp_path / "watcher.log")

    try:
        service.get_download_path("missing")
    except FileNotFoundError as exc:
        assert "missing" in str(exc)
    else:
        raise AssertionError("Expected FileNotFoundError for missing log source")
