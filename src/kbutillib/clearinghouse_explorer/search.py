"""Bounded clearinghouse search and principal-scoped local text indexing."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import monotonic
from weakref import WeakKeyDictionary

from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema
from kbutillib.domains.kbase.berdl.capability import BerdlCapability
from kbutillib.domains.kbase.berdl.clearinghouse_capability import (
    resolve_alias_observations,
)
from kbutillib.domains.kbase.berdl.clearinghouse_links import GENE_ID_PATTERN
from kbutillib.domains.kbase.berdl.clearinghouse_reader import (
    CursorNotAdvancing,
    CursorStale,
    Prefix,
    Read,
    ScanBudgetExceeded,
    _Bindings,
    _qualified,
    _section,
    _text,
)
from kbutillib.domains.kbase.berdl.tokens import require_token

from . import APP_ID

_TEXT_SOURCES = (
    ("function", "fn_fts", ("definition",)),
    ("ontology_term", "term_fts", ("term_id", "name", "namespace")),
)
_SOURCE_TABLES = tuple(
    schema.table_name(kind, "content") for kind, _, _ in _TEXT_SOURCES
)
_CURIE = re.compile(
    r"(?:GO:[0-9]{7}|KO:K[0-9]{5}|EC:[0-9.-]+|COG[0-9]{4}|"
    r"SEED\.ROLE:[0-9]+|IPR[0-9]{6}|PF[0-9]{5})"
)
_HEX = re.compile(r"[0-9a-f]{8,64}", re.ASCII | re.IGNORECASE)
_ACCESS_UNTIL = WeakKeyDictionary()


@dataclass(frozen=True)
class SearchHit:
    route: str
    entity_type: str
    entity_hash: str | None
    label: str
    detail: str = ""


class SearchResults(list[SearchHit]):
    """Search hits with a flag indicating there were more matching hits."""

    def __init__(self, hits=(), *, truncated=False, skipped_tables=()):
        super().__init__(hits)
        self.truncated = truncated
        self.skipped_tables = tuple(skipped_tables)


@dataclass(frozen=True)
class IndexStatus:
    available: bool
    reason: str = ""
    built_at: str | None = None
    snapshots_then: dict | None = None
    snapshots_now: dict | None = None
    row_counts: dict | None = None

    @property
    def stale(self) -> bool:
        return self.built_at is not None and self.snapshots_then != self.snapshots_now


def _create_fts(db, table, fields):
    db.execute(
        f"CREATE VIRTUAL TABLE main.{table} USING fts5("
        f"entity_hash UNINDEXED, {', '.join(fields)}, tokenize='trigram')"
    )


def _trigram_error():
    try:
        with closing(sqlite3.connect(":memory:")) as db:
            _create_fts(db, "probe", ("definition",))
    except sqlite3.OperationalError as exc:
        return f"SQLite FTS5 trigram unavailable ({exc})"
    return ""


_TRIGRAM_ERROR = _trigram_error()


def _state_path(state_path):
    configured = state_path or os.environ.get("CLEARINGHOUSE_EXPLORER_STATE_PATH")
    return (
        Path(configured).expanduser()
        if configured
        else Path.home() / ".kbutillib" / APP_ID / "state.sqlite"
    )


def _scope(reader, token):
    if isinstance(reader.capability, BerdlCapability):
        if reader.off_pod:
            # Use the credential actually attached to requests, including overrides.
            transport = reader.capability._get_transport()
            token = transport._client.get_token(namespace="berdl")
        else:
            token = require_token()
    token = token or require_token()
    principal = sha256(token.encode()).hexdigest()[:12]
    return f"{principal}:{schema.CLEARINGHOUSE_NAMESPACE}"


def _index_table(base, scope):
    return f"{base}_{scope.replace(':', '_').replace('.', '_')}"


@_section
def _current_snapshots(reader):
    return {table: reader._snapshot(table) for table in _SOURCE_TABLES}


def _create_meta(db):
    db.execute(
        "CREATE TABLE IF NOT EXISTS index_meta (scope TEXT PRIMARY KEY, "
        "built_at TEXT NOT NULL, snapshots TEXT NOT NULL, row_counts TEXT NOT NULL)"
    )


def _metadata(db, scope):
    # An existing state file may only contain the integrity check tables.
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'index_meta' LIMIT 1"
    ).fetchone():
        return None
    return db.execute(
        "SELECT built_at, snapshots, row_counts FROM index_meta WHERE scope = ? LIMIT 1",
        (scope,),
    ).fetchone()


def _stage(db, reader, table, fts, fields, page):
    columns = ("entity_hash", *fields)
    db.execute(f"CREATE TEMP TABLE {fts} ({', '.join(columns)})")
    placeholders = ", ".join("?" for _ in columns)
    count = 0
    cursor = None
    previous = ""
    while True:
        batch = reader.table_rows(table, after=cursor, limit=page, complete=True)
        if not batch.rows:
            return count
        keys = [row["entity_hash"] for row in batch.rows]
        if (
            not batch.next_cursor
            or batch.next_cursor == cursor
            or any(
                not key or key <= prior for prior, key in zip([previous, *keys], keys)
            )
        ):
            raise CursorNotAdvancing(f"{table} did not advance beyond the index cursor")
        with db:
            db.executemany(
                f"INSERT INTO temp.{fts} VALUES ({placeholders})",
                (tuple(row[field] for field in columns) for row in batch.rows),
            )
        count += len(batch.rows)
        cursor, previous = batch.next_cursor, keys[-1]


def build_index(reader, *, page=None, state_path=None, token=None) -> IndexStatus:
    """Refresh both text corpora, leaving the published index intact on failure."""
    if _TRIGRAM_ERROR:
        return IndexStatus(False, _TRIGRAM_ERROR)
    if page is None:
        page = 999 if reader.off_pod else 50_000
    if type(page) is not int or page < 1 or (reader.off_pod and page > 1000):
        raise ValueError("Expected a positive index page size (up to 1000 off-pod)")
    if reader.off_pod:
        page = min(page, 999)  # Reserve one REST response row for lookahead.
    scope = _scope(reader, token)
    path = _state_path(state_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for attempt in range(2):
        with closing(sqlite3.connect(path)) as db:
            before = _current_snapshots(reader)
            try:
                counts = {
                    table: _stage(db, reader, table, fts, fields, page)
                    for table, (_, fts, fields) in zip(_SOURCE_TABLES, _TEXT_SOURCES)
                }
                # Serialize publication across builders and verify after acquiring
                # the write lock so an earlier build cannot overwrite a newer one.
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    _create_meta(db)
                    for table, (_, fts, fields) in zip(_SOURCE_TABLES, _TEXT_SOURCES):
                        shadow = _index_table(fts, scope) + "_new"
                        _create_fts(db, shadow, fields)
                        db.execute(
                            f"INSERT INTO main.{shadow} SELECT * FROM temp.{fts} LIMIT ?",
                            (counts[table] or 1,),
                        )
                    after = _current_snapshots(reader)
                    if before != after:
                        raise CursorStale("Index sources changed during the build")
                    built_at = datetime.now(timezone.utc).isoformat()
                    for _, fts, _ in _TEXT_SOURCES:
                        target = _index_table(fts, scope)
                        db.execute(f"DROP TABLE IF EXISTS main.{target}")
                        db.execute(f"ALTER TABLE main.{target}_new RENAME TO {target}")
                    db.execute(
                        "INSERT OR REPLACE INTO index_meta VALUES (?, ?, ?, ?)",
                        (scope, built_at, json.dumps(before), json.dumps(counts)),
                    )
                return IndexStatus(
                    True,
                    built_at=built_at,
                    snapshots_then=before,
                    snapshots_now=after,
                    row_counts=counts,
                )
            except CursorStale:
                if attempt:
                    raise


def _verify_read_access(reader, scope):
    cached = _ACCESS_UNTIL.setdefault(reader, {})
    if monotonic() >= cached.get(scope, 0):
        reader._snapshot(_SOURCE_TABLES[0], check_inventory=False)
        cached[scope] = monotonic() + 300


def index_status(reader, *, state_path=None, token=None) -> IndexStatus:
    """Report the published index and its current source snapshots."""
    if _TRIGRAM_ERROR:
        return IndexStatus(False, _TRIGRAM_ERROR)
    path = _state_path(state_path)
    if not path.is_file():
        return IndexStatus(False, "Text index is not built")
    scope = _scope(reader, token)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        metadata = _metadata(db, scope)
    if metadata is None:
        return IndexStatus(False, "Text index is not built")
    built_at, snapshots, counts = metadata
    return IndexStatus(
        True,
        built_at=built_at,
        snapshots_then=json.loads(snapshots),
        snapshots_now=_current_snapshots(reader),
        row_counts=json.loads(counts),
    )


def _hash_hits(reader, query, cap, *, prefix, skipped):
    route = "hash_prefix" if prefix else "hash"
    where = {"entity_hash": Prefix(query) if prefix else query}
    for kind in sorted(schema.ENTITY_TYPES):
        table = schema.table_name(kind, "entity")
        try:
            rows = reader.table_rows(table, where=where, limit=cap).rows
        except ScanBudgetExceeded:
            if not prefix:
                raise
            skipped.append(table)
            continue
        for entity_hash in sorted({row["entity_hash"] for row in rows}):
            yield SearchHit(route, kind, entity_hash, entity_hash)


def _gene_hits(reader, query, cap):
    table = schema.GENE_X_GENOME
    read = Read(table, {"link_key": query})
    reader._reserve([read, read])
    for kind, column in (("gene", "subject_hash"), ("genome", "object_hash")):
        bind = _Bindings(reader.off_pod)
        where = reader._conditions(read, bind)
        rows = reader._query(
            f"SELECT DISTINCT {column} FROM {_qualified(table)} WHERE {where} ORDER BY {column}",
            cap,
            bind,
        )
        for row in rows:
            yield SearchHit("gene_id", kind, row[column], query)


def _curie_hits(reader, query, cap):
    kind = "ontology_term"
    rows = reader.table_rows(
        schema.table_name(kind, "content"), where={"term_id": query}, limit=cap
    ).rows
    for row in rows:
        yield SearchHit("curie", kind, row["entity_hash"], query, row["name"] or "")


def _alias_hits(reader, query):
    prefix, _, identifier = query.partition(":")
    hits = []
    for source, display in schema.ALIAS_DISPLAY_PREFIXES.items():
        if prefix != display:
            continue
        candidates = []
        nonempty = []
        no_snapshot = []
        for kind in sorted(schema.ENTITY_TYPES):
            if source not in schema.ALIAS_SOURCES_BY_ENTITY_TYPE[kind]:
                continue
            table = schema.table_name(kind, "alias")
            if reader._snapshot(table) is None:
                # There is no current Iceberg data snapshot to scan.
                no_snapshot.append(table)
                continue
            nonempty.append(table)
            read = Read(table, {"alias_source": source, "alias_id": identifier})
            candidates.extend(reader._enumerate(read))
        live = resolve_alias_observations(candidates, source, identifier)
        if live:
            kind, entity_hash = live
            hits.append(SearchHit("alias", kind, entity_hash, query, source))
        else:
            if not candidates:
                reads = [Read(table, {"alias_source": source}) for table in nonempty]
                reader._reserve(reads)
                count = sum(reader._integrity_count(read) for read in reads)
                for table in no_snapshot:
                    if reader._integrity_count(Read(table, {"alias_source": source})):
                        raise CursorStale(f"{table} acquired data during alias lookup")
            else:
                count = len(candidates)
            detail = "no matching id" if count else "no alias rows of this source exist"
            hits.append(SearchHit("alias", "", None, query, f"{source}: {detail}"))
    return sorted(
        hits,
        key=lambda hit: (
            hit.entity_hash is None,
            hit.entity_type,
            hit.entity_hash or "",
            hit.detail,
        ),
    )


def _indexed_hits(reader, tokens, cap, state_path, token):
    match = " AND ".join(
        '"' + word.replace('"', '""') + '"' for word in tokens if len(word) >= 3
    )
    if _TRIGRAM_ERROR or not match:
        return None
    short = [word.lower() for word in tokens if len(word) < 3]
    path = _state_path(state_path)
    if not path.is_file():
        return None
    scope = _scope(reader, token)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        # Keep metadata and both FTS reads on the same published generation.
        db.execute("BEGIN")
        if _metadata(db, scope) is None:
            return None
        _verify_read_access(reader, scope)
        ranked = []
        for kind, fts, fields in _TEXT_SOURCES:
            table = _index_table(fts, scope)
            short_test = " OR ".join(
                f"instr(lower({field}), ?) > 0" for field in fields
            )
            filters = "".join(f" AND ({short_test})" for _ in short)
            params = [word for word in short for _ in fields]
            rows = db.execute(
                f"SELECT entity_hash, {', '.join(fields)}, bm25({table}) FROM {table} "
                f"WHERE {table} MATCH ?{filters} ORDER BY bm25({table}), entity_hash LIMIT ?",
                (match, *params, cap),
            )
            for entity_hash, *values, rank in rows:
                label = values[0] or entity_hash
                detail = " ".join(value for value in values[1:] if value)
                ranked.append(
                    (
                        rank,
                        kind,
                        entity_hash,
                        SearchHit("text", kind, entity_hash, label, detail),
                    )
                )
        return [row[3] for row in sorted(ranked, key=lambda row: row[:3])]


def _like_hits(reader, tokens, cap):
    reader._reserve([Read(table) for table in _SOURCE_TABLES])
    for table, (kind, _, fields) in zip(_SOURCE_TABLES, _TEXT_SOURCES):
        column = "definition" if kind == "function" else "name"
        bind = _Bindings(reader.off_pod)
        predicates = []
        for word in tokens:
            pattern = (
                "%"
                + word.lower().replace("!", "!!").replace("%", "!%").replace("_", "!_")
                + "%"
            )
            # Escaping can more than double a valid input's length.
            parts = [
                bind.add(pattern[i : i + 256]) for i in range(0, len(pattern), 256)
            ]
            predicates.append(f"lower({column}) LIKE ({' || '.join(parts)}) ESCAPE '!'")
        where = " AND ".join(predicates)
        rows = reader._query(
            f"SELECT entity_hash, {', '.join(fields)} FROM {_qualified(table)} "
            f"WHERE {where} ORDER BY entity_hash",
            cap,
            bind,
        )
        for row in rows:
            label = row[fields[0]] or row["entity_hash"]
            detail = " ".join(row[field] for field in fields[1:] if row[field])
            yield SearchHit("text", kind, row["entity_hash"], label, detail)


def _search(reader, query, cap, state_path, token, skipped):
    if _HEX.fullmatch(query) and len(query) == 64:
        return _hash_hits(reader, query.lower(), cap, prefix=False, skipped=skipped)
    if GENE_ID_PATTERN.fullmatch(query):
        hits = list(_gene_hits(reader, query, cap))
        if query.partition(":")[0] in {"CDM", "PATRIC"}:
            hits.extend(_alias_hits(reader, query))
        return hits
    if _CURIE.fullmatch(query):
        return _curie_hits(reader, query, cap)
    prefix, colon, identifier = query.partition(":")
    if colon and identifier and prefix in schema.ALIAS_DISPLAY_PREFIXES.values():
        return _alias_hits(reader, query)
    if _HEX.fullmatch(query):
        return _hash_hits(reader, query.lower(), cap, prefix=True, skipped=skipped)
    tokens = query.split()
    if not tokens:
        return []
    hits = _indexed_hits(reader, tokens, cap, state_path, token)
    return hits if hits is not None else _like_hits(reader, tokens, cap)


@_section
def search(reader, q, *, limit=50, state_path=None, token=None) -> SearchResults:
    """Run the first matching route within one reader section budget."""
    query = _text(q).strip()
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected a positive search limit")
    limit = min(limit, 100)
    skipped = []
    hits = list(_search(reader, query, limit + 1, state_path, token, skipped))
    return SearchResults(
        hits[:limit], truncated=len(hits) > limit, skipped_tables=skipped
    )
