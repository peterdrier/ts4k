"""Fixture record for the normalizer corpus. All content is synthetic."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Case:
    id: str
    category: str
    raw: str
    keep: tuple[str, ...]
    """Facts that must survive normalization (matched whitespace-insensitively)."""
    drop: tuple[str, ...] = ()
    """Text that must be gone (quoted duplicates, boilerplate, markup)."""
    xfail: str = ""
    """One-line reason when the loss is a deliberate design trade-off."""
