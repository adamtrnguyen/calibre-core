"""Read-only metadata audit over the catalogue.

Reports records that are candidates for ISBN-first metadata cleanup: no valid
ISBN, no publisher, no pubdate, a placeholder author, a filename masquerading as
a title, no tags. Writes nothing to Calibre — the output is a queue for a human
or for `openlibrary.py` to enrich.

It is pure Calibre logic (it imports only `calibre_core` and the standard library),
which is why it lives here and not in a retrieval repo.

`pymupdf` is needed ONLY for `--scan-missing-isbns` and is imported inside the
worker, so the audit proper runs with the package's base dependencies. Install
the `pdf` extra to enable scanning.
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import re
import subprocess
import sys
from collections.abc import Callable
from concurrent import futures
from pathlib import Path
from typing import Any

from calibre_core.domain.book import Book
from calibre_core.domain.isbn import clean_isbn, valid_isbn
from calibre_core.infrastructure.duplicates import title_groups
from calibre_core.infrastructure.records import load_books
from calibre_core.infrastructure.sqlite import db_for

UNKNOWN_AUTHORS = {
    "",
    "unknown",
    "unknown author",
    "administrator",
    "administrateur",
    "owner",
    "calibre",
}
JUNK_TITLE_PATTERNS = [
    re.compile(r"^microsoft word\s*-", re.IGNORECASE),
    re.compile(r"\bebok\b", re.IGNORECASE),
    re.compile(r"\.(pdf|epub|mobi|azw3|djvu|rtf)$", re.IGNORECASE),
    re.compile(r"^b0[0-9a-z]{8}\b", re.IGNORECASE),
]
# A labelled ISBN as copyright pages write it. The label is left IN the match on purpose:
# `clean_isbn` already strips an `ISBN`/`ISBN-13:` prefix, so re-scanning each match for a
# "bare" number was not merely redundant -- it LOST ISBNs. On `ISBN-10 0262035618` the inner
# scan ran the label's own `10` into the digit run and the 12-digit result failed the checksum.
ISBN_CANDIDATE = re.compile(
    r"(?:ISBN(?:-1[03])?[\s:]*)(97[89][-\s]?)?(?:\d[-\s]?){9,12}[\dxX]",
    re.IGNORECASE,
)


def record_isbn(book: Book) -> str:
    isbn = clean_isbn(book.isbn)
    return isbn if valid_isbn(isbn) else ""


def missing_pubdate(book: Book) -> bool:
    # Calibre stores "no date" as year 0101, not NULL, so an emptiness test alone
    # reports every undated book as dated.
    value = book.pubdate or ""
    return not value or value.startswith("0101-")


def missing_publisher(book: Book) -> bool:
    return not (book.publisher or "").strip()


def bad_author(book: Book) -> bool:
    authors = book.authors_str.strip()
    return authors.lower() in UNKNOWN_AUTHORS


def junk_title(book: Book) -> bool:
    title = (book.title or "").strip()
    return not title or any(p.search(title) for p in JUNK_TITLE_PATTERNS)


def file_exts(book: Book) -> set[str]:
    return {p.suffix.lower().lstrip(".") for p in book.formats}


def pdf_paths(book: Book) -> list[Path]:
    return [p for p in book.formats if p.suffix.lower() == ".pdf"]


def extract_isbns_from_text(text: str) -> list[str]:
    """Valid ISBNs in `text`, ISBN-13 first — the 13 is the one worth looking up."""
    values = {i for m in ISBN_CANDIDATE.finditer(text) if valid_isbn(i := clean_isbn(m.group(0)))}
    return sorted(values, key=lambda s: (len(s) != 13, s))


def _scan_pdf_text_layer(path: Path, pages_each_end: int) -> dict[str, Any]:
    """Front and back matter of one PDF -> the ISBNs printed in it.

    Runs in a subprocess (see `scan_pdf_for_isbns`), so an exception here is
    reported as data rather than killing the audit.
    """
    try:
        import pymupdf
    except Exception as exc:  # noqa: BLE001 - not just ImportError; see below
        # Broader than ImportError on purpose. A pymupdf install can fail at
        # import for reasons that are not a missing module -- a mismatched or
        # unloadable native library raises from the C extension, and on this
        # machine that is the likelier failure than the package being absent.
        # Either way the answer is the same: report it per file and keep auditing.
        return {"path": str(path), "error": f"pymupdf unavailable: {exc} (install the 'pdf' extra)"}

    try:
        chunks: list[str] = []
        with pymupdf.open(path) as doc:
            count = len(doc)
            indices = list(range(min(pages_each_end, count)))
            start_last = max(0, count - pages_each_end)
            indices.extend(i for i in range(start_last, count) if i not in indices)
            for i in indices:
                chunks.append(doc[i].get_text() or "")
        text = "\n".join(chunks)
        return {"path": str(path), "isbns": extract_isbns_from_text(text), "text_chars": len(text)}
    except Exception as exc:  # noqa: BLE001 - report bad PDFs, keep auditing
        return {"path": str(path), "error": f"{type(exc).__name__}: {exc}"}


def scan_pdf_for_isbns(path: Path, pages_each_end: int, timeout: int) -> dict[str, Any]:
    """Scan one PDF in a child process so a hostile file cannot take the run down.

    The isolation is the point: a malformed page tree can make pymupdf spin
    indefinitely, and there is no in-process timeout for that. A subprocess has
    one, and a crashed worker costs one record.

    Re-entry is `-m calibre_core.application.audit`, NOT `__file__`. As a script in another
    repo this re-invoked its own path, which stops working the moment the code is
    installed as a package (a wheel, a zipimport) rather than sitting on disk as
    the file that started the process.
    """
    cmd = [
        sys.executable,
        "-m",
        "calibre_core.application.audit",
        "--scan-one-pdf",
        str(path),
        "--pages-each-end",
        str(pages_each_end),
    ]
    try:
        completed = subprocess.run(
            cmd, check=False, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return {"path": str(path), "error": f"timeout after {timeout}s"}

    if completed.returncode != 0:
        error = (completed.stderr or completed.stdout or "").strip().splitlines()
        detail = error[-1] if error else f"exit code {completed.returncode}"
        return {"path": str(path), "error": detail[:240]}
    try:
        return json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        return {"path": str(path), "error": f"invalid worker json: {exc}"}


def run_pdf_scans(
    jobs: list[tuple[Book, Path]],
    pages_each_end: int,
    scan_timeout: int,
    scan_workers: int,
    progress_every: int,
    *,
    scan_fn: Callable[[Path, int, int], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Scan every job concurrently, returning results in the ORDER GIVEN.

    Order is restored deliberately: `as_completed` yields in finish order, so a
    report built straight off it would reshuffle on every run and diff against
    itself. An audit is something you compare to yesterday's.
    """
    if not jobs:
        return []

    scanner = scan_fn if scan_fn is not None else scan_pdf_for_isbns
    scan_workers = max(1, scan_workers)
    results_by_id: dict[int, dict[str, Any]] = {}
    with futures.ThreadPoolExecutor(max_workers=scan_workers) as executor:
        pending = {
            executor.submit(scanner, pdf, pages_each_end, scan_timeout): (book, pdf)
            for book, pdf in jobs
        }
        for completed_count, future in enumerate(futures.as_completed(pending), start=1):
            book, pdf = pending[future]
            try:
                result = future.result()
            except Exception as exc:  # noqa: BLE001 - keep the audit moving
                result = {"path": str(pdf), "error": f"{type(exc).__name__}: {exc}"}
            results_by_id[int(book.id)] = {
                "id": book.id,
                "title": book.title,
                "authors": book.authors_str,
                **result,
            }
            if progress_every > 0 and (
                completed_count == 1
                or completed_count == len(jobs)
                or completed_count % progress_every == 0
            ):
                # `book.id`, not `book['id']`. The version this moved from used
                # subscript here and `Book` is a frozen dataclass, so the FIRST
                # progress line raised TypeError -- and this line fires on
                # completed_count == 1, which made `--scan-missing-isbns`
                # unusable at any --progress-every above 0 (default 25).
                title = str(book.title or "").replace("\n", " ")[:90]
                print(
                    f"scan {completed_count}/{len(jobs)}: id={book.id} {title}",
                    file=sys.stderr,
                    flush=True,
                )

    return [results_by_id[int(book.id)] for book, _pdf in jobs if int(book.id) in results_by_id]


