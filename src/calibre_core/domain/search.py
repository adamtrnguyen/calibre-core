"""Typo-tolerant scoring. Pure — operates on an in-memory list, touches no DB.

Calibre's own search does substring and regex but has no edit-distance matching,
so a misremembered spelling returns nothing at all:

    calibredb list --search 'title:perspektive'  -> 0 hits
    search('perspektive', books)                 -> every perspective book

Backed by rapidfuzz's C++ `Indel` similarity rather than stdlib difflib.

Only the primitive is rapidfuzz; the token averaging below is ours and must stay.
A whole rapidfuzz scorer such as `fuzz.token_set_ratio` intersects whole token
sets, so a long title dilutes a short query, whereas the averaging lets one
well-matched token carry it. Indel is the same longest-common-subsequence family
as difflib's ratio. The scorer comparison: docs/history/search-scorer.md.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from rapidfuzz.distance import Indel

from calibre_core.domain.normalize import norm


def _sim(a: str, b: str) -> float:
    """Normalised Indel similarity, 0..1. The one primitive everything uses."""
    return Indel.normalized_similarity(a, b)


DEFAULT_THRESHOLD = 0.55
DEFAULT_MARGIN = 0.15


def token_set_ratio(query: str, candidate: str) -> float:
    """Order-independent: each query token takes its best candidate token, averaged.

    Lets 'geometry of art' reach 'The Geometry of an Art'.
    """
    qt, ct = query.split(), candidate.split()
    if not qt or not ct:
        return 0.0
    return sum(max(_sim(t, o) for o in ct) for t in qt) / len(qt)


def score(query: str, candidate: str) -> float:
    """Blend whole-string and token-set similarity; a substring hit is a free win."""
    if not candidate:
        return 0.0
    if query in candidate:
        return 1.0
    return max(_sim(query, candidate), token_set_ratio(query, candidate))


def _book_fields(book: Any) -> tuple[Any, str, str]:
    """Extract `(id, title, authors_str)` from a `Book`, duck-typed object, or 3-tuple."""
    bid = book.id if hasattr(book, "id") else book[0]
    title = book.title if hasattr(book, "title") else book[1]
    if hasattr(book, "authors_str"):
        return bid, title, book.authors_str
    raw = book.authors if hasattr(book, "authors") else book[2]
    authors = raw if isinstance(raw, str) else " & ".join(raw)
    return bid, title, authors


def _score_fields(q: str, nt: str, na: str, field: str) -> float:
    if field == "title":
        return score(q, nt)
    if field == "authors":
        return score(q, na)
    return max(score(q, nt), score(q, na), score(q, f"{nt} {na}"))


def search(
    query: str,
    books: Iterable[Any],
    field: str = "both",
    limit: int = 10,
    threshold: float = DEFAULT_THRESHOLD,
    margin: float = DEFAULT_MARGIN,
) -> list[dict]:
    """Rank `books` against `query`. Each book: an object with id/title/authors.

    Two cutoffs, and the relative one is the important half. The token-set
    average inflates scores whenever a short query token resembles any token in
    an unrelated title ('kirsti' vs 'kristin' scores ~0.66), so an absolute floor
    alone leaves a long noisy tail. Real matches cluster well above the noise, so
    anything more than `margin` below the best hit is dropped. Pass margin=1.0 to
    disable and inspect the raw ranking.
    """
    q = norm(query)
    if not q:
        return []
    out: list[dict] = []
    for book in books:
        bid, title, authors = _book_fields(book)
        s = _score_fields(q, norm(title), norm(authors), field)
        if s >= threshold:
            out.append({"score": round(s, 3), "id": bid, "title": title, "authors": authors})
    out.sort(key=lambda r: (-r["score"], r["id"]))
    if out:
        cutoff = out[0]["score"] - margin
        out = [r for r in out if r["score"] >= cutoff]
    return out[:limit]
