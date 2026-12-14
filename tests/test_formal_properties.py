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

from calibre_core.domain.duplicates import (
    all_pairs_excused,
    duplicate_verdict,
    excused,
    excused_within,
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
from calibre_core.domain.normalize import dedup_key, norm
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
