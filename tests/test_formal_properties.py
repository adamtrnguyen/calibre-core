"""Z3 SMT proofs and Hypothesis property suites for calibre-core invariants.

Every Z3 theorem is lifted directly from the real Python predicates (truth-table
lifting so the proof cannot drift from the implementation) and paired with both
a satisfiable-assumption check and a negative control.
"""

from __future__ import annotations

import itertools
import unicodedata

import pytest
import z3
from hypothesis import given
from hypothesis import strategies as st

from calibre_core.application.openlibrary import author_overlap, short_authors, title_similarity
from calibre_core.domain.book import Book, split_field
from calibre_core.domain.duplicates import (
    all_pairs_excused,
    duplicate_verdict,
    excused,
    excused_within,
    group_by_isbn,
    group_by_size,
    group_by_title,
    parse_dupok_value,
)
from calibre_core.domain.isbn import (
    clean_isbn,
    hyphenate,
    to_isbn13,
    valid_isbn,
    valid_isbn10,
    valid_isbn13,
)
from calibre_core.domain.normalize import author_surname, dedup_key, norm
from calibre_core.domain.search import score, search, token_set_ratio
from calibre_core.domain.write_rules import (
    _NAMED_REFERENCES,
    WriteBlocked,
    calibredb_target_decision,
    metadata_write_block_reason,
    reject_html_entities,
)
from calibre_core.infrastructure.toc import sanitize_outline

# --------------------------------------------------------------------------
# Z3 SMT proofs — truth-table lifted directly from Python predicates
# --------------------------------------------------------------------------


def _z3_lift_bool(
    vars_: list[z3.BoolRef],
    predicate,
) -> z3.BoolRef:
    """Build a Z3 formula equivalent to `predicate(*bits)` over all 2^n assignments."""
    minterms = []
    for bits in itertools.product((False, True), repeat=len(vars_)):
        if predicate(*bits):
            minterms.append(
                z3.And([v if b else z3.Not(v) for v, b in zip(vars_, bits, strict=True)])
            )
    return z3.Or(minterms) if minterms else z3.BoolVal(False)


