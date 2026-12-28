"""Dependency-free symbol normalization for order contracts."""

from __future__ import annotations


def normalize_order_symbol(symbol: str) -> str:
    """Normalize symbol input into BASE/QUOTE format."""
    normalized = str(symbol or "").strip().upper().replace(" ", "")
    normalized = normalized.replace("_", "/")
    if "-" in normalized and "/" not in normalized:
        normalized = normalized.replace("-", "/")

    parts = normalized.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError("Invalid symbol. Use BASE/QUOTE format.")
    return f"{parts[0]}/{parts[1]}"
