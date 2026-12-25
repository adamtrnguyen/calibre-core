"""Tests for the gated write path.

These exist because `writes.py` is now the only sanctioned route for adding a
book or changing metadata — `calibredb add` and `calibredb set_metadata` are
denied in Claude Code's permission settings. A silent regression here would
reopen exactly the defects the gate was built to stop:

  * a byte-identical file catalogued twice under two titles (found in the real
    library: two records, same sha256, ~50 MB wasted, invisible to any
    title-based check)
  * a record with title and author swapped, from `calibredb add` parsing a
    filename as "Title - Author" when the source named it "Author - Title"
  * a rename that moves a directory with no possible rollback

Every test runs against a throwaway library. None touches the real one.
"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from calibre_core.application.writes import (
    add_book,
    add_format,
    check_duplicate,
    remove_identifier,
    set_book_metadata,
)
from calibre_core.domain.write_rules import WriteBlocked, reject_html_entities
from calibre_core.infrastructure.calibredb import merge_identifiers

# --------------------------------------------------------------------------
# check_duplicate — verdict tiers
# --------------------------------------------------------------------------


def test_identical_file_blocks(library):
    """sha256 match is a hard stop: no judgement is required."""
    staged = library.add(1, "Applied Photographic Optics: Lenses", authors="Sidney F. Ray")
    r = check_duplicate(
        staged_path=str(staged), title="Applied Photographic Optics", authors="Sidney F. Ray"
    )
    assert r["verdict"] == "block"
    assert any(s["signal"] == "sha256" for s in r["signals"])


def test_same_isbn_blocks(library):
    library.add(1, "Some Book", authors="A Writer", isbn="9781119744825")
    r = check_duplicate(
        title="Totally Different Title", authors="Other Person", isbn="978-1-119-74482-5"
    )
    assert r["verdict"] == "block"
    assert any(s["signal"] == "isbn" for s in r["signals"])
    assert check_duplicate(isbn="9781119744825")["verdict"] == "block"


def test_isbn_matching_ignores_punctuation(library):
    """Hyphenation must not defeat the check — the same ISBN is written both ways."""
    library.add(1, "Some Book", authors="A Writer", isbn="978-1-119-74482-5")
    r = check_duplicate(title="X", authors="Y", isbn="9781119744825")
    assert r["verdict"] == "block"


@pytest.mark.parametrize(
    ("on_record", "incoming"),
    [("0471830062", "9780471830061"), ("9780471830061", "0471830062")],
)
def test_isbn10_and_its_isbn13_block_in_either_direction(library, on_record, incoming):
    """An ISBN-10 and its ISBN-13 name the same edition, whichever side holds which."""
    library.add(5, "Some Book", authors="A Writer", isbn=on_record)
    r = check_duplicate(title="Some Other Title", authors="X", isbn=incoming)
    assert r["verdict"] == "block"
    assert [s["book_id"] for s in r["signals"] if s["signal"] == "isbn"] == [5]


def test_same_title_and_author_only_warns(library):
    """A title+author match needs a human: it could be two editions."""
    library.add(1, "Systems Thinking, Systems Practice", authors="Peter Checkland")
    r = check_duplicate(title="Systems Thinking, Systems Practice", authors="Peter Checkland")
    assert r["verdict"] == "warn"


def test_dupok_suppresses_the_warning(library):
    """A pair explicitly marked deliberate must stop nagging on every run."""
    library.add_dupok_column()
    library.add(2, "The Craft of Research (4th Edition)", authors="Wayne C. Booth")
    library.add(131, "The Craft of Research, Fifth Edition", authors="Wayne C. Booth")
    library.pair_dupok(2, 131)
    library.pair_dupok(131, 2)
    r = check_duplicate(title="The Craft of Research, Fifth Edition", authors="Wayne C. Booth")
    assert r["verdict"] == "ok"


def test_unrelated_book_is_ok(library):
    library.add(1, "Something Else Entirely", authors="Nobody Relevant")
    r = check_duplicate(title="A Book That Does Not Exist Here", authors="Unknown Person")
    assert r["verdict"] == "ok"
    assert r["signals"] == []


def test_different_author_same_title_does_not_block(library):
    """Lang vs Artin 'Algebra' are different books, not duplicates."""
    library.add(1, "Algebra", authors="Serge Lang")
    r = check_duplicate(title="Algebra", authors="Michael Artin")
    assert r["verdict"] == "ok"


# --------------------------------------------------------------------------
# set_book_metadata — refusals that prevent unrecoverable damage
# --------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["title", "authors", "Title", "AUTHORS"])
def test_rename_fields_are_refused_by_default(library, field):
    """Neither is writable without asking for it, and the check is case-insensitive.

    They are refused for DIFFERENT reasons and only `title` has a way through — see
    the three tests at the bottom of this file. The earlier version of this test
    asserted one shared reason ("rollback"), which is what hid that they are not
    equivalent."""
    library.add(1, "A Book", authors="An Author")
    with pytest.raises(WriteBlocked):
        set_book_metadata(1, {field: "Something New"})


def test_protected_field_refused_even_alongside_a_safe_one(library):
    """A mixed write must be refused whole, not partially applied."""
    library.add(1, "A Book", authors="An Author")
    with pytest.raises(WriteBlocked):
        set_book_metadata(1, {"tags": "safe-tag", "title": "Sneaky Rename"})


# --------------------------------------------------------------------------
# identifier merging
#
# `calibredb set_metadata --field identifiers:...` REPLACES the whole set. Doing
# it plainly on real book 256 deleted its `zotero` identifier -- the link to the
# Zotero facade item, so its citations and zotero:// deep links -- while setting
# an ISBN. Nothing in calibredb's output announced the loss.
# --------------------------------------------------------------------------


def test_setting_one_identifier_preserves_the_others(library):
    """The regression that cost book 256 its Zotero link."""
    library.add(1, "A Book", authors="An Author", isbn="9780367860271")
    con = sqlite3.connect(library.db)
    con.execute("INSERT INTO identifiers (book, type, val) VALUES (1,'zotero','TSV8YEFG')")
    con.commit()
    con.close()

    merged = merge_identifiers(1, "isbn:9781909414310")
    assert "zotero:TSV8YEFG" in merged
    assert "isbn:9781909414310" in merged
    assert "isbn:9780367860271" not in merged  # same type overwrites


def test_merging_adds_a_new_type_without_disturbing_existing(library):
    library.add(2, "Another Book", authors="Some Author", isbn="9780367860271")
    merged = merge_identifiers(2, "doi:10.1000/xyz")
    assert "isbn:9780367860271" in merged
    assert "doi:10.1000/xyz" in merged


def test_merge_ignores_malformed_pairs(library):
    library.add(3, "Third", authors="Third Author", isbn="9780367860271")
    merged = merge_identifiers(3, "garbage-no-colon, ,isbn:9781909414310")
    assert merged == "isbn:9781909414310"


# --------------------------------------------------------------------------
# add_book preflight
#
# The add path itself cannot be tested — `calibredb add` rewrites a fixture
# library to 48 tables and drops every row. Only the checks that raise BEFORE
# calibredb is reached are exercisable here.
# --------------------------------------------------------------------------


def test_extensionless_staged_file_is_refused(tmp_path):
    """Given no extension calibredb exits 0, prints nothing, and adds nothing.
    Caught for real: a download saved as `/tmp/dl-<md5>` returned ok=True with
    an empty book_ids list, which reads as success."""
    staged = tmp_path / "dl-0618f00fbb4e4cb4654e5a833d5be2a8"
    staged.write_bytes(b"%PDF-1.4\nno extension\n")
    with pytest.raises(WriteBlocked, match="no extension"):
        add_book(str(staged), title="A Book", authors="An Author")


def test_missing_staged_file_is_refused(tmp_path):
    with pytest.raises(WriteBlocked, match="does not exist"):
        add_book(str(tmp_path / "absent.pdf"), title="A Book", authors="An Author")


def test_add_still_demands_title_and_authors(tmp_path):
    """The extension check must not preempt the inverted-record guard."""
    staged = tmp_path / "book.pdf"
    staged.write_bytes(b"%PDF-1.4\n")
    with pytest.raises(WriteBlocked, match="mandatory"):
        add_book(str(staged), title="", authors="")


# --------------------------------------------------------------------------
# the fixture itself — if this drifts, every test above is meaningless
# --------------------------------------------------------------------------


def test_fixture_writes_both_db_row_and_file(library):
    """Half a fixture silently exercises half the code: find_orphans walks the
    tree while everything else reads the DB."""
    staged = library.add(7, "Both Halves", authors="Some Author")
    assert staged.exists()
    con = sqlite3.connect(f"file:{library.db}?mode=ro", uri=True)
    assert con.execute("SELECT COUNT(*) FROM books WHERE id=7").fetchone()[0] == 1
    assert con.execute("SELECT uncompressed_size FROM data WHERE book=7").fetchone()[0] == len(
        b"%PDF-1.4\nfixture\n"
    )
    con.close()


def test_missing_file_case_is_representable(library):
    """on_disk=False gives the A1 violation: a row whose format file is absent."""
    staged = library.add(8, "Ghost Format", on_disk=False)
    assert not staged.exists()
    con = sqlite3.connect(f"file:{library.db}?mode=ro", uri=True)
    assert con.execute("SELECT COUNT(*) FROM data WHERE book=8").fetchone()[0] == 1
    con.close()


def test_remove_identifier_refuses_a_no_op(library):
    """A removal that removes nothing must fail loudly, not report success — the
    caller has misidentified the record or the type, and a cheerful ok=True there
    would hide it."""
    library.add(1, "A Book", authors="An Author", isbn="9780367860271")
    with pytest.raises(WriteBlocked, match="no 'doi' identifier"):
        remove_identifier(1, "doi")


def test_remove_identifier_is_a_separate_function_from_the_merging_setter(library):
    """Removal is deliberately NOT expressible through set_book_metadata, which
    merges. Book 256 lost its zotero link because a plain identifier write
    replaced the whole set; the fix made that path merge, which in turn made
    removal unreachable there — on purpose. This asserts the two are distinct
    entry points so a later refactor cannot quietly fold them together."""
    import calibre_core.application.writes as w

    assert w.remove_identifier is not w.set_book_metadata
    assert "id_type" in w.remove_identifier.__code__.co_varnames


def test_dupok_does_not_excuse_a_pair_against_the_whole_library(library):
    """The flattened-allowlist bug, demonstrated.

    The old code collected every #dupok partner id into ONE set and suppressed a
    title+author signal on mere membership. So if an unrelated record named books
    1 and 2 as ITS partners, both became excused against everything -- and a
    genuine unexplained duplicate between 1 and 2 reported `ok`.

    Suppression must require the two matched records to be paired with EACH
    OTHER, not merely to appear somewhere in the column."""
    library.add_dupok_column()
    library.add(1, "Shared Title", authors="One Author")
    library.add(2, "Shared Title", authors="One Author")
    library.add(99, "Something Unrelated Entirely", authors="Other Person")
    # 99 names both 1 and 2. Under the old flattening this excused them.
    library.pair_dupok(99, 1)
    library.pair_dupok(99, 2)

    r = check_duplicate(title="Shared Title", authors="One Author")
    assert r["verdict"] == "warn", "a real duplicate was excused by an unrelated pairing"
    assert {s["book_id"] for s in r["signals"] if s["signal"] == "title+author"} == {1, 2}


# --------------------------------------------------------------------------
# title vs authors — the blanket refusal was wrong, and they are not equivalent
# --------------------------------------------------------------------------


def test_authors_is_refused_even_with_force(library):
    """A relocation, not a rename: the book moves to a DIFFERENT author directory,
    leaving the old one possibly empty and the record somewhere no `(id)` walk from
    the previous location reaches. No force flag opens this."""
    library.add(1, "A Book", authors="Old Name")
    for force in (False, True):
        with pytest.raises(WriteBlocked, match="different author directory"):
            set_book_metadata(1, {"authors": "New Name"}, force=force)


def test_title_is_refused_by_default_but_names_the_way_through(library):
    """Refused unless asked for deliberately — but the message has to say HOW,
    or the caller concludes it is impossible and goes around the gate."""
    library.add(1, "A Book")
    with pytest.raises(WriteBlocked, match="force=True") as e:
        set_book_metadata(1, {"title": "Better Title"})
    assert e.value.detail["hint"] == "force=True"


def test_the_old_blanket_refusal_is_gone(library, monkeypatch):
    """Regression lock on the CHANGE. `title` and `authors` were refused together
    with the reason "a rename moves the directory and no rollback exists" — which
    does not survive scrutiny, because `add_book` orphans a directory on rollback
    too and is allowed. Only `authors` deserved an absolute rule.

    Stops at the gate: `_run` is stubbed, so this asserts what the gate permits,
    not what calibredb does with it.
    """
    library.add(1, "A Book")
    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", lambda args: "ok")
    out = set_book_metadata(1, {"title": "Better Title"}, force=True)
    assert out["ok"] is True


def test_a_title_write_still_backs_up_first(library, monkeypatch):
    """force=True relaxes WHICH field, never the preconditions around it."""
    library.add(1, "A Book")
    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", lambda args: "ok")
    out = set_book_metadata(1, {"title": "Better Title"}, force=True)
    assert Path(out["db_backup"]).exists()


def test_a_title_write_still_refuses_while_the_gui_is_open(library, monkeypatch):
    """The GUI gate is not a field-level rule and force must not reach it —
    calibredb corrupts state if it writes while Calibre is running."""
    library.add(1, "A Book")
    monkeypatch.setattr("calibre_core.infrastructure.calibredb.gui_is_open", lambda: True)
    with pytest.raises(WriteBlocked, match="GUI is open"):
        set_book_metadata(1, {"title": "Better Title"}, force=True)


def test_other_fields_never_needed_force(library, monkeypatch):
    """Guard against the flag leaking into a general requirement — comments, tags
    and pubdate rename nothing and must stay reachable without it."""
    library.add(1, "A Book")
    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", lambda args: "ok")
    assert set_book_metadata(1, {"comments": "a note", "tags": "x"})["ok"] is True


# --- HTML entities -----------------------------------------------------------
# `&` is Calibre's AUTHOR SEPARATOR. An escaped "&amp;" therefore does not merely
# render wrong: calibredb splits on the bare `&` and files a phantom author.
# Regression for a real incident -- add_book(authors="Rudolf von Laban &amp; Lisa
# Ullmann") returned success and stored ['Rudolf von Laban', 'amp; Lisa Ullmann'].
# It had to be removed and re-added, because set_book_metadata refuses `authors`
# outright, so the gate permitted a write it gave no way to repair.


def test_the_incident_value_is_refused():
    with pytest.raises(WriteBlocked) as ei:
        reject_html_entities(authors="Rudolf von Laban &amp; Lisa Ullmann")
    assert ei.value.detail["field"] == "authors"
    assert ei.value.detail["entity"] == "&amp;"


@pytest.mark.parametrize(
    "value",
    [
        "A &amp; B",
        "A &lt; B",
        "A &gt; B",
        "say &quot;hi&quot;",
        "it&#39;s",
        "it&apos;s",
        "a&nbsp;b",
    ],
)
def test_every_covered_entity_is_refused(value):
    with pytest.raises(WriteBlocked):
        reject_html_entities(title=value)


@pytest.mark.parametrize(
    "value",
    [
        "Ren&eacute; Girard",
        "Ren&EACUTE; Girard",
        "A &AMP; B",
        "A &#38; B",
        "A &#38 B",
        "A &#x26; B",
        "A &#X26; B",
    ],
)
def test_any_html_character_reference_is_refused(value):
    """Named, decimal or hexadecimal, in any case: each holds an `&` calibredb splits at."""
    with pytest.raises(WriteBlocked):
        reject_html_entities(authors=value)


@pytest.mark.parametrize("value", ["AT&T", "R&D;", "Smith &Jones", "A&B"])
def test_an_ampersand_that_is_not_a_character_reference_passes(value):
    """`&D;` names no HTML character, so `R&D;` is literal text, not escaped text."""
    reject_html_entities(title=value)


def test_literal_ampersand_is_the_correct_form_and_passes():
    # This is what the caller SHOULD send, and it must not be mangled or refused:
    # calibredb splits it into two real authors, which is the intent.
    reject_html_entities(
        authors="Rudolf von Laban & Lisa Ullmann", title="Cause & Effect", tags="art,gesture"
    )


def test_non_string_values_pass_through():
    # a `fields` dict legitimately carries ints and None
    reject_html_entities(book_id=1234, pubdate=None, rating=5)


def test_bare_amp_word_is_not_a_false_positive():
    # "amp" alone, or "&" followed by a word, is not an entity
    reject_html_entities(title="Amplifier Design", authors="Amp Jones & B Smith")


def test_add_book_refuses_entities_before_touching_the_library(library, tmp_path):
    """The guard must fire BEFORE any duplicate scan, backup or calibredb call."""
    staged = tmp_path / "book.pdf"
    staged.write_bytes(b"%PDF-1.4 staged")
    with pytest.raises(WriteBlocked) as ei:
        add_book(path=str(staged), title="T", authors="A &amp; B")
    assert ei.value.detail["entity"] == "&amp;"


# --- add_format ---------------------------------------------------------------
# For a record whose only format no parser reads (a .cbz/.cbr comic, a .mobi) and which
# has been converted. The gate that matters: `calibredb add_format` REPLACES a same-type
# format silently, with no undo -- so a second PDF over an existing PDF destroys it.


def test_add_format_refuses_replacing_an_existing_format(library, tmp_path):
    """The real hazard. A CBR-only record gaining a PDF is fine; a PDF over a PDF is loss."""
    import calibre_core.application.writes as w

    library.add(1, "Some Comic", fmt="PDF")
    staged = tmp_path / "again.pdf"
    staged.write_bytes(b"%PDF-1.4 second")
    with pytest.raises(WriteBlocked) as ei:
        w.add_format(book_id=1, path=str(staged), backup_dir=str(tmp_path / "bk"))
    assert ei.value.detail["format"] == "PDF"
    assert ei.value.detail["hint"] == "force=True"
    assert "PDF" in ei.value.detail["existing"]


def test_add_format_allows_a_NEW_format_type(library, tmp_path, monkeypatch):
    """A CBR-only record gaining a PDF is the whole use case — it must not be refused
    by the replace guard, which keys on the format TYPE, not on the record."""
    import calibre_core.application.writes as w

    library.add(1, "Some Comic", fmt="CBR", content=b"Rar!fixture")
    staged = tmp_path / "converted.pdf"
    staged.write_bytes(b"%PDF-1.4 converted")
    # stop before shelling out: this asserts the GATES pass, not that calibredb works
    monkeypatch.setattr("calibre_core.infrastructure.calibredb.gui_is_open", lambda: True)
    monkeypatch.setattr("calibre_core.infrastructure.calibredb._content_server_url", lambda: None)
    with pytest.raises(WriteBlocked) as ei:
        w.add_format(book_id=1, path=str(staged), backup_dir=str(tmp_path / "bk"))
    assert "GUI is open" in str(ei.value)


def test_content_server_probe_tries_the_configured_port_first(tmp_path, monkeypatch):
    """Calibre moves its server off 8080 when that port is taken (Obsidian holds it
    here). The probe guessed 8080/8181 only, missed a server on 8081, and blocked
    every write with the GUI open even though local write was on."""
    import calibre_core.infrastructure.calibredb as cdb

    cfg = tmp_path / "server-config.txt"
    cfg.write_text("# Allow un-authenticated local connections\nlocal_write True\nport 8081")
    monkeypatch.setattr(cdb, "SERVER_CONFIG_FILE", cfg)
    assert cdb._candidate_ports() == [8081, 8080, 8181]

    cfg.write_text("local_write True\nport 8080")
    assert cdb._candidate_ports() == [8080, 8181]


def test_gui_open_never_routes_a_non_configured_library_to_the_server(library, monkeypatch):
    """The content server writes to its own (live) library. A write aimed at any
    other library — a test fixture, an export — must refuse, even if a server is up."""
    import calibre_core.infrastructure.calibredb as cdb

    monkeypatch.setattr(cdb, "gui_is_open", lambda: True)
    monkeypatch.setattr(cdb, "_content_server_url", lambda: "http://localhost:8081/#Live")
    monkeypatch.setattr(cdb.subprocess, "run", lambda *a, **k: pytest.fail("calibredb was run"))
    with pytest.raises(WriteBlocked, match="not the configured library"):
        cdb.run_calibredb(["set_metadata", "1", "--field", "title:x"])


def test_gui_closed_refuses_a_non_configured_library_under_a_database_override(
    library, monkeypatch
):
    """A database override (macos-env.txt) wins over --with-library for every calibre binary,
    so a write aimed at a fixture or an export would land in the live database."""
    import calibre_core.infrastructure.calibredb as cdb

    monkeypatch.setattr(cdb, "gui_is_open", lambda: False)
    monkeypatch.setattr(cdb, "override_db_path", lambda: Path("/live/metadata.db"))
    monkeypatch.setattr(cdb.subprocess, "run", lambda *a, **k: pytest.fail("calibredb was run"))
    with pytest.raises(WriteBlocked, match="database override"):
        cdb.run_calibredb(["set_metadata", "1", "--field", "title:x"])


def test_gui_closed_without_an_override_writes_the_named_library(library, monkeypatch):
    """No redirect, no refusal: a write to another library goes to that library."""
    import calibre_core.infrastructure.calibredb as cdb

    seen = {}

    def fake_run(cmd, **_):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(cdb, "gui_is_open", lambda: False)
    monkeypatch.setattr(cdb, "override_db_path", lambda: None)
    monkeypatch.setattr(cdb, "calibredb_path", lambda: "calibredb")
    monkeypatch.setattr(cdb.subprocess, "run", fake_run)
    assert cdb.run_calibredb(["list"]) == "ok"
    assert seen["cmd"][-2:] == ["--with-library", str(cdb.library_path())]


def test_calibredb_runs_without_proxy_variables(library, monkeypatch):
    """A proxy makes calibredb print 'Using proxies: {...}' as stdout's first line, which
    the content-server probe then took for the library id (2026-11-06, opencode's shell)."""
    import calibre_core.infrastructure.calibredb as cdb

    for var in ("HTTP_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://127.0.0.1:8118")
    monkeypatch.setenv("NO_PROXY", "localhost")
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw["env"]
        return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

    monkeypatch.setattr(cdb, "gui_is_open", lambda: False)
    monkeypatch.setattr(cdb, "override_db_path", lambda: None)
    monkeypatch.setattr(cdb, "calibredb_path", lambda: "calibredb")
    monkeypatch.setattr(cdb.subprocess, "run", fake_run)
    assert cdb.run_calibredb(["list"]) == "ok"
    assert not {"HTTP_PROXY", "https_proxy", "ALL_PROXY"} & set(seen["env"])
    assert seen["env"]["NO_PROXY"] == "localhost"  # only proxy variables are dropped


def test_content_server_probe_falls_back_to_guesses_without_a_config(tmp_path, monkeypatch):
    import calibre_core.infrastructure.calibredb as cdb

    monkeypatch.setattr(cdb, "SERVER_CONFIG_FILE", tmp_path / "absent.txt")
    assert cdb._candidate_ports() == [8080, 8181]


def test_add_format_refuses_unknown_book_id(library, tmp_path):
    import calibre_core.application.writes as w

    library.add(1, "Some Book")
    staged = tmp_path / "x.pdf"
    staged.write_bytes(b"%PDF-1.4 x")
    with pytest.raises(WriteBlocked) as ei:
        w.add_format(book_id=999999, path=str(staged), backup_dir=str(tmp_path / "bk"))
    assert "999999" in str(ei.value)


def test_add_format_refuses_missing_and_extensionless(library, tmp_path):
    import calibre_core.application.writes as w

    library.add(1, "Some Book")
    with pytest.raises(WriteBlocked):
        w.add_format(book_id=1, path=str(tmp_path / "nope.pdf"))
    noext = tmp_path / "noextension"
    noext.write_bytes(b"data")
    with pytest.raises(WriteBlocked):
        w.add_format(book_id=1, path=str(noext))


def test_backup_db_never_overwrites_same_second_backup(library, tmp_path, monkeypatch):
    """Two writes within the same second must preserve both backups via exclusive create."""
    import calibre_core.infrastructure.calibredb as cdb

    library.add(1, "First")
    monkeypatch.setattr(cdb.time, "strftime", lambda fmt: "20261213-120000")
    bk_dir = tmp_path / "backups"
    first = Path(cdb.backup_db(str(bk_dir)))
    first_bytes = first.read_bytes()
    library.add(2, "Second")
    second = Path(cdb.backup_db(str(bk_dir)))
    assert first != second
    assert first.read_bytes() == first_bytes
    assert second.read_bytes() != first_bytes


def test_check_duplicate_warns_on_non_transitive_dupok_chain(library):
    """1 paired with 2 and 2 paired with 3 does NOT excuse 1 against 3."""
    library.add_dupok_column()
    for bid in (1, 2, 3):
        library.add(bid, "Shared Title", authors="One Author")
    library.pair_dupok(1, 2)
    library.pair_dupok(2, 3)
    r = check_duplicate(title="Shared Title", authors="One Author")
    assert r["verdict"] == "warn"


# --------------------------------------------------------------------------
# size/hash & multi-format duplicate edge paths
# --------------------------------------------------------------------------


def test_same_size_different_bytes_warns_without_inconclusive_note(library, tmp_path):
    """Same byte length with different bytes is a `size` warning, not a `sha256` block."""
    library.add(1, "Existing", content=b"AAAA1111")
    staged = tmp_path / "other.pdf"
    staged.write_bytes(b"BBBB2222")
    r = check_duplicate(staged_path=str(staged), title="Other", authors="Someone Else")
    assert r["verdict"] == "warn"
    assert len(r["signals"]) == 1
    assert r["signals"][0]["signal"] == "size"
    assert "hash inconclusive" not in r["signals"][0]["detail"]


def test_same_size_with_missing_library_file_marks_hash_inconclusive(library, tmp_path):
    """When the catalogue file is absent on disk, size still warns and notes hash inconclusive."""
    library.add(1, "Ghost File", content=b"AAAA1111", on_disk=False)
    staged = tmp_path / "incoming.pdf"
    staged.write_bytes(b"AAAA1111")
    r = check_duplicate(staged_path=str(staged), title="Other", authors="Someone Else")
    assert r["verdict"] == "warn"
    assert r["signals"][0]["signal"] == "size"
    assert "hash inconclusive" in r["signals"][0]["detail"]


def test_same_size_when_sha256_raises_oserror_marks_hash_inconclusive(
    library, tmp_path, monkeypatch
):
    """An unreadable candidate file degrades gracefully to a size warning rather than crashing."""
    library.add(1, "Existing", content=b"AAAA1111")
    staged = tmp_path / "incoming.pdf"
    staged.write_bytes(b"AAAA1111")
    monkeypatch.setattr(
        "calibre_core.application.writes.sha256",
        lambda _p: (_ for _ in ()).throw(OSError("input/output error")),
    )
    r = check_duplicate(staged_path=str(staged), title="Other", authors="Someone Else")
    assert r["verdict"] == "warn"
    assert r["signals"][0]["signal"] == "size"
    assert "hash inconclusive" in r["signals"][0]["detail"]


def test_title_author_signal_deduplicates_multi_format_books(library):
    """A book with PDF and EPUB rows in `data` produces one title+author signal, not two."""
    pdf = library.add(1, "Dual Format Book", authors="Jane Writer", fmt="PDF")
    con = sqlite3.connect(library.db)
    con.execute(
        "INSERT INTO data (book, format, uncompressed_size, name) VALUES (1,'EPUB',10,?)",
        (pdf.stem,),
    )
    con.commit()
    con.close()

    r = check_duplicate(title="Dual Format Book", authors="Jane Writer")
    matches = [s for s in r["signals"] if s["signal"] == "title+author"]
    assert len(matches) == 1 and matches[0]["book_id"] == 1


# --------------------------------------------------------------------------
# add_book, add_format, remove_identifier, set_book_metadata execution paths
# --------------------------------------------------------------------------


def test_add_book_blocks_on_duplicate_and_allows_force_with_tags_and_isbn(
    library, tmp_path, monkeypatch
):
    library.add(1, "Existing", authors="A Writer", isbn="9781119744825")
    staged = tmp_path / "new.pdf"
    staged.write_bytes(b"%PDF-1.4\nunique\n")

    with pytest.raises(WriteBlocked, match="guaranteed duplicate"):
        add_book(
            str(staged),
            title="New",
            authors="Other",
            isbn="9781119744825",
            backup_dir=str(tmp_path / "bk"),
        )

    captured: list[list[str]] = []

    def fake_run(args: list[str]) -> str:
        captured.append(args)
        return "Added book ids: 42"

    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", fake_run)
    out = add_book(
        str(staged),
        title="New",
        authors="Other",
        tags="math,optics",
        isbn="9781119744825",
        backup_dir=str(tmp_path / "bk"),
        force=True,
    )
    assert out["ok"] is True
    assert out["book_ids"] == [42]
    assert Path(out["db_backup"]).exists()
    assert "--tags" in captured[0] and "math,optics" in captured[0]
    assert "--identifier" in captured[0] and "isbn:9781119744825" in captured[0]


def test_add_book_raises_when_calibredb_reports_no_new_ids(library, tmp_path, monkeypatch):
    staged = tmp_path / "book.pdf"
    staged.write_bytes(b"%PDF-1.4\nbody\n")
    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", lambda _args: "")
    with pytest.raises(WriteBlocked, match="reported no new book id"):
        add_book(str(staged), title="New", authors="Author", backup_dir=str(tmp_path / "bk"))


def test_add_format_succeeds_for_new_and_forced_replace_and_verifies_db(
    library, tmp_path, monkeypatch
):
    pdf = library.add(1, "Comic", fmt="CBR", content=b"Rar!data")
    staged_pdf = tmp_path / "converted.pdf"
    staged_pdf.write_bytes(b"%PDF-1.4\nconverted\n")

    def fake_add_format(_args: list[str]) -> str:
        con = sqlite3.connect(library.db)
        con.execute(
            "INSERT OR REPLACE INTO data (book, format, uncompressed_size, name) "
            "VALUES (1,'PDF',20,?)",
            (pdf.stem,),
        )
        con.commit()
        con.close()
        return "added"

    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", fake_add_format)
    out = add_format(1, str(staged_pdf), backup_dir=str(tmp_path / "bk"))
    assert out["ok"] is True and out["added"] == "PDF" and out["replaced"] is False
    assert "PDF" in out["formats"]

    replaced = add_format(1, str(staged_pdf), backup_dir=str(tmp_path / "bk"), force=True)
    assert replaced["ok"] is True and replaced["replaced"] is True

    staged_epub = tmp_path / "ghost.epub"
    staged_epub.write_bytes(b"epub")
    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", lambda _args: "noop")
    with pytest.raises(WriteBlocked, match="still has no EPUB"):
        add_format(1, str(staged_epub), backup_dir=str(tmp_path / "bk"))


def test_remove_identifier_drops_target_and_verifies_removal(library, tmp_path, monkeypatch):
    library.add(1, "Book", isbn="9780367860271")
    con = sqlite3.connect(library.db)
    con.execute("INSERT INTO identifiers (book, type, val) VALUES (1,'doi','10.1000/abc')")
    con.commit()
    con.close()

    def fake_remove(args: list[str]) -> str:
        assert "identifiers:isbn:9780367860271" in args
        con2 = sqlite3.connect(library.db)
        con2.execute("DELETE FROM identifiers WHERE book=1 AND type='doi'")
        con2.commit()
        con2.close()
        return "updated"

    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", fake_remove)
    out = remove_identifier(1, "doi", backup_dir=str(tmp_path / "bk"))
    assert out["ok"] is True
    assert out["removed"] == {"doi": "10.1000/abc"}
    assert out["after"] == {"isbn": "9780367860271"}

    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", lambda _args: "noop")
    with pytest.raises(WriteBlocked, match="survived the write"):
        remove_identifier(1, "isbn", backup_dir=str(tmp_path / "bk"))


def test_set_book_metadata_merges_identifiers_and_reports_merge_note(
    library, tmp_path, monkeypatch
):
    library.add(1, "Book", isbn="9780367860271")
    con = sqlite3.connect(library.db)
    con.execute("INSERT INTO identifiers (book, type, val) VALUES (1,'zotero','ABC123')")
    con.commit()
    con.close()

    seen: list[list[str]] = []

    def fake_run(args: list[str]) -> str:
        seen.append(args)
        return "ok"

    monkeypatch.setattr("calibre_core.application.writes.run_calibredb", fake_run)
    out = set_book_metadata(
        1,
        {"Identifiers": "doi:10.1000/xyz"},
        backup_dir=str(tmp_path / "bk"),
    )
    assert out["ok"] is True
    assert out["identifiers_merged"]["before"] == {"isbn": "9780367860271", "zotero": "ABC123"}
    assert "doi:10.1000/xyz" in out["identifiers_merged"]["written"]
    assert "zotero:ABC123" in out["identifiers_merged"]["written"]
    assert any("zotero:ABC123" in arg for arg in seen[0])


# --------------------------------------------------------------------------
# calibredb infrastructure adapter edge paths
# --------------------------------------------------------------------------


def test_calibredb_path_checks_fallbacks_and_raises_when_absent(tmp_path, monkeypatch):
    import calibre_core.infrastructure.calibredb as cdb

    monkeypatch.setattr(cdb.shutil, "which", lambda _name: "/usr/local/bin/calibredb")
    assert cdb.calibredb_path() == "/usr/local/bin/calibredb"

    fake_bin = tmp_path / "calibredb"
    fake_bin.write_text("#!/bin/sh\n")
    monkeypatch.setattr(cdb.shutil, "which", lambda _name: None)
    monkeypatch.setattr(cdb, "_CALIBREDB_FALLBACKS", (str(fake_bin),))
    assert cdb.calibredb_path() == str(fake_bin)

    monkeypatch.setattr(cdb, "_CALIBREDB_FALLBACKS", (str(tmp_path / "missing"),))
    with pytest.raises(WriteBlocked, match="calibredb not found"):
        cdb.calibredb_path()


def test_gui_is_open_reflects_pgrep_returncode(real_calibredb_probes, monkeypatch):
    import calibre_core.infrastructure.calibredb as cdb

    monkeypatch.setattr(
        cdb.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0),
    )
    assert cdb.gui_is_open() is True

    monkeypatch.setattr(
        cdb.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1),
    )
    assert cdb.gui_is_open() is False


