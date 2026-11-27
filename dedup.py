# dedup.py
"""
Cross-source headline de-duplication.

The same story typically arrives from several feeds within seconds
("Fed holds rates" from the Fed, CNBC, Yahoo and a Google News query). The
Deduper keeps a bounded rolling window of recent headlines and, when a new
headline is a fuzzy match of one already seen, merges it into the first one
and records the confirmation instead of letting it through a second time.

Similarity is a token-set Jaccard score, with containment and difflib
fallbacks, plus a numeric guard so "CPI 0.4%" never merges with "CPI 0.3%".
"""

import os
import re
import time
from collections import deque
from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Callable, Deque, FrozenSet, Optional

if TYPE_CHECKING:  # avoid a runtime import cycle with ingestion.py
    from ingestion import Headline

STOPWORDS = frozenset("""
a an the and or of to in on at for by with from as is are was were be been it its this that these those
after before over under into amid says say said will would could may might has have had not but
us u.s. new now just than vs per via up down
""".split())

# Trailing " - Publisher" / " | Publisher" attribution (Google News, Yahoo, ...)
_SUFFIX = re.compile(r"\s+[-–—|]\s+[^-–—|]{2,40}$")
# Leading "BREAKING:", "Fed's Powell:" style labels are kept (they carry content);
# only pure wire labels are removed.
_PREFIX = re.compile(r"^(breaking|just in|update\s*\d*|alert|exclusive|watch|live)\s*[:\-|]\s*", re.I)
_PUNCT = re.compile(r"[^\w%.$]+", re.UNICODE)
_HAS_DIGIT = re.compile(r"\d")


def normalize(title: str) -> str:
    t = (title or "").strip()
    t = _PREFIX.sub("", t)
    t = _SUFFIX.sub("", t)
    t = t.lower().replace("’", "'").replace("'s ", " ")
    t = _PUNCT.sub(" ", t)
    return re.sub(r"\s+", " ", t).strip(" .")


def _stem(tok: str) -> str:
    if len(tok) > 3 and tok.endswith("s") and not tok.endswith("ss"):
        return tok[:-1]
    return tok


def tokenize(title: str) -> FrozenSet[str]:
    toks = []
    for raw in normalize(title).split():
        raw = raw.strip(".")
        if not raw or raw in STOPWORDS:
            continue
        toks.append(_stem(raw))
    return frozenset(toks)


def similarity(a_norm: str, a_tok: FrozenSet[str], b_norm: str, b_tok: FrozenSet[str]) -> float:
    """Similarity in [0, 1] between two normalised headlines."""
    if not a_tok or not b_tok:
        return 0.0

    # Numeric guard: different figures mean different stories.
    a_num = {t for t in a_tok if _HAS_DIGIT.search(t)}
    b_num = {t for t in b_tok if _HAS_DIGIT.search(t)}
    if a_num and b_num and not (a_num & b_num):
        return 0.0

    inter = len(a_tok & b_tok)
    union = len(a_tok | b_tok)
    jaccard = inter / union if union else 0.0

    best = jaccard
    smaller = min(len(a_tok), len(b_tok))
    if smaller >= 4:
        containment = inter / smaller
        if containment >= 0.9:
            best = max(best, 0.9 * containment)
    if best < 0.9 and a_norm and b_norm:
        ratio = SequenceMatcher(None, a_norm, b_norm).ratio()
        best = max(best, ratio)
    return best


def combined_reliability(values) -> float:
    """Noisy-OR of independent source reliabilities (more sources, more certainty)."""
    p_wrong = 1.0
    for v in values:
        p_wrong *= (1.0 - max(0.0, min(1.0, v)))
    return round(1.0 - p_wrong, 4)


class _Entry:
    __slots__ = ("headline", "norm", "tokens", "ts", "reliabilities")

    def __init__(self, headline: "Headline", norm: str, tokens: FrozenSet[str], ts: float):
        self.headline = headline
        self.norm = norm
        self.tokens = tokens
        self.ts = ts
        self.reliabilities = {headline.source_id or headline.source: headline.reliability}


class Deduper:
    """Rolling-window fuzzy deduper with bounded memory."""

    def __init__(self, window_sec: float = 600.0, threshold: float = 0.62,
                 max_items: int = 500, clock: Callable[[], float] = time.monotonic):
        if not (0.0 < threshold <= 1.0):
            raise ValueError("threshold must be in (0, 1]")
        self.window_sec = window_sec
        self.threshold = threshold
        self.max_items = max_items
        self._clock = clock
        self._entries: Deque[_Entry] = deque()
        self.duplicates_merged = 0
        self.last_changed = False     # did the most recent merge alter the first headline?

    @classmethod
    def from_env(cls) -> "Deduper":
        return cls(
            window_sec=float(os.getenv("SQUAWK_DEDUP_WINDOW_SEC", "600")),
            threshold=float(os.getenv("SQUAWK_DEDUP_THRESHOLD", "0.62")),
        )

    def __len__(self) -> int:
        return len(self._entries)

    def _expire(self, now: float):
        cutoff = now - self.window_sec
        while self._entries and self._entries[0].ts < cutoff:
            self._entries.popleft()

    def check(self, headline: "Headline", now: Optional[float] = None) -> Optional["Headline"]:
        """
        Register `headline`. Returns None when it is a new story, or the
        previously seen Headline it was merged into when it is a duplicate.
        """
        now = self._clock() if now is None else now
        self._expire(now)

        norm = normalize(headline.title)
        toks = tokenize(headline.title)

        best: Optional[_Entry] = None
        best_score = 0.0
        for entry in self._entries:
            if entry.headline.id == headline.id:
                best, best_score = entry, 1.0
                break
            score = similarity(norm, toks, entry.norm, entry.tokens)
            if score >= self.threshold and score > best_score:
                best, best_score = entry, score

        if best is None:
            self._entries.append(_Entry(headline, norm, toks, now))
            while len(self._entries) > self.max_items:
                self._entries.popleft()
            return None

        self.last_changed = self._merge(best, headline)
        self.duplicates_merged += 1
        return best.headline

    @staticmethod
    def _merge(entry: _Entry, dup: "Headline") -> bool:
        first = entry.headline
        changed = False
        sid = dup.source_id or dup.source
        if sid not in entry.reliabilities:
            entry.reliabilities[sid] = dup.reliability
            first.confirmation_sources.append(sid)
            first.confirmations = len(first.confirmation_sources)
            first.combined_reliability = combined_reliability(entry.reliabilities.values())
            changed = True
        # A later, higher-grade report upgrades the story's priority/impact.
        if dup.priority > first.priority:
            first.priority = dup.priority
            changed = True
        if dup.impact > first.impact:
            first.impact = dup.impact
            changed = True
        if not first.url and dup.url:
            first.url = dup.url
            changed = True
        return changed
