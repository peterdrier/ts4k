"""Adversarial normalization corpus: compression bounds + must-survive facts.

Fixtures live in ``tests/fixtures/normalize_corpus/``.  Every case must keep
its anchors and drop its quoted duplicates / boilerplate, and its output must
stay within its category's size ratio (normalized chars / raw chars).

Print the measured ratios with::

    python tests/test_normalize_corpus.py
"""

from __future__ import annotations

import functools
import re

import pytest

from fixtures.normalize_corpus import CASES
from ts4k.core.normalize import normalize

# category -> (max ratio for any one case, max ratio for the category total)
# Set just above what the normalizer achieves; a failure means output grew.
RATIO_BOUNDS = {
    "reply_plain": (0.55, 0.31),
    "reply_html": (0.19, 0.15),
    "tables": (0.83, 0.11),
    "invites": (1.0, 0.84),  # forwards and .ics text are all payload
    "intl": (0.69, 0.29),
    "broken": (1.0, 0.24),
    "inline_images": (0.28, 0.12),
    "whatsapp": (1.0, 1.0),  # plain chat text: nothing to remove, nothing added
}


@functools.cache
def _out(raw: str) -> str:
    return normalize(raw)


def _squash(text: str) -> str:
    """Collapse runs of spaces/tabs and trailing blanks; newlines stay significant."""
    return re.sub(r"[ \t]+", " ", re.sub(r"[ \t]*\n[ \t]*", "\n", text))


def _params():
    for case in CASES:
        marks = [pytest.mark.xfail(strict=True, reason=case.xfail)] if case.xfail else []
        yield pytest.param(case, id=case.id, marks=marks)


def _ratios(category: str) -> list[tuple[str, int, int]]:
    return [(c.id, len(_out(c.raw)), len(c.raw)) for c in CASES if c.category == category]


def test_corpus_size_and_uniqueness():
    assert len(CASES) >= 200
    assert len({c.id for c in CASES}) == len(CASES)
    assert len({c.raw for c in CASES}) == len(CASES)
    assert {c.category for c in CASES} == set(RATIO_BOUNDS)


@pytest.mark.parametrize("case", list(_params()))
def test_facts_survive_and_noise_goes(case):
    out = _squash(_out(case.raw))
    lost = [a for a in case.keep if _squash(a) not in out]
    left = [d for d in case.drop if _squash(d) in out]
    assert not lost, f"anchors lost: {lost}\n--- output ---\n{out}"
    assert not left, f"should be gone: {left}\n--- output ---\n{out}"


def test_readable_mode_keeps_facts_too():
    """Readable mode shares the reply/signature logic; tables render differently."""

    def flat(text: str) -> str:
        return " ".join(re.sub(r"[*_\\]", "", text).split())

    failures = []
    for case in CASES:
        if case.xfail:
            continue
        out = flat(normalize(case.raw, mode="readable"))
        lost = [a for a in case.keep if "|" not in a and flat(a) not in out]
        left = [d for d in case.drop if not d.startswith("<") and flat(d) in out]
        if lost or left:
            failures.append((case.id, lost, left))
    assert not failures


@pytest.mark.parametrize("category", sorted(RATIO_BOUNDS))
def test_compression_ratio(category):
    per_case, total = RATIO_BOUNDS[category]
    rows = _ratios(category)
    over = [f"{cid}: {n / raw:.3f}" for cid, n, raw in rows if n / raw > per_case]
    assert not over, f"over the per-case bound {per_case}: {over}"
    measured = sum(n for _, n, _ in rows) / sum(raw for _, _, raw in rows)
    assert measured <= total, f"{category} total ratio {measured:.3f} > {total}"


if __name__ == "__main__":
    for name in sorted(RATIO_BOUNDS):
        rows = _ratios(name)
        print(f"{name}: n={len(rows)} total={sum(n for _, n, _ in rows) / sum(r for *_, r in rows):.3f} "
              f"max={max(n / r for _, n, r in rows):.3f}")
