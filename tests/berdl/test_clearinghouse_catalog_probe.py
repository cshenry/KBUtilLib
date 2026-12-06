"""lw-14 F7: a catalog outage must not read as "table does not exist".

``ClearinghouseCapability._live_columns`` is the one schema probe behind four
preflights. It returns ``None`` only when the catalog positively says the table
is absent; a catalog that does not answer raises
``ClearinghouseCatalogUnavailableError`` (not a preflight error, so no driver
marks the work fatal). No network, no Spark: a scripted fake answers.
"""

from __future__ import annotations

import pytest

from kbutillib.domains.kbase.berdl import (
    ClearinghouseCatalogUnavailableError,
    ClearinghouseSchemaPreflightError,
)
from kbutillib.domains.kbase.berdl import clearinghouse_delivery_consumer as dc
from kbutillib.domains.kbase.berdl.clearinghouse_capability import (
    NAMESPACE,
    TENANT,
    ClearinghouseCapability,
)
from kbutillib.domains.kbase.berdl.clearinghouse_schema import column_names, table_name

from .test_clearinghouse_capability import _FakeWriteCapability

H = "ab" * 32
MD5 = "0123456789abcdef0123456789abcdef"
ALIAS_TABLE = table_name("genome", "alias")
_FQN_PREFIX = f"{TENANT}.{NAMESPACE}"


class _ProbeFake(_FakeWriteCapability):
    """DESCRIBE and SHOW TABLES are scripted; everything else is the base fake.

    ``describe_errors`` is consumed one per DESCRIBE call (an exception is
    raised, ``None`` means answer normally); once exhausted DESCRIBE answers.
    ``listing`` is the table names SHOW TABLES returns, or an exception to raise.
    """

    def __init__(self, *, describe_errors=(), listing=None, raw_listing=None, describe_rows=None, **kw):
        super().__init__(**kw)
        self.describe_errors = list(describe_errors)
        self.listing = listing
        self.raw_listing = raw_listing
        self.describe_rows = describe_rows
        self.describe_calls = 0
        self.listing_calls = 0

    def query(self, sql, *, params=None, engine=None, **kwargs):
        flat = " ".join(sql.split())
        if flat.startswith("SHOW TABLES"):
            self.listing_calls += 1
            if isinstance(self.listing, Exception):
                raise self.listing
            if self.raw_listing is not None:
                return self.raw_listing
            return [{"namespace": NAMESPACE, "tableName": t, "isTemporary": False} for t in (self.listing or [])]
        if flat.startswith("DESCRIBE"):
            self.describe_calls += 1
            err = self.describe_errors.pop(0) if self.describe_errors else None
            if err is not None:
                raise err
            if self.describe_rows is not None:
                return self.describe_rows
            name = flat.split(".")[-1].strip("`\"")
            return [{"col_name": c} for c in _columns_of(name)]
        raise AssertionError(f"unexpected query: {flat[:60]}")


def _columns_of(name):
    from kbutillib.domains.kbase.berdl import clearinghouse_schema as schema

    for config in schema.table_configs():
        if config["name"] == name:
            return [p.strip().split()[0] for p in config["schema_sql"].split(",")]
    for kind in ("alias",):
        for etype in schema.ENTITY_TYPES:
            if table_name(etype, kind) == name:
                return list(column_names(etype, kind))
    if name == schema.METHOD_TABLE:
        return list(schema.method_column_names())
    if name == schema.PARAMETER_SET_TABLE:
        return list(schema.parameter_set_column_names())
    if name in schema.JOIN_TABLES:
        return list(schema.join_table_column_names(name))
    raise AssertionError(name)


def _cap(**kw):
    fake = _ProbeFake(**kw)
    cap = ClearinghouseCapability(capability=fake)
    sleeps: list[float] = []
    cap._catalog_sleep = sleeps.append
    return cap, fake, sleeps


def _outage():
    return RuntimeError("HTTP 500: Polaris catalog unavailable")


def _alias_call(cap):
    cap.register_aliases("genome", [{"entity_hash": H, "alias_source": "kbase_assembly_md5", "alias_id": MD5}])


CALLERS = {
    "lake5": lambda cap: cap._assert_lake5_schema(f"{TENANT}.{NAMESPACE}", tables=["gene_x_protein"]),
    "alias": _alias_call,
    "tables": lambda cap: cap._assert_tables_exist(["method"], "a test", write_ns=_FQN_PREFIX),
    "delivery": lambda cap: dc._assert_tables(cap, ["gene_entity"], write_ns=_FQN_PREFIX),
}


def test_the_new_error_is_not_a_preflight_error():
    assert not issubclass(ClearinghouseCatalogUnavailableError, ClearinghouseSchemaPreflightError)


@pytest.mark.parametrize("caller", sorted(CALLERS))
def test_a_catalog_outage_raises_unavailable_from_every_caller_and_load_is_never_called(caller):
    cap, fake, sleeps = _cap(describe_errors=[_outage()] * 50, listing=_outage())
    with pytest.raises(ClearinghouseCatalogUnavailableError) as info:
        CALLERS[caller](cap)
    message = str(info.value)
    assert "HTTP 500" in message and NAMESPACE in message
    assert "transient" in message and "safe to retry" in message and "nothing has been written" in message
    assert len(fake.load_calls) == 0
    assert fake.describe_calls == cap._CATALOG_PROBE_ATTEMPTS
    assert len(sleeps) == cap._CATALOG_PROBE_ATTEMPTS - 1 and sum(sleeps) < 30


def test_the_unavailable_error_names_the_table():
    cap, _fake, _sleeps = _cap(describe_errors=[_outage()] * 50, listing=_outage())
    with pytest.raises(ClearinghouseCatalogUnavailableError, match="gene_x_protein"):
        cap._live_columns("gene_x_protein", write_ns=_FQN_PREFIX)


