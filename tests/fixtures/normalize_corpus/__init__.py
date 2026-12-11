"""Adversarial normalization corpus (see tests/test_normalize_corpus.py)."""

from . import broken, inline_images, intl, invites, replies, tables, whatsapp
from .base import Case

CASES: list[Case] = [
    case
    for module in (replies, tables, invites, intl, broken, inline_images, whatsapp)
    for case in module.CASES
]
