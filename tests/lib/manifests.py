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
    """Load all non-empty YAML mapping documents from a manifest file."""
    with path.open("r", encoding="utf-8") as fh:
        return [doc for doc in yaml.safe_load_all(fh) if isinstance(doc, dict)]


def parse_k8s_memory_gi(val: object) -> Decimal | None:
    """Convert a Kubernetes memory quantity (e.g. '2Gi', '512Mi') into GiB."""
    if val is None:
        return None
    match = _MEMORY_RE.fullmatch(str(val).strip())
    if not match:
        return None
    number = Decimal(match.group(1))
    unit = match.group(2) or ""
    return number * _MEMORY_TO_GI[unit]


def extract_flag_value(args: Sequence[object] | None, flag: str) -> str | None:
    """Extract a CLI flag value from ['--flag', 'val'] or ['--flag=val']."""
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
    """Return True if tolerations contains an exact matching entry."""
    for entry in tolerations or []:
        if (
            entry.get("key") == key
            and entry.get("operator") == operator
            and entry.get("value") == value
            and entry.get("effect") == effect
        ):
            return True
    return False