@pytest.mark.parametrize("caller,needle", [("alias", "does not exist"), ("tables", "does not exist"), ("delivery", "does not exist"), ("lake5", "does not exist")])
def test_describe_failing_with_a_listing_that_omits_the_table_is_absence(caller, needle):
    cap, fake, sleeps = _cap(describe_errors=[_outage()] * 50, listing=["some_other_table"])
    with pytest.raises(ClearinghouseSchemaPreflightError, match=needle):
        CALLERS[caller](cap)
    assert len(fake.load_calls) == 0
    assert sleeps == [], "a positive listing answer needs no retry"


def test_a_listing_that_contains_the_table_is_not_absence_it_is_retried():
    cap, fake, _sleeps = _cap(describe_errors=[_outage()] * 50, listing=["gene_x_protein"])
    with pytest.raises(ClearinghouseCatalogUnavailableError):
        cap._live_columns("gene_x_protein", write_ns=_FQN_PREFIX)
    assert fake.describe_calls == cap._CATALOG_PROBE_ATTEMPTS


def test_describe_failing_once_then_succeeding_passes():
    cap, fake, sleeps = _cap(describe_errors=[_outage()], listing=_outage())
    assert cap._live_columns("method", write_ns=_FQN_PREFIX)
    assert fake.describe_calls == 2 and sleeps == [1.0]
    cap._assert_tables_exist(["method"], "a test", write_ns=_FQN_PREFIX)  # and the preflight is clean


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] The table or view cannot be found"),
        RuntimeError("Table or view not found: method"),
        type("NoSuchTableException", (Exception,), {})("method"),
    ],
)
def test_a_table_not_found_error_class_is_absence_without_a_listing_or_retry(error):
    cap, fake, sleeps = _cap(describe_errors=[error], listing=_outage())
    assert cap._live_columns("method", write_ns=_FQN_PREFIX) is None
    assert fake.listing_calls == 0 and fake.describe_calls == 1 and sleeps == []
    with pytest.raises(ClearinghouseSchemaPreflightError, match="does not exist"):
        _cap(describe_errors=[error])[0]._assert_tables_exist(["method"], "a test", write_ns=_FQN_PREFIX)


# -- retry 1: a listing we cannot read is not evidence of absence ------------


def _unavailable(cap, name="gene_x_protein"):
    with pytest.raises(ClearinghouseCatalogUnavailableError):
        cap._live_columns(name, write_ns=_FQN_PREFIX)


def test_a_single_column_row_of_unknown_shape_with_the_table_present_is_unavailable_not_absent():
    cap, fake, _ = _cap(describe_errors=[_outage()] * 50, raw_listing=[{"tab": "gene_x_protein"}])
    _unavailable(cap)
    assert fake.describe_calls == cap._CATALOG_PROBE_ATTEMPTS


def test_one_unparseable_row_among_good_ones_makes_the_listing_unreadable():
    rows = [{"namespace": NAMESPACE, "tableName": "other", "isTemporary": False}, {"weird": 1}]
    cap, _fake, _ = _cap(describe_errors=[_outage()] * 50, raw_listing=rows)
    _unavailable(cap)


def test_an_empty_listing_is_unavailable_not_absent():
    cap, _fake, _ = _cap(describe_errors=[_outage()] * 50, raw_listing=[])
    _unavailable(cap)


def test_a_non_dict_row_makes_the_listing_unreadable():
    cap, _fake, _ = _cap(describe_errors=[_outage()] * 50, raw_listing=["gene_x_protein"])
    _unavailable(cap)


def test_a_case_different_table_name_is_present_so_describe_is_retried_and_read():
    cap, fake, _ = _cap(describe_errors=[_outage()], raw_listing=[{"namespace": NAMESPACE, "tableName": "GENE_X_PROTEIN"}])
    assert cap._live_columns("gene_x_protein", write_ns=_FQN_PREFIX)
    assert fake.describe_calls == 2


def test_a_case_different_table_name_is_not_absence_when_describe_keeps_failing():
    cap, _fake, _ = _cap(describe_errors=[_outage()] * 50, raw_listing=[{"namespace": NAMESPACE, "tableName": "GENE_X_PROTEIN"}])
    _unavailable(cap)


def test_a_backticked_listed_name_matches():
    cap, _fake, _ = _cap(describe_errors=[_outage()] * 50, raw_listing=[{"tableName": "`gene_x_protein`"}])
    _unavailable(cap)


def test_a_readable_listing_of_other_tables_is_still_absence_whatever_its_case_or_quoting():
    cap, _fake, sleeps = _cap(describe_errors=[_outage()] * 50, raw_listing=[{"tableName": "`OTHER`"}, {"table_name": "Third"}])
    assert cap._live_columns("gene_x_protein", write_ns=_FQN_PREFIX) is None
    assert sleeps == []


@pytest.mark.parametrize("rows", [[], [{"col_name": "# col_name"}], [{"col_name": ""}]])
def test_describe_succeeding_with_no_columns_is_unavailable_not_absent(rows):
    cap, fake, sleeps = _cap(describe_rows=rows)
    _unavailable(cap)
    assert fake.describe_calls == cap._CATALOG_PROBE_ATTEMPTS and fake.listing_calls == 0
    assert len(sleeps) == cap._CATALOG_PROBE_ATTEMPTS - 1
    with pytest.raises(ClearinghouseCatalogUnavailableError):
        _cap(describe_rows=rows)[0]._assert_tables_exist(["method"], "a test", write_ns=_FQN_PREFIX)