def test_z3_dupok_verdict_equivalence_and_non_transitivity():
    """Lift `excused`, `all_pairs_excused`, and `duplicate_verdict` over a 3-book
    universe (ids 1, 2, 3) into Z3 and prove:
      1. `excused` is symmetric on every pair.
      2. Hard signals (`sha256` or `isbn`) always yield `block` regardless of `#dupok`.
      3. Without hard or size signals, `duplicate_verdict == "ok"` iff either no book
         matched or `all_pairs_excused` holds (matching `title_groups` / `size_groups`).
      4. Negative control: replacing `all_pairs_excused` with per-record `excused_within`
         breaks equivalence on a non-transitive 3-book chain (1-2, 2-3 without 1-3).
    """
    # Directed #dupok edges among books {1, 2, 3}: 6 ordered pairs (a != b).
    edges = [(1, 2), (2, 1), (1, 3), (3, 1), (2, 3), (3, 2)]
    e_vars = [z3.Bool(f"e_{a}_{b}") for a, b in edges]
    m1, m2, m3 = z3.Bools("m1 m2 m3")
    has_hard, has_size = z3.Bools("has_hard has_size")

    def _pairs(ebits: tuple[bool, ...]) -> dict[int, set[int]]:
        p: dict[int, set[int]] = {}
        for (a, b), flag in zip(edges, ebits, strict=True):
            if flag:
                p.setdefault(a, set()).add(b)
        return p

    def _signals(mbits: tuple[bool, bool, bool], hard: bool, size: bool) -> list[dict[str, object]]:
        sigs: list[dict[str, object]] = [
            {"signal": "title+author", "book_id": bid}
            for bid, present in zip((1, 2, 3), mbits, strict=True)
            if present
        ]
        if hard:
            sigs.append({"signal": "isbn", "book_id": 1})
        if size:
            sigs.append({"signal": "size", "book_id": 1})
        return sigs

    # 1. Symmetry of `excused` lifted from real Python function.
    exc_12 = _z3_lift_bool(e_vars, lambda *eb: excused(1, 2, _pairs(eb)))
    exc_21 = _z3_lift_bool(e_vars, lambda *eb: excused(2, 1, _pairs(eb)))
    s = z3.Solver()
    s.add(exc_12 != exc_21)
    assert s.check() == z3.unsat

    # 2 & 3. Verdict predicates lifted from real `duplicate_verdict` + `all_pairs_excused`.
    all_vars = [*e_vars, m1, m2, m3, has_hard, has_size]
    verdict_is_block = _z3_lift_bool(
        all_vars,
        lambda *b: duplicate_verdict(_signals(b[6:9], b[9], b[10]), _pairs(b[:6])) == "block",
    )
    verdict_is_ok = _z3_lift_bool(
        all_vars,
        lambda *b: duplicate_verdict(_signals(b[6:9], b[9], b[10]), _pairs(b[:6])) == "ok",
    )
    clique_ok = _z3_lift_bool(
        [*e_vars, m1, m2, m3],
        lambda *b: all_pairs_excused(
            [bid for bid, present in zip((1, 2, 3), b[6:9], strict=True) if present],
            _pairs(b[:6]),
        ),
    )
    any_match = z3.Or(m1, m2, m3)

    # Satisfiable-assumption checks: both blocked and allowed states are reachable.
    s = z3.Solver()
    s.add(verdict_is_block)
    assert s.check() == z3.sat

    s = z3.Solver()
    s.add(verdict_is_ok, any_match)
    assert s.check() == z3.sat

    # Theorem A: hard signal ALWAYS forces block (even if every #dupok pair is set).
    s = z3.Solver()
    s.add(has_hard, z3.Not(verdict_is_block))
    assert s.check() == z3.unsat

    # Theorem B: when no hard or size signal, `ok` iff (~any_match OR clique_ok).
    s = z3.Solver()
    s.add(z3.Not(has_hard), z3.Not(has_size), verdict_is_ok != z3.Or(z3.Not(any_match), clique_ok))
    assert s.check() == z3.unsat

    # Negative control: per-record `excused_within` is NOT equivalent to clique suppression
    # (witnessed by a 3-book chain 1-2, 2-3 where (1, 3) is unexcused).
    legacy_ok = _z3_lift_bool(
        [*e_vars, m1, m2, m3],
        lambda *b: (
            all(
                excused_within(
                    bid,
                    [x for x, p in zip((1, 2, 3), b[6:9], strict=True) if p],
                    _pairs(b[:6]),
                )
                for bid, p in zip((1, 2, 3), b[6:9], strict=True)
                if p
            )
            and any(b[6:9])
        ),
    )
    s = z3.Solver()
    s.add(legacy_ok, z3.Not(clique_ok))
    assert s.check() == z3.sat
    model = s.model()
    assert z3.is_true(model.eval(m1))
    assert z3.is_true(model.eval(m2))
    assert z3.is_true(model.eval(m3))