def _select_scan_jobs(
    books: list[Book],
    *,
    scan_missing: bool,
    limit_scan: int,
) -> list[tuple[Book, Path]]:
    if not scan_missing:
        return []
    targets = [b for b in books if not record_isbn(b) and pdf_paths(b)]
    budget = min(len(targets), limit_scan) if limit_scan > 0 else len(targets)
    return [(book, pdf_paths(book)[0]) for book in targets[:budget]]


def _book_issues(book: Book, isbn: str) -> list[str]:
    checks = (
        ("missing-isbn", not isbn),
        ("missing-publisher", missing_publisher(book)),
        ("missing-pubdate", missing_pubdate(book)),
        ("bad-author", bad_author(book)),
        ("junk-title", junk_title(book)),
        ("missing-tags", not book.tags),
    )
    return [label for label, flagged in checks if flagged]


def _classify_book(book: Book, scan: dict[str, Any] | None) -> dict[str, Any]:
    isbn = record_isbn(book)
    return {
        "id": book.id,
        "title": book.title,
        "authors": book.authors_str,
        "isbn": isbn,
        "publisher": book.publisher or "",
        "pubdate": book.pubdate or "",
        "tags": list(book.tags),
        "formats": [str(p) for p in book.formats],
        "format_exts": sorted(file_exts(book)),
        "issues": _book_issues(book, isbn),
        "scan": scan,
    }


