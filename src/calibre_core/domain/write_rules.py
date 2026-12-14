"""Domain rules for the write gate — no I/O, no subprocess."""

from __future__ import annotations

import re
from collections.abc import Mapping
from html.entities import html5


class WriteBlocked(Exception):
    """A gate refused the operation. Carries a machine-readable reason."""

    def __init__(self, reason: str, detail: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}


# A decimal or hexadecimal reference (the `;` optional, as HTML decodes it without one),
# or `&name;`. A named one counts only when the name, in any case, is an HTML character
# name, so literal text such as "R&D;" is not taken for escaped text.
_CHAR_REFERENCE = re.compile(r"&#[0-9]+;?|&#[xX][0-9a-fA-F]+;?|&([A-Za-z][A-Za-z0-9]*);")
_NAMED_REFERENCES = frozenset(k.lower() for k in html5 if k.endswith(";"))


def _html_entity(value: str) -> str | None:
    """The first HTML character reference in `value`, or None."""
    for m in _CHAR_REFERENCE.finditer(value):
        if m.group(1) is None or f"{m.group(1).lower()};" in _NAMED_REFERENCES:
            return m.group(0)
    return None


def reject_html_entities(**fields: object) -> None:
    """Refuse HTML-escaped text in metadata headed for calibredb.

    `&` is Calibre's AUTHOR SEPARATOR, so "A &amp; B" is not merely ugly --
    calibredb splits it into "A" plus a phantom author "amp; B". Observed for
    real: authors="Rudolf von Laban &amp; Lisa Ullmann" stored
    ['Rudolf von Laban', 'amp; Lisa Ullmann'] and reported success.

    Enforced because the field it damages worst is the one with NO repair path:
    `set_book_metadata` refuses `authors` unconditionally, so the only fixes are
    remove-and-re-add or the GUI. A gate that permits an unfixable write is not
    a gate -- the same reasoning that put the GUI check and the duplicate check
    in here rather than in a caller's docstring.

    Any HTML character reference is refused: named (`&eacute;`, `&AMP;`), decimal
    (`&#38;`) or hexadecimal (`&#x26;`). An `&` that starts none, as in "A & B" or
    "AT&T", passes.

    Entities arrive from scraped listings, OPF files and XML sidecars, i.e. the
    ordinary sources for this metadata, so this is the common case.

    Non-str values pass through untouched; a `fields` dict legitimately carries
    ints and None.
    """
    for name, value in fields.items():
        if not isinstance(value, str):
            continue
        if ent := _html_entity(value):
            raise WriteBlocked(
                f"{name!r} contains the HTML entity {ent!r} — pass literal "
                f"characters (a real '&', not '&amp;'). In authors '&' is the "
                f"separator, so this would silently create a phantom author.",
                {"field": name, "value": value, "entity": ent},
            )


def metadata_write_block_reason(
    fields: Mapping[str, object],
    *,
    force: bool = False,
) -> tuple[str, dict[str, object]] | None:
    """Return `(reason, detail)` if `set_book_metadata` must block `fields`, else `None`."""
    for name, value in fields.items():
        if isinstance(value, str) and (ent := _html_entity(value)):
            return (
                f"{name!r} contains the HTML entity {ent!r} — pass literal "
                f"characters (a real '&', not '&amp;'). In authors '&' is the "
                f"separator, so this would silently create a phantom author.",
                {"field": name, "value": value, "entity": ent},
            )
    lowered = {k.lower() for k in fields}
    if "authors" in lowered:
        return (
            "refusing to set 'authors' — that moves the book to a different author "
            "directory, not just a rename; use the Calibre GUI",
            {"fields": ["authors"]},
        )
    if "title" in lowered and not force:
        return (
            "setting 'title' renames the on-disk directory — pass force=True once you "
            "have read what goes stale (see this function's docstring)",
            {"fields": ["title"], "hint": "force=True"},
        )
    return None


def enforce_metadata_write_rules(fields: Mapping[str, object], *, force: bool = False) -> None:
    """Raise `WriteBlocked` if `metadata_write_block_reason` refuses `fields`."""
    if blocked := metadata_write_block_reason(fields, force=force):
        raise WriteBlocked(blocked[0], blocked[1])


def calibredb_target_decision(
    *,
    is_configured: bool,
    gui_open: bool,
    override_db: str | None,
    server_url: str | None,
) -> tuple[bool, str]:
    """Decide whether `run_calibredb` may proceed and which target to use.

    Returns `(True, server_url_or_empty)` when allowed, or `(False, reason)`
    when the write must be blocked.
    """
    if not is_configured:
        if gui_open:
            return (
                False,
                "the target is not the configured library and the GUI is open "
                "and the content server writes to its own library — refusing",
            )
        if override_db:
            return (
                False,
                f"the target is not the configured library and calibredb would "
                f"write {override_db} (database override) — refusing",
            )
    if gui_open:
        if server_url:
            return True, server_url
        return (
            False,
            "Calibre GUI is open and no content server with local-write is "
            "reachable. Either close the GUI, or enable the content server: "
            "Preferences → Sharing over the net → Advanced → enable local write, "
            "then Connect/share → Start Content server.",
        )
    return True, ""
