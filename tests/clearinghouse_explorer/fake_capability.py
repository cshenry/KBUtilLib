"""Strict offline transport for the ce-1 capture and explorer tests."""

from __future__ import annotations

import ast
import copy
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema

FIXTURE = Path(__file__).parent / "fixtures" / "live_2026_12"
_NAMESPACE = schema.CLEARINGHOUSE_NAMESPACE
_LITERAL = r"'(?:''|[^'])*'"
_TOKEN = re.compile(rf"TIMESTAMP\s+({_LITERAL})|{_LITERAL}|([^']+?)(?=TIMESTAMP\s+'|'+|$)", re.S)
_FQN = re.compile(rf"{re.escape(_NAMESPACE)}\.([a-z][a-z0-9_]*)")
_BERNOULLI = re.compile(r" TABLESAMPLE BERNOULLI \([0-9]+(?:\.[0-9]+)?\)")
_METADATA = re.compile(rf'{re.escape(_NAMESPACE)}\."([a-z_]+)\$(files|partitions|snapshots|refs)"')


def _normalized(sql):
    return " ".join(sql.split())


def _timestamp(value):
    value = datetime.fromisoformat(value.removesuffix(" UTC").replace("Z", "+00:00"))
    value = value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%d %H:%M:%S.%f UTC")


def _unquote(literal):
    return literal[1:-1].replace("''", "'")