def _scan_stats(isbn_scan: list[dict[str, Any]], scan_timeout: int) -> dict[str, int]:
    timeout_msg = f"timeout after {scan_timeout}s"
    with_isbn = single = multi = clean_miss = errors = timeouts = 0
    for r in isbn_scan:
        isbns = r.get("isbns") or []
        err = r.get("error")
        if isbns:
            with_isbn += 1
            single += len(isbns) == 1
            multi += len(isbns) > 1
        elif not err:
            clean_miss += 1
        if err:
            errors += 1
            timeouts += err == timeout_msg
    return {
        "scanned_pdf_candidates": len(isbn_scan),
        "scanned_pdfs_with_isbn": with_isbn,
        "single_isbn_scan_hits": single,
        "multi_isbn_scan_hits": multi,
        "no_isbn_no_error": clean_miss,
        "scan_errors": errors,
        "scan_timeouts": timeouts,
    }


def classify(
    books: list[Book],
    library: Path,
    scan_missing: bool = False,
    pages_each_end: int = 8,
    scan_timeout: int = 20,
    limit_scan: int = 0,
    progress_every: int = 25,
    scan_workers: int = 4,
) -> dict[str, Any]:
    """The report, as data. Rendering is `write_markdown`'s job."""
    # Duplicate detection is `duplicates.title_groups`, not a local title match.
    # It keys on title AND first-author surname and honours #dupok, neither of
    # which the original did -- on title alone it reported 7 groups over the live
    # library and 4 were different books that merely share a title (Lang vs Artin
    # *Algebra*, Friedberg vs Shilov *Linear Algebra*, Arthur vs Copi
    # *Introduction to Logic*, Corson vs Buchman *Stage Makeup*). No normaliser
    # change fixes those; the author has to be in the key.
    #
    # `db=` is threaded through so this reads the SAME library the records came
    # from. Without it `title_groups()` falls back to $CALIBRE_LIBRARY while
    # `load_books` was given an explicit library, and the report silently mixes
    # two catalogues: records from one, duplicate groups from the other.
    duplicate_groups = [
        [{"id": b.id, "title": b.title, "authors": b.authors_str} for b in group]
        for group in title_groups(db=db_for(library))
    ]

    scan_jobs = _select_scan_jobs(books, scan_missing=scan_missing, limit_scan=limit_scan)
    isbn_scan = run_pdf_scans(
        scan_jobs,
        pages_each_end=pages_each_end,
        scan_timeout=scan_timeout,
        scan_workers=scan_workers,
        progress_every=progress_every,
    )
    scan_by_id = {int(r["id"]): r for r in isbn_scan}
    records = [_classify_book(book, scan_by_id.get(int(book.id))) for book in books]

    issue_counts = collections.Counter(issue for r in records for issue in r["issues"])
    format_counts = collections.Counter(ext for r in records for ext in r["format_exts"])
    safe_isbn_lookup = [
        r
        for r in records
        if r["isbn"] and ("missing-publisher" in r["issues"] or "missing-pubdate" in r["issues"])
    ]
    extract_candidates = [
        r for r in records if "missing-isbn" in r["issues"] and "pdf" in r["format_exts"]
    ]

    return {
        "summary": {
            "books": len(records),
            "issue_counts": dict(issue_counts.most_common()),
            "format_counts": dict(format_counts.most_common()),
            "records_with_isbn": sum(1 for r in records if r["isbn"]),
            "safe_existing_isbn_lookup_candidates": len(safe_isbn_lookup),
            "pdf_isbn_extraction_candidates": len(extract_candidates),
            **_scan_stats(isbn_scan, scan_timeout),
            "scan_timeout_seconds": scan_timeout if scan_missing else 0,
            "scan_limit": limit_scan if scan_missing else 0,
            "scan_workers": scan_workers if scan_missing else 0,
            "duplicate_title_groups": len(duplicate_groups),
        },
        "records": records,
        "safe_existing_isbn_lookup": safe_isbn_lookup,
        "pdf_isbn_extraction_candidates": extract_candidates,
        "isbn_scan": isbn_scan,
        "duplicate_title_groups": duplicate_groups,
    }


def short_record(r: dict[str, Any]) -> str:
    return f"- `{r['id']}` {r.get('title') or ''} — {r.get('authors') or ''}"


