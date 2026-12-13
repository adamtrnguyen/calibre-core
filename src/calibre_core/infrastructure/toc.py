"""Writing a table of contents INTO a library PDF.

Reading an outline is a PDF operation and does not belong here — omni-rag's
parsers do it during ingest, on staged copies, on hosts that have no Calibre
library at all. What belongs here is the *write*: `set_toc` on a file inside
`Author/Title (id)/` mutates a file Calibre owns, and that is this package's
business for the same reason `writes.py` is.

This started life as `_inject` in omni-rag's `scripts/inject_toc.py`, where it
replaced library PDFs **with no GUI gate at all**. Every other write in this
package refuses while the Calibre GUI is open; this one did not, so a batch run
during an open Calibre could swap a file out from under the viewer and the
metadata cache. The gate is the reason the function moved, not a bonus.

WHY THE GATE IS RAISED AND EVERYTHING ELSE IS RETURNED
-----------------------------------------------------
`inject_outline` reports two different KINDS of outcome, so it uses two
mechanisms:

  * `WriteBlocked` — the GUI is open. That is a *batch* precondition: it is
    equally true for every remaining file, so retrying the next one is pointless
    and a caller looping over 700 books wants to stop.
  * `{"ok": False, "reason": ...}` — this one file was left alone (no entries
    survived sanitising, verification failed, it already has an outline). That is
    per-file data the caller aggregates and keeps going.

Collapsing the two would mean either a loop that dies on one bad PDF or a batch
that silently writes nothing 700 times while Calibre is open.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

from calibre_core.domain.write_rules import WriteBlocked
from calibre_core.infrastructure.calibredb import gui_is_open


def _parse_level(raw: object) -> int:
    if isinstance(raw, bool) or raw is None:
        return 1
    if isinstance(raw, (int, float, str)):
        try:
            return max(1, int(raw))
        except ValueError:
            return 1
    return 1


def sanitize_outline(entries: list[dict], page_count: int) -> list[list]:
    """Coerce agent- or parser-supplied entries into what `set_toc` accepts.

    PyMuPDF enforces three rules and raises on violation: the first entry is
    level 1, a level may only step UP by one at a time, and every page target is
    in range. Real extractions break all three — a printed TOC that starts at a
    sub-heading, a jump from level 1 to level 3 where a middle heading was
    missed, and page targets computed from a printed folio with the wrong offset.

    Entries with no title or no integer `pdf_page` are dropped rather than
    repaired: a bookmark with no text is unclickable, and a guessed page is worse
    than a missing one.
    """
    if page_count < 1:
        return []
    out: list[list] = []
    prev = 0
    for e in entries:
        title = " ".join(str(e.get("title", "")).split())
        page = e.get("pdf_page")
        if not title or isinstance(page, bool) or not isinstance(page, int):
            continue
        level = _parse_level(e.get("level", 1))
        level = 1 if not out else min(level, prev + 1)
        out.append([level, title, max(1, min(page, page_count))])
        prev = level
    return out


def has_outline(path: str | Path) -> bool:
    """True if the file carries an outline with at least one titled entry.

    The titled-entry test is not pedantry. Some PDFs ship an outline whose every
    title is empty — structurally present, useless to a reader, and invisible to
    an extractor, which is how such a file lands in an injection work list in the
    first place. Treating it as "has an outline" would make those books
    permanently unfixable.
    """
    import pymupdf

    with pymupdf.open(str(path)) as doc:
        return any(str(t[1]).strip() for t in doc.get_toc(simple=True))


def inject_outline(
    path: str | Path,
    entries: list[dict],
    backup_dir: str | Path,
    replace_existing: bool = False,
) -> dict[str, Any]:
    """Write `entries` as the PDF's outline, atomically, keeping a backup.

    Returns `{"ok": True, "entries": n}` on success, or
    `{"ok": False, "reason": str}` when this file was deliberately left
    untouched. Raises `WriteBlocked` only when the Calibre GUI is open — see the
    module docstring for why those are different.

    The sequence is save-elsewhere, verify, then replace, because the failure
    being defended against is a *successful-looking* save that damages the file.
    `set_toc` rewrites the document structure, so the saved copy is checked for
    the page count, the outline length, and unchanged text on sampled pages
    before it is allowed to become the original. A copy that fails any of those,
    or cannot be reopened at all, is deleted and the original never moves.
    """
    import pymupdf

    path = Path(path)
    if gui_is_open():
        raise WriteBlocked(
            "Calibre GUI is open — close it before rewriting library files",
            {"path": str(path)},
        )
    if not path.exists():
        return {"ok": False, "reason": "file missing"}

    with pymupdf.open(str(path)) as doc:
        if not replace_existing and any(str(t[1]).strip() for t in doc.get_toc(simple=True)):
            return {"ok": False, "reason": "already has an outline (previous run?)"}
        toc = sanitize_outline(entries, doc.page_count)
        if not toc:
            return {"ok": False, "reason": "no injectable entries after sanitizing"}
        sample = [0, doc.page_count // 2]
        before = [doc[i].get_text() for i in sample]
        tmp = path.with_suffix(".tocinject.pdf")
        try:
            doc.set_toc(toc)
            doc.save(str(tmp))
        except Exception as exc:  # noqa: BLE001 - a malformed PDF is one skipped file
            # A save that raises can leave a partial temp file in the book's folder,
            # where Calibre and omni-rag would see it. Remove it; the original is untouched.
            tmp.unlink(missing_ok=True)
            return {"ok": False, "reason": f"save failed: {type(exc).__name__}: {exc}"[:200]}

    try:
        with pymupdf.open(str(tmp)) as chk:
            ok = (
                chk.page_count > 0
                and len(chk.get_toc(simple=True)) == len(toc)
                and [chk[i].get_text() for i in sample] == before
            )
        if not ok:
            tmp.unlink(missing_ok=True)
            return {
                "ok": False,
                "reason": "verification failed on saved copy "
                "(page count / outline length / sampled text mismatch)",
            }
    except Exception as exc:  # noqa: BLE001 - a broken save must never replace the original
        tmp.unlink(missing_ok=True)
        return {"ok": False, "reason": f"saved copy unreadable: {exc}"}

    # The backup is taken only now, once the replacement is known good: copying
    # first would leave a backup behind for every file whose save fails
    # verification.
    try:
        backup = _write_backup(path, Path(backup_dir))
    except OSError as exc:
        # No backup means no way back, so the original stays where it is.
        tmp.unlink(missing_ok=True)
        return {"ok": False, "reason": f"backup failed: {type(exc).__name__}: {exc}"[:200]}
    os.replace(tmp, path)
    return {"ok": True, "entries": len(toc), "backup": str(backup)}


def _write_backup(path: Path, backup_dir: Path) -> Path:
    """Copy `path` into `backup_dir` under a name no earlier backup holds.

    The backup mirrors the original's absolute path under `backup_dir`
    (`<backup_dir>/Users/.../Author/Title (id)/book.pdf`), because one
    `backup_dir` serves a whole batch over a library where two books can hold a
    file of the same name; the mirrored path also says where to restore it. A
    second backup of the same file takes the next free `book.<n>.pdf`, and every
    name is claimed with an exclusive create, so an existing backup is never
    overwritten.
    """
    resolved = path.resolve()
    target_dir = backup_dir.joinpath(*resolved.parent.parts[1:])
    target_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    while True:
        name = path.name if n == 0 else f"{path.stem}.{n}{path.suffix}"
        backup = target_dir / name
        try:
            dst = open(backup, "xb")
        except FileExistsError:
            n += 1
            continue
        # From here the name is ours, so a partial copy is ours to remove.
        try:
            with dst, open(path, "rb") as src:
                shutil.copyfileobj(src, dst)
            shutil.copystat(path, backup)
        except BaseException:
            backup.unlink(missing_ok=True)
            raise
        return backup