def test_configured_port_returns_none_when_file_has_no_port_line(tmp_path, monkeypatch):
    import calibre_core.infrastructure.calibredb as cdb

    cfg = tmp_path / "server-config.txt"
    cfg.write_text("local_write True\nport not-a-number\n")
    monkeypatch.setattr(cdb, "SERVER_CONFIG_FILE", cfg)
    assert cdb._configured_port() is None


def test_content_server_url_probes_candidates_offline(real_calibredb_probes, monkeypatch):
    import urllib.request

    import calibre_core.infrastructure.calibredb as cdb

    class _FakeResp:
        def __init__(self, status: int):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cdb, "_candidate_ports", lambda: [8081, 8082, 8080])
    monkeypatch.setattr(cdb, "calibredb_path", lambda: "calibredb")

    def fake_urlopen(url: str, timeout: int = 2):
        if ":8081" in url:
            raise urllib.error.URLError("connection refused")
        if ":8082" in url:
            return _FakeResp(503)
        return _FakeResp(200)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(
        cdb.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(
            cmd, 0, stdout="Calibre_Library\n", stderr=""
        ),
    )
    assert cdb._content_server_url() == "http://localhost:8080/#Calibre_Library"

    # Non-zero calibredb list skips the server and returns None.
    monkeypatch.setattr(
        cdb.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="denied"),
    )
    assert cdb._content_server_url() is None