def _summary_lines(summary: dict[str, Any]) -> list[str]:
    return [
        "# Calibre Metadata Audit",
        "",
        f"Generated: {dt.datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
        "## Summary",
        "",
        f"- Books: {summary['books']}",
        f"- Records with valid ISBN: {summary['records_with_isbn']}",
        "- Existing-ISBN metadata-fill candidates: "
        f"{summary['safe_existing_isbn_lookup_candidates']}",
        f"- PDF ISBN extraction candidates: {summary['pdf_isbn_extraction_candidates']}",
        f"- Scanned PDF candidates: {summary['scanned_pdf_candidates']}",
        f"- Scanned PDFs with ISBN found: {summary['scanned_pdfs_with_isbn']}",
        f"- Single-ISBN scan hits: {summary.get('single_isbn_scan_hits', 0)}",
        f"- Multi-ISBN scan hits: {summary.get('multi_isbn_scan_hits', 0)}",
        f"- No-ISBN/no-error scans: {summary.get('no_isbn_no_error', 0)}",
        f"- PDF scan errors: {summary.get('scan_errors', 0)}",
        f"- PDF scan timeouts: {summary.get('scan_timeouts', 0)}",
        f"- Duplicate normalized-title groups: {summary['duplicate_title_groups']}",
        "",
        "## Issue Counts",
        "",
        *(f"- `{issue}`: {count}" for issue, count in summary["issue_counts"].items()),
        "",
        "## Format Counts",
        "",
        *(f"- `{ext}`: {count}" for ext, count in summary["format_counts"].items()),
    ]


def _capped_section(
    heading: str,
    items: list[str],
    cap: int,
    *,
    empty: str | None = None,
    show_more: bool = True,
) -> list[str]:
    lines = ["", f"## {heading}", ""]
    if not items:
        if empty is not None:
            lines.append(empty)
        return lines
    lines.extend(items[:cap])
    if show_more and len(items) > cap:
        lines.append(f"- ... {len(items) - cap} more")
    return lines


def _duplicate_group_lines(groups: list[list[dict[str, Any]]], cap: int = 60) -> list[str]:
    lines = ["", "## Duplicate Title Groups", ""]
    for group in groups[:cap]:
        lines.append("")
        lines.extend(short_record(r) for r in group)
    if len(groups) > cap:
        lines.append(f"- ... {len(groups) - cap} more groups")
    return lines


def write_markdown(report: dict[str, Any], path: Path) -> None:
    """Render the report for reading. Lists are capped because the point is a
    queue to work through, not a transcript of the catalogue — the JSON alongside
    it is complete, and every cap prints how many it elided."""
    fill_items = [
        f"{short_record(r)} — ISBN `{r['isbn']}`; issues: {', '.join(r['issues'])}"
        for r in report["safe_existing_isbn_lookup"]
    ]
    found_items = [
        f"- `{r['id']}` {r.get('title')} — found {', '.join(r['isbns'])}"
        for r in report["isbn_scan"]
        if r.get("isbns")
    ]
    error_items = [
        f"- `{r['id']}` {r.get('title')} — {r.get('error')}"
        for r in report["isbn_scan"]
        if r.get("error")
    ]
    bad_items = [
        f"{short_record(r)} — issues: {', '.join(r['issues'])}"
        for r in report["records"]
        if {"bad-author", "junk-title"} & set(r["issues"])
    ]
    lines = [
        *_summary_lines(report["summary"]),
        *_capped_section("Existing-ISBN Fill Candidates", fill_items, cap=80),
        *_capped_section(
            "ISBNs Found By PDF Scan",
            found_items,
            cap=120,
            empty="- None in this scan.",
            show_more=False,
        ),
        *_capped_section(
            "PDF Scan Errors",
            error_items,
            cap=80,
            empty="- None.",
            show_more=False,
        ),
        *_capped_section("Bad/Junk Metadata Queue", bad_items, cap=120),
        *_duplicate_group_lines(report["duplicate_title_groups"], cap=60),
    ]
    path.write_text("\n".join(lines) + "\n")


def audit(library: Path, **kw: Any) -> dict[str, Any]:
    """Load the catalogue and classify it. The one call a consumer needs."""
    return classify(load_books(db=db_for(library)), library, **kw)


def _worker_main(argv: list[str] | None = None) -> int:
    """`python -m calibre_core.application.audit --scan-one-pdf <path>` — the scan subprocess.

    Deliberately minimal and separate from the `calibre-core audit` subcommand:
    this is an internal protocol between `scan_pdf_for_isbns` and its child, one
    JSON object on stdout, and it must not acquire flags or output modes that the
    parent does not send.
    """
    ap = argparse.ArgumentParser(
        prog="python -m calibre_core.application.audit", description=__doc__
    )
    ap.add_argument("--scan-one-pdf", type=Path, required=True)
    ap.add_argument("--pages-each-end", type=int, default=8)
    args = ap.parse_args(argv)
    scanned = _scan_pdf_text_layer(args.scan_one_pdf, args.pages_each_end)
    print(json.dumps(scanned, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(_worker_main())
