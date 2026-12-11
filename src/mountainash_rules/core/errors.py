"""Errors raised by strategy definitions."""

from __future__ import annotations


class StrategyError(ValueError):
    """Raised when a strategy definition cannot interpret an authored rule value.

    ``decision_table`` re-raises it as ``DecisionTableError`` at its boundary.
    """
