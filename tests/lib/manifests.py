"""Pure Kubernetes YAML manifest parsing and quantity helpers."""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

_MEMORY_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|K|M|G|T)?")

_MEMORY_TO_GI: dict[str, Decimal] = {
    "": Decimal(1) / Decimal(1024**3),
    "Ki": Decimal(1) / Decimal(1024**2),
    "Mi": Decimal(1) / Decimal(1024),
    "Gi": Decimal(1),
    "Ti": Decimal(1024),
    "K": Decimal(1000) / Decimal(1024**3),
    "M": Decimal(1000**2) / Decimal(1024**3),
    "G": Decimal(1000**3) / Decimal(1024**3),
    "T": Decimal(1000**4) / Decimal(1024**3),
}


def load_yaml_docs(path: Path) -> list[dict[str, Any]]:
    """Load all non-empty YAML mapping documents from a manifest file.

    Args:
        path: Path to the multi-document YAML manifest.

    Returns:
        List of parsed Kubernetes manifest dictionaries.
    """
    with path.open("r", encoding="utf-8") as fh:
        return [doc for doc in yaml.safe_load_all(fh) if isinstance(doc, dict)]


def parse_k8s_memory_gi(val: object) -> Decimal | None:
    """Convert a Kubernetes memory quantity into GiB.

    Args:
        val: Raw quantity value (e.g., `'2Gi'`, `'512Mi'`, `'1Ti'`).

    Returns:
        Decimal value in GiB, or None if `val` is None or unparseable.
    """
    if val is None:
        return None
    match = _MEMORY_RE.fullmatch(str(val).strip())
    if not match:
        return None
    number = Decimal(match.group(1))
    unit = match.group(2) or ""
    return number * _MEMORY_TO_GI[unit]


def extract_flag_value(args: Sequence[object] | None, flag: str) -> str | None:
    """Extract a CLI flag value from `['--flag', 'val']` or `['--flag=val']`.

    Args:
        args: Container command/args list to inspect.
        flag: Exact flag name including leading dashes.

    Returns:
        String value associated with `flag`, or None if not present.
    """
    if not args:
        return None
    items = [str(a) for a in args]
    prefix = f"{flag}="
    for idx, item in enumerate(items):
        if item == flag and idx + 1 < len(items):
            return items[idx + 1]
        if item.startswith(prefix):
            return item.split("=", 1)[1]
    return None


def has_exact_toleration(
    tolerations: Sequence[dict[str, Any]] | None,
    *,
    key: str,
    operator: str,
    value: str,
    effect: str,
) -> bool:
    """Check whether a Pod tolerations list contains an exact matching entry.

    Args:
        tolerations: List of toleration dicts from a Pod spec.
        key: Expected toleration key.
        operator: Expected toleration operator (e.g., `'Equal'`).
        value: Expected toleration value.
        effect: Expected taint effect (e.g., `'NoExecute'`).

    Returns:
        True if an entry matches all four fields exactly, otherwise False.
    """
    for entry in tolerations or []:
        if (
            entry.get("key") == key
            and entry.get("operator") == operator
            and entry.get("value") == value
            and entry.get("effect") == effect
        ):
            return True
    return False


def nested_get(mapping: dict[str, Any], path: Sequence[str]) -> dict[str, Any]:
    """Traverse nested dictionaries by key path, returning an empty dict if missing.

    Args:
        mapping: Root dictionary to traverse.
        path: Sequence of nested keys.

    Returns:
        Target dictionary at `path`, or an empty dict if any segment is missing
        or not a dict.
    """
    current: Any = mapping
    for key in path:
        if not isinstance(current, dict):
            return {}
        current = current.get(key)
    return current if isinstance(current, dict) else {}
