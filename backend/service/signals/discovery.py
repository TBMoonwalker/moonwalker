"""Discovery of signal plugin modules under ``backend/signals/``.

Standard-library only, and independent of :mod:`service.signals.runner`
(which imports Config): importing this module loads no plugin, starts no
worker and performs no scan. The scan runs only when
:func:`discover_signal_plugins` is called.
"""

from __future__ import annotations

import os
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]


def discover_signal_plugins(
    directory: str | Path | None = None,
    *,
    sort: bool = True,
) -> list[str]:
    """Return the sorted stems of Python modules in the plugin directory.

    Args:
        directory: The plugin directory to scan. When omitted, the scan
            is anchored to ``backend/signals/`` relative to this module,
            independent of the process working directory.
        sort: Whether to sort the stems alphabetically. Default is True.

    Returns:
        List of plugin names (without ``.py`` extension) found recursively,
        excluding ``__init__.py``, non-Python files, hidden directories
        and ``__pycache__`` directories.

    Raises:
        ValueError: If the specified path is not a valid directory.
        IOError: If an error occurs while reading the directory.
    """
    directory_path = (
        Path(directory) if directory is not None else BACKEND_ROOT / "signals"
    )
    if not directory_path.is_dir():
        raise ValueError(
            f"The specified path '{directory_path}' is not a valid directory."
        )

    # Get all file paths matching the pattern
    try:
        all_files = []
        for root, dirs, files in os.walk(directory_path):
            # Exclude certain directories
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "__pycache__"]
            for file in files:
                if not file.endswith(".py") or file == "__init__.py":
                    continue
                full_path = os.path.join(root, file)
                if os.path.isfile(full_path):
                    all_files.append(full_path)
    except OSError as exc:
        raise IOError(f"An error occurred while reading the directory: {str(exc)}")

    # Extract just the filenames
    filenames = [os.path.splitext(os.path.basename(file))[0] for file in all_files]

    # Sort if requested
    if sort:
        filenames.sort()

    return filenames