def test_z3_write_gate_authorization_matrix():
    """Lift the REAL production write-gate functions (`metadata_write_block_reason`
    + `calibredb_target_decision`, called by `set_book_metadata` and `run_calibredb`)
    directly into Z3 over all 2^8 boolean combinations and prove every safety
    invariant with satisfiable assumptions and negative controls.
    """

    def real_allows_write(
        is_configured: bool,
        gui_open: bool,
        override_db: bool,
        has_server: bool,
        touches_authors: bool,
        touches_title: bool,
        force: bool,
        has_html_entity: bool,
    ) -> bool:
        fields: dict[str, object] = {"tags": "a &amp; b" if has_html_entity else "math"}
        if touches_authors:
            fields["authors"] = "Author Name"
        if touches_title:
            fields["title"] = "Book Title"
        if metadata_write_block_reason(fields, force=force) is not None:
            return False
        allowed_target, _ = calibredb_target_decision(
            is_configured=is_configured,
            gui_open=gui_open,
            override_db="/live/metadata.db" if override_db else None,
            server_url="http://localhost:8081/#Live" if has_server else None,
        )
        return allowed_target

    (
        is_configured,
        gui_open,
        override_db,
        has_server,
        touches_authors,
        touches_title,
        force,
        has_html_entity,
    ) = z3.Bools(
        "is_configured gui_open override_db has_server "
        "touches_authors touches_title force has_html_entity"
    )
    vars_ = [
        is_configured,
        gui_open,
        override_db,
        has_server,
        touches_authors,
        touches_title,
        force,
        has_html_entity,
    ]
    allowed = _z3_lift_bool(vars_, real_allows_write)

    # Satisfiable-assumption check: both safe writes and blocked writes exist.
    s = z3.Solver()
    s.add(allowed)
    assert s.check() == z3.sat

    # Safety theorems: every forbidden precondition makes `allowed` unsat.
    forbidden_cases = [
        z3.And(z3.Not(is_configured), z3.Or(gui_open, override_db)),
        z3.And(gui_open, z3.Not(has_server)),
        touches_authors,
        z3.And(touches_title, z3.Not(force)),
        has_html_entity,
    ]
    for bad in forbidden_cases:
        s = z3.Solver()
        s.add(allowed, bad)
        assert s.check() == z3.unsat

    # Negative control: bypassing the `authors` check in the lifted predicate allows
    # an unsafe `touches_authors` write (`sat`).
    weak_allowed = _z3_lift_bool(
        vars_,
        lambda ic, go, od, hs, _ta, tt, f, he: real_allows_write(ic, go, od, hs, False, tt, f, he),
    )
    s = z3.Solver()
    s.add(weak_allowed, touches_authors)
    assert s.check() == z3.sat


# --------------------------------------------------------------------------
# Hypothesis property suites
# --------------------------------------------------------------------------


_NAMED_SAMPLE = sorted(_NAMED_REFERENCES)[:200]


@given(
    prefix=st.text(alphabet=st.characters(blacklist_characters="&"), max_size=20),
    suffix=st.text(alphabet=st.characters(blacklist_characters="&"), max_size=20),
    entity=st.one_of(
        st.sampled_from([f"&{name}" for name in _NAMED_SAMPLE]),
        st.integers(min_value=0, max_value=0x10FFFF).map(lambda n: f"&#{n};"),
        st.integers(min_value=0, max_value=0x10FFFF).map(lambda n: f"&#x{n:x};"),
    ),
)
def test_hypothesis_reject_html_entities_catches_every_reference(
    prefix: str, suffix: str, entity: str
):
    with pytest.raises(WriteBlocked):
        reject_html_entities(authors=f"{prefix}{entity}{suffix}")


@given(
    left=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), max_codepoint=127),
        min_size=1,
        max_size=12,
    ),
    right=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), max_codepoint=127),
        min_size=1,
        max_size=12,
    ),
)
def test_hypothesis_plain_ampersand_without_semicolon_passes(left: str, right: str):
    reject_html_entities(authors=f"{left} & {right}")


@given(text=st.text(max_size=80))
def test_hypothesis_norm_is_idempotent(text: str):
    once = norm(text)
    assert norm(once) == once


@given(
    cjk=st.text(
        alphabet=st.characters(min_codepoint=0x4E00, max_codepoint=0x9FFF),
        min_size=1,
        max_size=12,
    )
)
def test_hypothesis_cjk_titles_survive_dedup_key(cjk: str):
    assert dedup_key(cjk) == cjk