def test_backup_db_cleans_up_partial_file_on_copy_failure(library, tmp_path, monkeypatch):
    import calibre_core.infrastructure.calibredb as cdb

    library.add(1, "A Book")
    bk_dir = tmp_path / "backups"
    monkeypatch.setattr(
        cdb.shutil,
        "copyfileobj",
        lambda _src, _dst: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError, match="disk full"):
        cdb.backup_db(str(bk_dir))
    assert list(bk_dir.iterdir()) == []


def test_run_calibredb_routes_configured_library_via_server_and_reports_failure(
    library, monkeypatch
):
    import calibre_core.infrastructure.calibredb as cdb

    seen: dict[str, list[str]] = {}

    def fake_run(cmd: list[str], **_kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, stdout="  ok  ", stderr="")

    monkeypatch.setattr(cdb, "configured_library", lambda: library.root)
    monkeypatch.setattr(cdb, "gui_is_open", lambda: True)
    monkeypatch.setattr(cdb, "_content_server_url", lambda: "http://localhost:8081/#Live")
    monkeypatch.setattr(cdb, "calibredb_path", lambda: "calibredb")
    monkeypatch.setattr(cdb.subprocess, "run", fake_run)

    assert cdb.run_calibredb(["list"]) == "ok"
    assert seen["cmd"][-2:] == ["--with-library", "http://localhost:8081/#Live"]

    monkeypatch.setattr(
        cdb.subprocess,
        "run",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom"),
    )
    with pytest.raises(WriteBlocked, match="calibredb failed: boom"):
        cdb.run_calibredb(["list"])
