"""I/O-backed duplicate detection adapters (SQLite `#dupok` & file SHA-256).

Pure grouping and suppression rules live in `calibre_core.domain.duplicates`;
this module binds them to the Calibre SQLite catalogue and local files.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections import defaultdict
from pathlib import Path

from calibre_core.domain.book import Book
from calibre_core.domain.duplicates import (
    group_by_isbn,
    group_by_size,
    group_by_title,
    parse_dupok_value,
)
from calibre_core.infrastructure.records import load_books
from calibre_core.infrastructure.sqlite import connect, custom_column_id


def sha256(path: Path | str, chunk: int = 1 << 20) -> str:
    # `Path | str`, not `Path`: the body only forwards to `open()`, and the callers
    # in `writes` hold plain strings -- a staged path arrives from the MCP tool
    # surface as JSON, and the library-side candidate is built with `os.path.join`.
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def dupok_pairs(db: Path | None = None) -> dict[int, set[int]]:
    """book id -> ids it is explicitly allowed to duplicate.

    Stored in the `#dupok` custom column rather than a file, so the exemption
    travels with the record and is visible in the Calibre GUI.
    """
    cid = custom_column_id("dupok", db)
    if cid is None:
        return {}
    out: dict[int, set[int]] = defaultdict(set)
    con = connect(db)
    try:
        rows = con.execute(
            f"SELECT l.book, v.value FROM books_custom_column_{cid}_link l "
            f"JOIN custom_column_{cid} v ON v.id = l.value"
        ).fetchall()
    except sqlite3.Error:
        # The custom_column_<id> tables only exist once the column has been
        # created; a missing table means "no exemptions recorded", not a bug.
        return {}
    finally:
        con.close()
    for book, val in rows:
        parsed = parse_dupok_value(val)
        if parsed:
            out[book].update(parsed)
    return dict(out)


def title_groups(
    books: list[Book] | None = None,
    db: Path | None = None,
    *,
    respect_dupok: bool = True,
) -> list[list[Book]]:
    """Group by normalised title + first-author surname."""
    loaded = books if books is not None else load_books(db)
    pairs = dupok_pairs(db) if respect_dupok else {}
    return group_by_title(loaded, pairs, respect_dupok=respect_dupok)


def size_groups(
    books: list[Book] | None = None,
    db: Path | None = None,
    *,
    respect_dupok: bool = True,
) -> list[list[Book]]:
    """Group by identical format byte size, read from `data.uncompressed_size`."""
    loaded = books if books is not None else load_books(db)
    pairs = dupok_pairs(db) if respect_dupok else {}
    return group_by_size(loaded, pairs, respect_dupok=respect_dupok)


def isbn_groups(books: list[Book] | None = None, db: Path | None = None) -> list[list[Book]]:
    """Group by identical ISBN in its ISBN-13 form — same edition, per the publisher."""
    loaded = books if books is not None else load_books(db)
    return group_by_isbn(loaded)