@given(
    hangul=st.text(
        alphabet=st.characters(min_codepoint=0xAC00, max_codepoint=0xD7A3),
        min_size=1,
        max_size=12,
    )
)
def test_hypothesis_hangul_nfd_nfc_equivalence(hangul: str):
    nfd = unicodedata.normalize("NFD", hangul)
    nfc = unicodedata.normalize("NFC", hangul)
    assert dedup_key(nfd) == dedup_key(nfc)
    assert dedup_key(nfc) != ""


def _valid_isbn10_from_nine_digits(nine: str) -> str:
    total = sum((10 - i) * int(ch) for i, ch in enumerate(nine))
    rem = (11 - (total % 11)) % 11
    check = "X" if rem == 10 else str(rem)
    return nine + check


@given(
    nine=st.text(alphabet="0123456789", min_size=9, max_size=9).filter(lambda s: s != "000000000"),
    prefix=st.sampled_from(["", "ISBN: ", "ISBN-10 ", "isbn:"]),
)
def test_hypothesis_isbn10_roundtrip_and_single_digit_corruption(nine: str, prefix: str):
    assert not valid_isbn10("0000000000")
    isbn10 = _valid_isbn10_from_nine_digits(nine)
    raw = f"{prefix}{isbn10}"
    assert valid_isbn10(raw)
    assert valid_isbn(raw)
    isbn13 = to_isbn13(raw)
    assert len(isbn13) == 13
    assert valid_isbn13(isbn13)
    assert to_isbn13(isbn13) == isbn13
    assert clean_isbn(hyphenate(isbn13)) == isbn13

    # Corrupting the check digit of a valid ISBN-13 always fails validation.
    bad_last = str((int(isbn13[-1]) + 1) % 10)
    assert not valid_isbn13(isbn13[:-1] + bad_last)


@given(
    entries=st.lists(
        st.fixed_dictionaries(
            {
                "level": st.one_of(
                    st.integers(min_value=-5, max_value=12),
                    st.none(),
                    st.booleans(),
                    st.text(max_size=6),
                ),
                "title": st.one_of(st.text(max_size=30), st.none()),
                "pdf_page": st.one_of(
                    st.integers(min_value=-20, max_value=1000),
                    st.none(),
                    st.booleans(),
                    st.text(max_size=6),
                ),
            }
        ),
        max_size=30,
    ),
    page_count=st.integers(min_value=0, max_value=500),
)
def test_hypothesis_sanitize_outline_satisfies_pymupdf_axioms_and_idempotence(
    entries: list[dict], page_count: int
):
    out = sanitize_outline(entries, page_count)
    if page_count < 1:
        assert out == []
        return
    if out:
        assert out[0][0] == 1
    for i, (lvl, title, page) in enumerate(out):
        assert isinstance(lvl, int) and not isinstance(lvl, bool) and lvl >= 1
        if i > 0:
            assert lvl <= out[i - 1][0] + 1
        assert title and title == " ".join(title.split())
        assert isinstance(page, int) and not isinstance(page, bool)
        assert 1 <= page <= page_count

    # Idempotence: feeding sanitized output back produces the exact same outline.
    resanitized = sanitize_outline(
        [{"level": lvl, "title": title, "pdf_page": page} for lvl, title, page in out],
        page_count,
    )
    assert resanitized == out


@given(ids=st.lists(st.integers(min_value=1, max_value=99999), max_size=8))
def test_hypothesis_parse_dupok_value_roundtrips_with_optional_hash(ids: list[int]):
    formatted = ", ".join(f"#{i}" if idx % 2 else str(i) for idx, i in enumerate(ids))
    assert parse_dupok_value(formatted) == set(ids)


def _valid_isbn13_from_twelve_digits(twelve: str) -> str:
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(twelve))
    check = str((10 - (total % 10)) % 10)
    return twelve + check