class FakeCapability:
    """Evaluate SELECTs in SQLite and answer metadata from recorded envelopes.

    The data adapter handles the qualified prefix, Bernoulli syntax,
    json_extract_scalar and the TIMESTAMP literal grammar SQLite lacks.
    starts_with is provided as a SQLite function. SQL text remains available
    for engine contract assertions.
    """

    def __init__(self, fixture=FIXTURE, *, locus="off_pod"):
        self.locus_name = locus
        self.calls = []
        self.snapshot_refs = {}
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.create_function("starts_with", 2, lambda value, prefix: bool(value and value.startswith(prefix)))
        raw = fixture / "raw"
        recorded = json.loads((raw / "metadata.json").read_text())
        self.metadata = {_normalized(record["sql"]): record for record in recorded}
        self.recordings = {record["label"]: record for record in recorded}
        self.names = set()
        for config in schema.table_configs():
            table = config["name"]
            self.names.add(table)
            self.db.set_authorizer(None)
            ddl = re.sub(r"\bSTRING\b", "TEXT", config["schema_sql"])
            self.db.execute(f"CREATE TABLE {table} ({ddl})")
            path = fixture / "clean" / f"{table}.json"
            if table == schema.GENE_X_GENOME:
                path = raw / "gene_x_genome_full.json"
            if path.exists():
                self.insert(table, json.loads(path.read_text()))
        self.db.set_authorizer(self._authorize)

    @staticmethod
    def _authorize(action, name, argument, database, trigger):
        if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ}:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and argument in {
            "avg", "coalesce", "count", "json_extract", "like", "lower", "random", "starts_with",
        }:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    def insert(self, table, rows):
        """Add test scenarios using a declared table's physical columns."""
        assert table in self.names
        self.db.set_authorizer(None)
        try:
            columns = [column[1] for column in self.db.execute(f"PRAGMA table_info({table})")]
            values = []
            for row in rows:
                assert set(row) <= set(columns)
                row = dict(row)
                if row.get("observed_at"):
                    row["observed_at"] = _timestamp(row["observed_at"])
                values.append([row.get(column) for column in columns])
            placeholders = ", ".join("?" for _ in columns)
            self.db.executemany(f"INSERT INTO {table} VALUES ({placeholders})", values)
        finally:
            self.db.set_authorizer(self._authorize)

    def close(self):
        self.db.close()

    def locus(self):
        return self.locus_name

    def _record(self, label):
        record = self.recordings[label]
        return self.metadata[_normalized(record["sql"])]

    def _response(self, record):
        if "response" in record:
            return copy.deepcopy(record["response"])
        error = record["error"].splitlines()[-1]
        return ast.literal_eval(error) if error.startswith("{") else {"success": False, "error": error}

    def query(self, sql, **kwargs):
        self.calls.append((sql, kwargs))
        limit_match = re.search(r" LIMIT ([1-9][0-9]*)$", sql, re.I)
        if limit_match:
            limit = int(limit_match[1])
            if self.locus_name == "off_pod":
                assert kwargs["limit"] == limit
        else:
            limit = None
            assert sql.startswith(("SHOW ", "DESCRIBE "))
        assert "offset" not in kwargs
        tokens = "".join(match[2] or " " for match in _TOKEN.finditer(sql))
        assert not re.search(r"\bOFFSET\b", tokens, re.I)
        params = iter(kwargs.get("params") or ())
        result = self._metadata(sql, params, limit)
        if result is None:
            statement = self._data_sql(sql)
            data = [dict(row) for row in self.db.execute(statement, tuple(
                _timestamp(value.isoformat()) if isinstance(value, datetime) else value
                for value in params
            ))]
            result = {"success": True, "data": data}
        return result["data"] if self.locus_name == "in_pod" and result.get("success") else result

    def _metadata(self, sql, params, limit):
        normalized = _normalized(sql)
        if normalized in self.metadata:
            return self._response(self.metadata[normalized])
        match = _METADATA.search(sql)
        if not match:
            return None
        table, kind = match.groups()
        ref = re.escape(match[0])
        last = None
        if kind == "refs":
            assert sql == f"SELECT snapshot_id FROM {match[0]} WHERE name = 'main' LIMIT 1"
            capture = self._response(self._record(f"snapshots {table}"))
            if not capture.get("success"):
                return capture
            # The captured branch is append-only. A test can supply the
            # main reference directly to model a rollback.
            snaps = capture["data"]
            newest = max(snaps, key=lambda row: row["committed_at"]) if snaps else {}
            snapshot_id = self.snapshot_refs.get(table, newest.get("snapshot_id"))
            return {"success": True, "data": [{"snapshot_id": snapshot_id}] if snapshot_id else []}
        if kind == "files":
            if re.fullmatch(
                r"SELECT count\(\*\) AS file_count, sum\(record_count\) AS record_count, "
                rf"sum\(file_size_in_bytes\) AS file_size_in_bytes FROM {ref} LIMIT 1", sql
            ):
                label = "files agg"
            else:
                variant = re.fullmatch(
                    r"SELECT file_path, record_count, file_size_in_bytes, lower_bounds, "
                    rf"upper_bounds(?:, partition)?, file_path AS page_key FROM {ref}"
                    rf"(?: WHERE file_path > ({_LITERAL}|\?))? ORDER BY file_path LIMIT \d+", sql
                )
                assert variant, sql
                last = variant[1]
                label = "files bounds"
        elif kind == "partitions":
            variant = re.fullmatch(
                rf"SELECT \*, (COALESCE\(partition\.(\w+), ''\)) AS page_key FROM {ref}"
                rf"(?: WHERE \1 > ({_LITERAL}|\?))? ORDER BY \1 LIMIT \d+", sql
            )
            assert variant, sql
            last = variant[3]
            label = "partitions"
        else:
            assert re.fullmatch(
                rf"SELECT \* FROM {ref} ORDER BY committed_at DESC, snapshot_id DESC LIMIT \d+", sql
            ), sql
            label = "snapshots"
        response = self._response(self._record(f"{label} {table}"))
        if not response.get("success"):
            return response
        rows = response["data"]
        if label in {"files bounds", "partitions"}:
            for row in rows:
                row["page_key"] = (row["file_path"] if label == "files bounds"
                                   else (row.get("partition") or {}).get(variant[2]) or "")
            rows.sort(key=lambda row: row["page_key"])
            if last is not None:
                last = next(params) if last == "?" else _unquote(last)
                rows = [row for row in rows if row["page_key"] > last]
        elif label == "snapshots":
            rows.sort(key=lambda row: (row["committed_at"], row["snapshot_id"]), reverse=True)
        response["data"] = rows[:limit]
        return response

    def _data_sql(self, sql):
        assert sql.startswith("SELECT "), sql

        def translate(match):
            if match[1] is not None:
                return "'" + _timestamp(_unquote(match[1])) + "'"
            if match[2] is None:
                return match[0]

            def unqualify(qualified):
                name = qualified[1]
                assert name in self.names, name
                return name

            fragment = _FQN.sub(unqualify, match[2])
            fragment = _BERNOULLI.sub("", fragment)
            return re.sub(r"\bjson_extract_scalar\(", "json_extract(", fragment)

        return _TOKEN.sub(translate, sql)
