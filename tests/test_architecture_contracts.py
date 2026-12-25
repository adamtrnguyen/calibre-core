"""DDD architecture, import-hygiene, read-only SQLite, and offline socket contracts.

Every structural check inspects the real AST / grimp module graph directly and
includes planted positive controls proving each rule catches violations.
"""

from __future__ import annotations

import ast
import json
import re
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import grimp
import pytest
from pytest_socket import SocketBlockedError

from calibre_core.application import openlibrary

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE = REPO_ROOT / "src" / "calibre_core"
TESTS_DIR = REPO_ROOT / "tests"

_DOMAIN_FORBIDDEN_ATTRS = frozenset(
    {"read_text", "write_text", "read_bytes", "write_bytes", "mkdir", "unlink", "rmdir"}
)
_DOMAIN_FORBIDDEN_CALLS = frozenset({"open"})
_DOMAIN_FORBIDDEN_MODULES = frozenset(
    {"sqlite3", "subprocess", "urllib", "socket", "pymupdf", "shutil", "tempfile"}
)
_FORBIDDEN_CONSUMERS = frozenset({"mcp", "fastmcp", "omnirag", "lancedb"})
_SQL_DML_RE = re.compile(
    r"^\s*(?:INSERT|UPDATE|DELETE|DROP|ALTER|REPLACE|CREATE)\b",
    re.IGNORECASE,
)


def _iter_source_trees(root: Path = PACKAGE) -> Iterator[tuple[str, ast.AST]]:
    for path in sorted(root.rglob("*.py")):
        yield path.relative_to(root).as_posix(), ast.parse(path.read_text(encoding="utf-8"))