@given(
    prefix13=st.sampled_from(["978", "979"]),
    body=st.text(alphabet="0123456789", min_size=9, max_size=9),
    label=st.sampled_from(["", "ISBN: ", "ISBN-13: ", "isbn-13 "]),
    sep=st.sampled_from(["", "-", " "]),
    corrupt_idx=st.integers(min_value=0, max_value=12),
    delta=st.integers(min_value=1, max_value=9),
)
def test_hypothesis_isbn13_both_prefixes_and_any_single_digit_corruption(
    prefix13: str, body: str, label: str, sep: str, corrupt_idx: int, delta: int
):
    isbn13 = _valid_isbn13_from_twelve_digits(prefix13 + body)
    formatted = (
        f"{label}{isbn13[:3]}{sep}{isbn13[3:4]}{sep}{isbn13[4:8]}{sep}{isbn13[8:12]}{sep}"
        f"{isbn13[12:]}"
    )
    assert clean_isbn(formatted) == isbn13
    assert valid_isbn13(formatted)
    assert valid_isbn(formatted)
    assert not valid_isbn10(formatted)
    assert to_isbn13(formatted) == isbn13
    assert clean_isbn(hyphenate(formatted)) == isbn13

    # ISBN-13 weights (1, 3) are both coprime to 10, so ANY single-digit change breaks checksum.
    chars = list(isbn13)
    chars[corrupt_idx] = str((int(chars[corrupt_idx]) + delta) % 10)
    assert not valid_isbn13("".join(chars))


@given(
    nine=st.text(alphabet="0123456789", min_size=9, max_size=9).filter(lambda s: s != "000000000"),
    corrupt_idx=st.integers(min_value=0, max_value=9),
    delta=st.integers(min_value=1, max_value=9),
    swap_idx=st.integers(min_value=0, max_value=8),
)
def test_hypothesis_isbn10_any_single_digit_corruption_and_adjacent_transposition(
    nine: str, corrupt_idx: int, delta: int, swap_idx: int
):
    isbn10 = _valid_isbn10_from_nine_digits(nine)
    # Single-digit mutation in any position breaks mod-11 checksum.
    chars = list(isbn10)
    if corrupt_idx < 9:
        chars[corrupt_idx] = str((int(chars[corrupt_idx]) + delta) % 10)
    else:
        val = 10 if chars[9] == "X" else int(chars[9])
        new_val = (val + delta) % 11
        chars[9] = "X" if new_val == 10 else str(new_val)
    assert not valid_isbn10("".join(chars))

    # Adjacent transposition of two distinct digits always breaks ISBN-10 checksum.
    if isbn10[swap_idx] != isbn10[swap_idx + 1]:
        swapped = list(isbn10)
        swapped[swap_idx], swapped[swap_idx + 1] = swapped[swap_idx + 1], swapped[swap_idx]
        assert not valid_isbn10("".join(swapped))


@given(raw=st.text(max_size=40))
def test_hypothesis_isbn_idempotence_and_exclusivity(raw: str):
    cleaned = clean_isbn(raw)
    assert clean_isbn(cleaned) == cleaned
    upgraded = to_isbn13(raw)
    assert to_isbn13(upgraded) == upgraded
    assert valid_isbn(raw) == (valid_isbn10(raw) or valid_isbn13(raw))
    assert not (valid_isbn10(raw) and valid_isbn13(raw))
    if not cleaned:
        assert upgraded == ""
        assert hyphenate(raw) == ""


@given(text=st.text(max_size=80), drop_manual=st.booleans())
def test_hypothesis_dedup_key_is_idempotent(text: str, drop_manual: bool):
    once = dedup_key(text, drop_manual=drop_manual)
    assert dedup_key(once, drop_manual=drop_manual) == once


@given(
    base=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd"), max_codepoint=127),
        min_size=2,
        max_size=20,
    ),
    edition_tag=st.sampled_from(["(2nd Edition)", "(Fifth Edition)", "[Revised]", "（第2版）"]),
)
def test_hypothesis_dedup_key_ignores_bracketed_edition_annotations(base: str, edition_tag: str):
    assert dedup_key(f"{base} {edition_tag}") == dedup_key(base)


