"""Pure duplicate-detection predicates and grouping logic.

Three independent signals, because each catches what the others cannot:

  sha256 / exact size  -- the ONLY signal that finds the same file catalogued
                          twice under two different titles.
  ISBN                  -- same edition, stated by the publisher.
  title + surname       -- plausible; needs a human, because it cannot separate
                          two editions from two copies.

I/O-backed adapters (`sha256`, `dupok_pairs`, and DB-loading `title_groups`,
`size_groups`, `isbn_groups`) live in `calibre_core.infrastructure.duplicates`
so the domain layer stays free of SQLite and filesystem dependencies.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable

from calibre_core.domain.book import Book
from calibre_core.domain.isbn import to_isbn13
from calibre_core.domain.normalize import author_surname, dedup_key


def parse_dupok_value(val: object) -> set[int]:
    """Parse one `#dupok` custom-column cell into numeric book ids.

    Accepts comma- or semicolon-separated ids with an optional leading `#`,
    ignoring prose notes.
    """
    ids: set[int] = set()
    for part in str(val).replace(";", ",").split(","):
        cleaned = part.strip().lstrip("#")
        if cleaned.isascii() and cleaned.isdigit():
            ids.add(int(cleaned))
    return ids


def excused(a: int, b: int, pairs: dict[int, set[int]]) -> bool:
    """Is this specific PAIR excused? Symmetric, and fails OPEN.

    One side naming the other is enough. Requiring both would mean a human edits
    two records to silence one pair, and the pair keeps being reported until they
    do -- which is how the output stops being read.

    Public because it was private for one release and two consumers wrote their
    own instead (`calibre_mcp.writes._excused_within`, and omni-rag's audit
    `_all_excused`). A pairwise predicate is not an implementation detail when
    every caller that reports duplicates needs it.
    """
    return b in pairs.get(a, set()) or a in pairs.get(b, set())


def excused_within(book_id: int, candidates: Iterable[int], pairs: dict[int, set[int]]) -> bool:
    """Is `book_id` excused against at least one OTHER member of `candidates`?

    Suppression requires the two records be paired with EACH OTHER, not merely
    both appear somewhere in the `#dupok` column: a flattened partner set lets any
    record that names two books excuse a genuine duplicate between those two.
    Every consumer calls this one function rather than keeping its own copy.

    `candidates` is the matched set, and `book_id` is excluded from it here rather
    than by the caller: a record trivially "matches itself" in any set built from
    its own signals, and self-pairing would excuse every record from everything.
    """
    return any(excused(book_id, other, pairs) for other in candidates if other != book_id)


def all_pairs_excused(book_ids: Iterable[int], pairs: dict[int, set[int]]) -> bool:
    """True iff `book_ids` has at least two distinct ids and every pair is excused.

    A group of three or more records is suppressed only when EVERY pair within it
    is excused — never on a non-transitive chain (1-2, 2-3 without 1-3) or two
    disjoint pairs (1-2 and 3-4).
    """
    uniq = list(dict.fromkeys(book_ids))
    return len(uniq) >= 2 and all(
        excused(a, b, pairs) for i, a in enumerate(uniq) for b in uniq[i + 1 :]
    )


def duplicate_verdict(signals: list[dict], pairs: dict[int, set[int]]) -> str:
    """Classify duplicate signals into `block`, `warn`, or `ok`.

    Hard signals (`sha256`, `isbn`) always block. `title+author` signals warn
    unless the matched records form a mutually excused `#dupok` clique of at
    least two records, matching `title_groups` and `size_groups`. Unverified
    `size` collisions warn.
    """
    if any(s["signal"] in ("sha256", "isbn") for s in signals):
        return "block"
    matched = {s["book_id"] for s in signals if s["signal"] == "title+author"}
    if matched and not all_pairs_excused(matched, pairs):
        return "warn"
    if any(s["signal"] == "size" for s in signals):
        return "warn"
    return "ok"


def _unexcused_groups(
    buckets: Iterable[list[Book]],
    pairs: dict[int, set[int]] | None,
    *,
    respect_dupok: bool,
) -> list[list[Book]]:
    """Deduplicate books within each bucket, drop singletons/excused cliques, and sort."""
    excuse_pairs = pairs if (respect_dupok and pairs) else {}
    groups: list[list[Book]] = []
    for grp in buckets:
        uniq = {b.id: b for b in grp}
        if len(uniq) < 2:
            continue
        if respect_dupok and all_pairs_excused(uniq, excuse_pairs):
            continue
        groups.append([uniq[i] for i in sorted(uniq)])
    return sorted(groups, key=lambda g: [b.id for b in g])


def group_by_title(
    books: Iterable[Book],
    pairs: dict[int, set[int]] | None = None,
    *,
    respect_dupok: bool = True,
) -> list[list[Book]]:
    """Pure title+surname grouping with optional `#dupok` clique suppression."""
    buckets: dict[tuple[str, str], list[Book]] = defaultdict(list)
    for b in books:
        k = dedup_key(b.title)
        if k:
            buckets[(k, author_surname(b.authors_str))].append(b)
    return _unexcused_groups(buckets.values(), pairs, respect_dupok=respect_dupok)


def group_by_size(
    books: Iterable[Book],
    pairs: dict[int, set[int]] | None = None,
    *,
    respect_dupok: bool = True,
) -> list[list[Book]]:
    """Pure byte-size grouping with optional `#dupok` clique suppression."""
    buckets: dict[int, list[Book]] = defaultdict(list)
    for b in books:
        for s in b.sizes:
            if s:
                buckets[s].append(b)
    return _unexcused_groups(buckets.values(), pairs, respect_dupok=respect_dupok)


def group_by_isbn(books: Iterable[Book]) -> list[list[Book]]:
    """Pure ISBN-13-normalised grouping so ISBN-10 and ISBN-13 match."""
    buckets: dict[str, list[Book]] = defaultdict(list)
    for b in books:
        c = to_isbn13(b.isbn)
        if c:
            buckets[c].append(b)
    return sorted(
        (sorted(g, key=lambda b: b.id) for g in buckets.values() if len(g) > 1),
        key=lambda g: g[0].id,
    )