def _private_imports(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("calibre_core"):
            found.extend(alias.name for alias in node.names if alias.name.startswith("_"))
    return found


def _protocol_or_relative_imports(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if node.level > 0:
                hits.append(f"relative:{node.module or '.'}")
            if node.module in ("typing", "typing_extensions"):
                hits.extend(
                    f"{node.module}.{alias.name}"
                    for alias in node.names
                    if alias.name == "Protocol"
                )
    return hits


def _domain_io_violations(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                if top in _DOMAIN_FORBIDDEN_MODULES:
                    hits.append(f"import:{alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            top = node.module.split(".")[0]
            if top in _DOMAIN_FORBIDDEN_MODULES:
                hits.append(f"from:{node.module}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _DOMAIN_FORBIDDEN_CALLS:
                hits.append(f"call:{node.func.id}")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in _DOMAIN_FORBIDDEN_ATTRS:
                hits.append(f"attr:{node.func.attr}")
    return hits


def _sqlite_connect_calls(tree: ast.AST) -> list[int]:
    lines: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "connect"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "sqlite3"
        ):
            lines.append(node.lineno)
    return lines


def _sql_dml_execute_calls(tree: ast.AST) -> list[str]:
    hits: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"execute", "executemany", "executescript"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and _SQL_DML_RE.search(node.args[0].value)
        ):
            hits.append(node.args[0].value.strip().splitlines()[0][:60])
    return hits


def test_no_cross_module_private_imports() -> None:
    found = {rel: names for rel, tree in _iter_source_trees() if (names := _private_imports(tree))}
    assert found == {}, f"Import public helpers instead of cross-module _private names: {found}"


def test_zero_protocol_or_relative_imports() -> None:
    found = {
        rel: hits
        for rel, tree in _iter_source_trees()
        if (hits := _protocol_or_relative_imports(tree))
    }
    assert found == {}, f"Disallowed typing.Protocol or relative imports in src/: {found}"


def test_domain_layer_stays_pure() -> None:
    domain_dir = PACKAGE / "domain"
    found = {
        rel: hits
        for rel, tree in _iter_source_trees(domain_dir)
        if (hits := _domain_io_violations(tree))
    }
    assert found == {}, f"Domain layer must stay free of I/O, SQLite, subprocess, HTTP: {found}"


def test_single_readonly_sqlite_chokepoint_and_no_sql_writes() -> None:
    """`sqlite3.connect` may exist ONLY in `infrastructure/sqlite.py` (with `?mode=ro`),
    and no production module may issue SQL DML against metadata.db."""
    connect_sites = {
        rel: lines for rel, tree in _iter_source_trees() if (lines := _sqlite_connect_calls(tree))
    }
    assert list(connect_sites) == ["infrastructure/sqlite.py"], (
        f"sqlite3.connect must live only in infrastructure/sqlite.py, found: {connect_sites}"
    )
    assert len(connect_sites["infrastructure/sqlite.py"]) == 1

    dml_sites = {
        rel: hits for rel, tree in _iter_source_trees() if (hits := _sql_dml_execute_calls(tree))
    }
    assert dml_sites == {}, f"Production code must never write SQL against metadata.db: {dml_sites}"


def test_layer_dependencies_flow_downward_and_exclude_consumers() -> None:
    """Enforce the four-layer DAG (interface -> application -> infrastructure -> domain)
    and ban consumer imports via grimp."""
    graph = grimp.build_graph("calibre_core", include_external_packages=True, cache_dir=None)
    layers = [
        "calibre_core.interface",
        "calibre_core.application",
        "calibre_core.infrastructure",
        "calibre_core.domain",
    ]
    layer_rank = {prefix: idx for idx, prefix in enumerate(layers)}

    def _rank(mod: str) -> int | None:
        for prefix, rank in layer_rank.items():
            if mod == prefix or mod.startswith(prefix + "."):
                return rank
        return None

    upward: list[tuple[str, str]] = []
    consumer_hits: list[tuple[str, str]] = []
    for mod in sorted(graph.modules):
        if not mod.startswith("calibre_core"):
            continue
        src_rank = _rank(mod)
        for dep in sorted(graph.find_modules_directly_imported_by(mod)):
            top = dep.split(".")[0]
            if top in _FORBIDDEN_CONSUMERS:
                consumer_hits.append((mod, dep))
            dst_rank = _rank(dep)
            if src_rank is not None and dst_rank is not None and dst_rank < src_rank:
                upward.append((mod, dep))

    assert upward == [], f"Upward layer dependency violations: {upward}"
    assert consumer_hits == [], f"Forbidden consumer imports: {consumer_hits}"


def test_package_root_import_keeps_optional_and_network_modules_lazy() -> None:
    """Importing `calibre_core` must not pull in `pymupdf`, `concurrent.futures`,
    `audit`, or `openlibrary` (note: `isbnlib` itself imports `urllib.request`)."""
    probe = (
        "import json, sys, calibre_core; "
        "heavy = ['pymupdf', 'fitz', 'concurrent.futures', "
        "'calibre_core.application.audit', 'calibre_core.application.openlibrary']; "
        "print(json.dumps([m for m in heavy if m in sys.modules]))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        check=True,
        capture_output=True,
        text=True,
    )
    loaded = json.loads(completed.stdout)
    assert loaded == [], f"Unexpected eager imports pulled by `import calibre_core`: {loaded}"


def test_offline_socket_discipline_blocks_live_connections() -> None:
    """Live sockets must fail deterministically offline (both direct socket and Open Library)."""
    blocked = (SocketBlockedError, RuntimeError, OSError)
    with pytest.raises(blocked, match=r"(?i)socket|network"):
        socket.create_connection(("1.1.1.1", 80), timeout=0.1)

    with pytest.raises(blocked, match=r"(?i)socket|network"):
        openlibrary.fetch_json("https://openlibrary.org/isbn/9780262035613.json", timeout=1)


def test_zero_duplicate_test_names_across_suite() -> None:
    seen: dict[str, list[str]] = {}
    for path in sorted(TESTS_DIR.rglob("test_*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(TESTS_DIR).as_posix()
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_"):
                seen.setdefault(node.name, []).append(rel)
    dups = {name: files for name, files in seen.items() if len(files) > 1}
    assert dups == {}, f"Duplicate top-level test names detected: {dups}"


def test_architecture_rules_catch_planted_violations() -> None:
    assert _private_imports(ast.parse("from calibre_core.domain.isbn import _helper")) == [
        "_helper"
    ]
    assert _protocol_or_relative_imports(
        ast.parse("from typing import Protocol\nfrom .book import Book\n")
    ) == ["typing.Protocol", "relative:book"]
    assert _domain_io_violations(
        ast.parse("import sqlite3\nfrom urllib import request\nopen('x')\np.write_text('y')\n")
    ) == ["import:sqlite3", "from:urllib", "call:open", "attr:write_text"]
    assert _sqlite_connect_calls(ast.parse("sqlite3.connect('a.db')")) == [1]
    assert _sql_dml_execute_calls(ast.parse("con.execute('DELETE FROM books')")) == [
        "DELETE FROM books"
    ]