@given(
    first=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=2, max_size=10),
    last=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=2, max_size=12).filter(
        lambda s: s not in {"jr", "sr", "ii", "iii", "iv", "phd", "md", "esq"}
    ),
    suffix=st.sampled_from(["", " Jr.", " Sr.", " III", " PhD"]),
    second=st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=2, max_size=10),
)
def test_hypothesis_author_surname_invariants(first: str, last: str, suffix: str, second: str):
    full = f"{first.title()} {last.title()}{suffix}"
    comma = f"{last.title()}, {first.title()}"
    assert author_surname(full) == last
    assert author_surname(comma) == last
    assert author_surname(f"{full} & {second.title()} Someone") == last
    assert author_surname(author_surname(full)) == last


@given(
    kana=st.text(
        alphabet="がぎぐげござじずぜぞだぢづでどばびぶべぼぱぴぷぺぽガギグゲゴザジズゼゾダヂヅデドバビブベボパピプペポ",
        min_size=1,
        max_size=10,
    )
)
def test_hypothesis_voiced_kana_nfc_nfd_equivalence(kana: str):
    nfd = unicodedata.normalize("NFD", kana)
    nfc = unicodedata.normalize("NFC", kana)
    assert norm(nfd) == norm(nfc) == nfc
    assert dedup_key(nfd) == dedup_key(nfc) == nfc


@st.composite
def _book_list_and_dupok(draw):
    n = draw(st.integers(min_value=0, max_value=8))
    titles = [
        "Algebra",
        "The Craft of Research (4th Edition)",
        "Craft of Research, Fifth Edition",
        "",
    ]
    authors_pool = [("Serge Lang",), ("Michael Artin",), ("Wayne C. Booth",), ()]
    isbn_pairs = [
        (None, None),
        ("0471830062", "9780471830061"),
        ("978-0-367-86027-1", "9780367860271"),
        ("not-an-isbn", "not-an-isbn"),
    ]
    books: list[Book] = []
    for bid in range(1, n + 1):
        title = draw(st.sampled_from(titles))
        authors = draw(st.sampled_from(authors_pool))
        pair = draw(st.sampled_from(isbn_pairs))
        isbn = draw(st.sampled_from(pair))
        sizes = tuple(draw(st.lists(st.sampled_from([0, 100, 200, 300]), max_size=3)))
        books.append(Book(id=bid, title=title, authors=authors, sizes=sizes, isbn=isbn))

    pairs: dict[int, set[int]] = {}
    for a in range(1, n + 1):
        for b in range(1, n + 1):
            if a != b and draw(st.booleans()):
                pairs.setdefault(a, set()).add(b)
    return books, pairs


@given(data=_book_list_and_dupok(), perm=st.data())
def test_hypothesis_dedup_grouping_ordering_permutation_and_dupok_invariants(data, perm):
    books, pairs = data
    shuffled = perm.draw(st.permutations(books)) if books else []

    # Reversing every #dupok edge must yield identical suppression because excused() is symmetric.
    reversed_pairs: dict[int, set[int]] = {}
    for a, partners in pairs.items():
        for b in partners:
            reversed_pairs.setdefault(b, set()).add(a)

    for fn in (group_by_title, group_by_size):
        raw_groups = fn(books, pairs, respect_dupok=False)
        filtered = fn(books, pairs, respect_dupok=True)
        assert fn(shuffled, pairs, respect_dupok=True) == filtered
        assert fn(books, reversed_pairs, respect_dupok=True) == filtered

        # Structural invariants: size >= 2, sorted ids within each group, sorted across groups.
        for groups in (raw_groups, filtered):
            for grp in groups:
                assert len(grp) >= 2
                ids = [b.id for b in grp]
                assert ids == sorted(ids) and len(set(ids)) == len(ids)
            first_ids = [grp[0].id for grp in groups]
            assert first_ids == sorted(first_ids)

        # Every group dropped by respect_dupok must satisfy all_pairs_excused, and vice versa.
        expected_filtered = [
            grp for grp in raw_groups if not all_pairs_excused((b.id for b in grp), pairs)
        ]
        assert filtered == expected_filtered

    isbn_grps = group_by_isbn(books)
    assert group_by_isbn(shuffled) == isbn_grps
    for grp in isbn_grps:
        assert len(grp) >= 2
        keys = {to_isbn13(b.isbn) for b in grp}
        assert len(keys) == 1 and "" not in keys


