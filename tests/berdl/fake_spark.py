"""A Spark stand-in for the write path (lw-15).

pyspark is not installed here and must not be. ``FakeSpark`` answers exactly
the calls the clearinghouse write path makes through the session it is handed:

* ``table(fqn).schema`` -- the table's DECLARED schema, built from
  ``clearinghouse_schema.table_configs()`` (field ``name`` + a ``dataType``
  whose ``typeName()`` is the real pyspark name, e.g. ``'timestamp'``);
* ``createDataFrame(rows, schema=None)`` -- records every call in
  ``.created`` and returns a ``FakeDataFrame``.

``FakeDataFrame`` is a ``list`` of row dicts (so existing fakes that iterate
or ``extend`` with the payload keep working and now see CONVERTED rows) that
also carries ``.schema``, ``.rows`` and the Spark calls the fill-only path
makes (``join(..., 'left_anti')``, ``cache``, ``count``).
"""

from __future__ import annotations

from types import SimpleNamespace

import pyarrow as pa

from kbutillib.domains.kbase.berdl import clearinghouse_ingest as ci
from kbutillib.domains.kbase.berdl.clearinghouse_schema import table_configs


class FakeType:
    def __init__(self, sql_type: str):
        self._name = sql_type.lower()

    def typeName(self) -> str:  # noqa: N802 -- mirrors pyspark
        return self._name

    def __repr__(self) -> str:
        return f"FakeType({self._name})"


def declared_schema(table: str):
    for config in table_configs():
        if config["name"] == table:
            fields = []
            for part in config["schema_sql"].split(","):
                name, sql_type = part.strip().split(None, 1)
                fields.append(SimpleNamespace(name=name, dataType=FakeType(sql_type.strip())))
            return SimpleNamespace(fields=fields)
    raise KeyError(f"no declared schema for table {table!r}")


class FakeDataFrame(list):
    def __init__(self, rows=(), schema=None):
        super().__init__(rows)
        self.schema = schema
        self.cached = False

    @property
    def rows(self):
        return list(self)

    @property
    def table(self):
        return pa.Table.from_pylist(list(self))

    def join(self, other, on, how):
        assert how == "left_anti", f"the fill-only join must be left_anti, got {how!r}"
        return FakeDataFrame(
            ci.fill_only_survivors(self.table, other.table, tuple(on)).to_pylist(),
            self.schema,
        )

    def cache(self):
        self.cached = True
        return self

    def count(self):
        return len(self)


class FakeSpark:
    def __init__(self):
        self.created: list[dict] = []
        self.tables_read: list[str] = []

    def table(self, fqn: str):
        self.tables_read.append(fqn)
        return SimpleNamespace(schema=declared_schema(fqn.split(".")[-1].strip("`")))

    def createDataFrame(self, rows, schema=None):  # noqa: N802 -- mirrors pyspark
        rows = list(rows)
        if schema is None:  # the fill-only path hands dicts and no schema
            self.created.append({"rows": rows, "schema": None})
            return FakeDataFrame(rows)
        names = [f.name for f in schema.fields]
        as_dicts = [dict(zip(names, row)) for row in rows]
        self.created.append({"rows": rows, "schema": schema, "as_dicts": as_dicts})
        return FakeDataFrame(as_dicts, schema)
