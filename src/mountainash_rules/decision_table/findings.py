"""The finding value shared by every layer-1 check."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal


@dataclass(frozen=True, order=True)
class Finding:
    """One deterministic authored-data contract finding."""

    kind: str
    severity: Literal["error", "warning"]
    detail: str
    rule_uuids: tuple[Any, ...] = ()