@given(
    q=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=24),
    c=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", max_size=40),
)
def test_hypothesis_search_score_bounds_and_token_order_invariance(q: str, c: str):
    s = score(q, c)
    t = token_set_ratio(q, c)
    assert 0.0 <= s <= 1.0
    assert 0.0 <= t <= 1.0
    if not c:
        assert s == 0.0
    elif q in c:
        assert s == 1.0
    # Reversing token order must not change token_set_ratio.
    q_rev = " ".join(reversed(q.split()))
    c_rev = " ".join(reversed(c.split()))
    assert token_set_ratio(q_rev, c_rev) == pytest.approx(t)


@given(
    query=st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=16),
    titles=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=20),
        max_size=12,
    ),
    limit=st.integers(min_value=1, max_value=10),
    threshold=st.floats(min_value=0.0, max_value=1.0),
    margin=st.floats(min_value=0.0, max_value=1.0),
)
def test_hypothesis_search_ranking_limit_threshold_and_margin_contract(
    query: str, titles: list[str], limit: int, threshold: float, margin: float
):
    books = [Book(id=i + 1, title=t, authors=("Author",)) for i, t in enumerate(titles)]
    results = search(query, books, limit=limit, threshold=threshold, margin=margin)
    assert len(results) <= limit
    keys = [(-r["score"], r["id"]) for r in results]
    assert keys == sorted(keys)
    for r in results:
        assert r["score"] >= round(threshold, 3) or r["score"] >= threshold - 0.001
    if results:
        best = results[0]["score"]
        for r in results:
            assert r["score"] >= best - margin - 1e-9


@given(
    authors=st.lists(
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=16),
        max_size=6,
    ),
    uuid=st.one_of(st.none(), st.text(alphabet="abcdef0123456789-", min_size=1, max_size=20)),
)
def test_hypothesis_book_and_openlibrary_metadata_invariants(authors: list[str], uuid: str | None):
    cleaned = tuple(a.strip() for a in authors if a.strip())
    book = Book(id=1, title="Title", authors=cleaned, uuid=uuid)
    assert book.authors_str == " & ".join(cleaned)
    assert split_field(book.authors_str, "&") == cleaned
    if uuid:
        assert book.calibre_url is not None and book.calibre_url.endswith(uuid)
    else:
        assert book.calibre_url is None

    # author_overlap is non-negative, order-invariant, and 0 on empty inputs.
    cand_list = list(cleaned)
    overlap = author_overlap(book.authors_str, cand_list)
    assert overlap >= 0
    assert author_overlap(book.authors_str, list(reversed(cand_list))) == overlap
    assert author_overlap("", cand_list) == 0
    assert author_overlap(book.authors_str, []) == 0

    # short_authors truncates past 3 contributors with an explicit +N suffix.
    summary = short_authors(cand_list)
    if not cand_list:
        assert summary == ""
    elif len(cand_list) <= 3:
        assert summary == " & ".join(cand_list)
    else:
        assert summary.endswith(f"& +{len(cand_list) - 3}")


@given(left=st.text(max_size=40), right=st.text(max_size=40))
def test_hypothesis_title_similarity_bounds_and_empty_guard(left: str, right: str):
    sim = title_similarity(left, right)
    assert 0.0 <= sim <= 1.0
    if not norm(left) or not norm(right):
        assert sim == 0.0
    elif norm(left) == norm(right):
        assert sim == 1.0
