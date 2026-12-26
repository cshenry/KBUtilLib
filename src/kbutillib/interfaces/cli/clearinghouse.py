"""``kbu clearinghouse`` — read AND operator verbs over the fifteen-table clearinghouse.

The read verbs (``tables``/``stats``/``known``/``show``/``content``/``results``/
``sources``/``parameter-sets``/``health``) report on the lakehouse and work
off-pod, degrading rather than failing. The operator verbs run the bootstrap load: ``plan`` and
``shard`` (the SHARD stage -- anywhere, no pod, no credentials) and ``load`` and
``verify`` (the INGEST stage -- IN-POD ONLY, refusing early off-pod with the
locus named). Every verb -- read or operator -- emits the SAME versioned JSON
envelope under ``--json`` and obeys the same stdout discipline.

Every verb here is a thin facade over
:class:`~kbutillib.domains.kbase.berdl.clearinghouse_capability.ClearinghouseCapability`.
This module contains **no query logic, no table-name construction, and no hash
handling of its own** — it only calls the sanctioned read surface, shapes the
answer into the published output contract, and renders it. Table names come
solely from the capability (which routes them through
:func:`clearinghouse_schema.table_name`); hashes are encoded and bound solely
by the capability. The CLI never concatenates a table name, never formats a
hash into SQL, and never reaches past the abstraction to run its own SQL.

THE OUTPUT CONTRACT (a published interface — a separate dashboard PRD consumes
it and nothing else). Under ``--json`` every verb emits EXACTLY ONE object::

    {"schema_version": 1, "verb": "stats", "generated_at": "...",
     "locus": "off_pod", "data": {...}, "warnings": [...]}

Three structural rules:

1. HUMAN OUTPUT IS A RENDERING OF THE SAME DICT. Each verb builds ONE
   structure (via a ``_build_*`` helper) and then either serialises it
   (``--json``) or renders it as a table (:func:`_render`). There is NO second
   code path that computes anything: the renderer takes the already-built dict,
   so a test can patch :func:`_render` and assert it received exactly what the
   serialiser would have emitted.
2. ``schema_version`` is bumped only on a BREAKING change to ``data``. Additive
   fields do NOT bump it. A consumer pinning major ``1`` MUST tolerate unknown
   keys.
3. ``warnings`` is NEVER EMPTY FOR A DEGRADED ANSWER. An off-pod
   ``stats --include-files`` that cannot read file counts reports that in
   ``warnings`` and OMITS the file fields — it never silently returns partial
   data that looks complete.

STDOUT DISCIPLINE. Under ``--json`` stdout carries the envelope and NOTHING
else — RFC 8259-clean, exactly one object, no banner, no progress line, no
warning text. Every diagnostic and warning goes to STDERR. Warnings ALSO appear
in the envelope's ``warnings`` list (that is where a dashboard reads them);
stderr is for the human watching a run. This is the line kubectl / aws /
gcloud / gh / terraform all draw, and the failure mode for tools that do not is
intermixed log lines corrupting the JSON payload.

See ``agent-io/docs/kbu-clearinghouse-cli.md`` for the verb set and — leading
it — the locus table (which verbs work off-pod and which do not).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import click

from ...domains.identity import DEFAULT_PARAMETER_SET_HASH

# The write-target defaults the backfill verbs' --dataset options show. Taken
# from the schema module -- never spelled here -- and import-safe: that module
# imports nothing but `typing`, so it costs `kbu --help` nothing, which is why
# this is a module-level import while the capability and the sharder stay
# lazy. Click evaluates an option's default at import, so a lazy accessor
# would not work for these two.
from ...domains.kbase.berdl.clearinghouse_schema import NAMESPACE, TENANT

#: The output-contract schema version. Bumped ONLY on a breaking change to a
#: verb's ``data`` shape; additive fields do not bump it (see module docstring
#: rule 2).
SCHEMA_VERSION = 1

#: Fragmentation threshold for :func:`health`: a table whose average Iceberg
#: data-file size is below this is flagged as fragmented. ~8 MiB is the
#: platform's target file size; the pathology this catches is real (a table
#: observed at 2.76M rows across 139 files averaging 288 KiB).
HEALTH_MIN_AVG_FILE_SIZE_BYTES = 8 * 1024 * 1024


# ---------------------------------------------------------------------------
# Envelope + emit
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    """Return the current UTC time as an ISO-8601 string with a ``Z`` suffix."""
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _envelope(
    verb: str,
    *,
    locus: str,
    data: dict[str, Any],
    warnings: list[str],
) -> dict[str, Any]:
    """Build the one published envelope object every verb emits.

    This is the ONLY structure a verb produces. ``--json`` serialises it
    verbatim; the human path hands the very same object to :func:`_render`.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "verb": verb,
        "generated_at": _now_iso(),
        "locus": locus,
        "data": data,
        "warnings": list(warnings),
    }


def _emit(envelope: dict[str, Any], *, as_json: bool) -> None:
    """Emit one built envelope, honouring the stdout discipline.

    Under ``--json``: the envelope and NOTHING else goes to stdout (one clean
    JSON object); every warning is ALSO mirrored to stderr for the human, but
    stdout stays a pristine payload. Otherwise: :func:`_render` writes the
    human table to stdout and warnings go to stderr.
    """
    warnings = envelope.get("warnings", [])
    if as_json:
        for warning in warnings:
            click.echo(f"warning: {warning}", err=True)
        click.echo(json.dumps(envelope))
        return
    _render(envelope)
    for warning in warnings:
        click.echo(f"warning: {warning}", err=True)


# ---------------------------------------------------------------------------
# Human rendering — one function, driven from the built envelope only
# ---------------------------------------------------------------------------


def _render(envelope: dict[str, Any]) -> None:
    """Render a built envelope as a human-readable table on stdout.

    Takes the SAME dict the ``--json`` path serialises — there is no second
    computation path. Tests patch this function and assert it received exactly
    the object the serialiser would have emitted (output-contract rule 1). The
    rendering is intentionally simple and derives everything from ``data``.
    """
    data = envelope.get("data", {})
    verb = envelope.get("verb", "")

    # Parameter-set integrity findings print FIRST and as "failure:", before
    # whatever table the verb renders. They are not warnings: a warning marks
    # a degraded ANSWER, whereas each of these marks stored data that is
    # already wrong (see ClearinghouseCapability.parameter_set_orphans).
    integrity = data.get("parameter_set_integrity") or {}
    for line in integrity.get("failures", []):
        click.echo(f"failure: {line}")

    rows: Optional[list[dict[str, Any]]] = None
    if verb in ("tables", "stats", "health"):
        rows = data.get("tables")
    elif verb == "sources":
        rows = data.get("sources")
    elif verb == "known":
        click.echo(
            f"present: {len(data.get('present', []))} of {data.get('requested', 0)}"
        )
        for h in data.get("present", []):
            click.echo(f"  {h}")
        return
    elif verb == "content":
        rows = data.get("content")
    elif verb == "results":
        rows = data.get("results")
    elif verb == "parameter-sets":
        rows = data.get("parameter_sets")
    elif verb == "aliases":
        rows = data.get("aliases")
    elif verb == "resolve":
        error = data.get("error")
        if error:
            click.echo(f"error ({error.get('kind')}): {error.get('message')}")
        elif data.get("found"):
            click.echo(data.get("hash"))
        else:
            click.echo(
                f"not known: {data.get('alias_source')} {data.get('alias_id')} "
                "has no current mapping"
            )
        return
    elif verb == "show":
        click.echo(f"type={data.get('entity_type')} hash={data.get('hash')}")
        click.echo(f"present: {data.get('present')}")
        click.echo(f"content rows: {len(data.get('content', []))}")
        click.echo(f"current-state results: {len(data.get('results', []))}")
        return
    elif verb == "plan":
        rows = data.get("tables")
    elif verb == "shard":
        rows = data.get("shards")
    elif verb == "load":
        click.echo(
            f"execution={data.get('run_id')} namespace={data.get('namespace')} "
            f"dry_run={data.get('dry_run')}"
        )
        click.echo(
            f"shard run={data.get('source_run_id')} "
            f"ledger={data.get('state_dir')}"
        )
        click.echo(
            f"coverage floor={data.get('coverage_floor')} "
            f"transfer deadline={data.get('transfer_deadline_seconds')}s"
        )
        # THE FOUR ASSERTIONS, WITH A COUNT FOR EACH, one line per batch.
        # Printed rather than left in the table because the counts ARE the
        # diagnostic -- "0 of 19,268 resolve" and "19,268 of 19,268 resolve"
        # are otherwise the same row -- and because a nested dict in a
        # fixed-width cell is unreadable. Nothing is recomputed: every number
        # comes out of the same dict --json serialises (rule 1).
        for report in data.get("tables") or []:
            assertions = report.get("join_assertions") or {}
            if assertions:
                click.echo(
                    f"assertions {assertions.get('table')} "
                    f"{assertions.get('batch_id')}: "
                    f"rows={assertions.get('source_rows')} "
                    f"keys={assertions.get('source_keys')} "
                    f"null_keys={assertions.get('null_keys')} "
                    f"ambiguous_slots={assertions.get('ambiguous_slots')} "
                    f"resolved={assertions.get('resolved_keys')} "
                    f"coverage={assertions.get('coverage')} "
                    f"ok={assertions.get('ok')}"
                )
            if report.get("transfer"):
                click.echo(f"arrival: {report.get('error')}")
        rows = _without(data.get("tables"), "join_assertions", "transfer", "error")
    elif verb == "verify":
        click.echo(f"run_id={data.get('run_id')} namespace={data.get('namespace')}")
        for line in data.get("discrepancies", []):
            click.echo(f"discrepancy: {line}")
        receipt = data.get("receipt") or {}
        if receipt:
            # THE RECEIPT, reconciled against ITEMS and not rows: one item can
            # carry several result rows, so both numbers are shown and neither
            # stands in for the other.
            click.echo(
                f"receipt: items submitted={receipt.get('items_submitted')} "
                f"with_verdict={receipt.get('items_with_verdict')} "
                f"unresolved={receipt.get('items_unresolved')} "
                f"result_rows={receipt.get('result_rows_written')} "
                f"reconciled={receipt.get('reconciled')}"
            )
            for reason, count in sorted(
                (receipt.get("declines_by_reason") or {}).items()
            ):
                click.echo(f"  decline {reason}: {count}")
            for value in receipt.get("parameter_set_hashes") or []:
                click.echo(f"  parameter_set_hash: {value}")
            if data.get("receipt_file"):
                click.echo(f"  receipt written to {data['receipt_file']}")
        rows = data.get("tables")
    elif verb == "load-kbdl-genomes":
        click.echo(
            f"namespace={data.get('namespace')} dry_run={data.get('dry_run')} "
            f"genomes_loaded={data.get('genomes_loaded')} failed={len(data.get('genomes_failed') or {})}"
        )
        for table, count in sorted((data.get("rows_per_table") or {}).items()):
            click.echo(f"rows {table}: {count}")
        for table, count in sorted((data.get("written") or {}).items()):
            click.echo(f"written {table}: {count}")
        for reason, count in sorted((data.get("skips") or {}).items()):
            click.echo(f"skip {reason}: {count}")
        rows = [
            {
                "genome_object_id": g["genome_object_id"][:12],
                "genes": g["genes_loaded"],
                "results": len(g["annotation_results_used"]),
                "source": g["annotation_source"],
                "gene_calls": g["gene_call_tool"],
            }
            for g in data.get("genomes") or []
        ]
    elif verb == "vault-shard":
        click.echo(f"prefix={data.get('prefix')} delivery_id={data.get('delivery_id')} out files={len(data.get('files') or {})}")
        for reason, count in sorted((data.get("counts") or {}).items()):
            click.echo(f"count {reason}: {count}")
        rows = [{"table": t, "rows": n} for t, n in (data.get("rows_per_table") or {}).items()]
    elif verb == "backfill-list":
        rows = data.get("presets")
    elif verb in ("backfill-run", "backfill-shard"):
        click.echo(
            f"run_id={data.get('run_id')} out={data.get('out')} "
            f"dataset={data.get('tenant')}.{data.get('dataset')}"
        )
        click.echo(
            f"units: {data.get('unit_count')} ({data.get('unit_kind')})"
            + (f" slice={data.get('slice')}" if data.get("slice") else "")
            + (f" limit={data.get('limit')}" if data.get("limit") else "")
        )
        rows = data.get("units")
    elif verb == "backfill-status":
        totals = data.get("totals") or {}
        click.echo(f"run_id={data.get('run_id')} out={data.get('out')}")
        click.echo(
            "units: "
            + ", ".join(f"{k}={v}" for k, v in sorted(totals.items()))
            + f", planned-not-started={len(data.get('pending_units') or [])}"
        )
        for skip in data.get("skipped") or []:
            click.echo(f"skipped {skip['reason']}: {skip['count']}")
        rows = data.get("tables")

    if rows is None:
        # Fallback: print the data dict compactly (should not normally happen).
        click.echo(json.dumps(data, default=str))
        return

    if not rows:
        click.echo("(no rows)")
        return

    _render_table(rows)


def _without(
    rows: Optional[list[dict[str, Any]]], *keys: str
) -> Optional[list[dict[str, Any]]]:
    """``rows`` with ``keys`` projected out, for the fixed-width renderer.

    A PROJECTION of the serialised dict, never a second computation of it
    (output-contract rule 1): the dropped keys are the nested reports printed
    above as their own lines, and a nested dict in a fixed-width cell is
    unreadable. ``--json`` still carries all of them.
    """
    if rows is None:
        return None
    return [
        {key: value for key, value in row.items() if key not in keys}
        for row in rows
    ]


def _render_table(rows: list[dict[str, Any]]) -> None:
    """Render a list of uniform dict rows as a fixed-width text table."""
    columns: list[str] = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    widths = {
        col: max(len(col), *(len(_cell(row.get(col))) for row in rows))
        for col in columns
    }
    header = "  ".join(f"{col:<{widths[col]}}" for col in columns)
    click.echo(header)
    click.echo("-" * len(header))
    for row in rows:
        click.echo(
            "  ".join(f"{_cell(row.get(col)):<{widths[col]}}" for col in columns)
        )


def _cell(value: Any) -> str:
    """Format one cell value for the human table."""
    if value is None:
        return "—"
    if isinstance(value, (list, tuple)):
        return ",".join(str(v) for v in value)
    return str(value)


# ---------------------------------------------------------------------------
# Capability construction
# ---------------------------------------------------------------------------


def _capability() -> Any:
    """Construct a :class:`ClearinghouseCapability` (lazy import — no pod dep).

    Imported inside the function so importing this CLI module never pulls a
    pod-only dependency and so ``kbu --help`` stays fast and import-safe.
    """
    from ...domains.kbase.berdl.clearinghouse_capability import (
        ClearinghouseCapability,
    )

    return ClearinghouseCapability()


def _locus(cap: Any) -> str:
    """Report the capability's execution locus, defensively."""
    return cap._locus()  # noqa: SLF001 -- the only locus source is the capability


def _require_in_pod_or_refuse(cap: Any, verb: str) -> None:
    """Refuse an in-pod-only operator verb off-pod, EARLY, naming the locus.

    The load/verify verbs write (or read back a write) through a Spark session
    that exists only inside the BERDL pod. The refusal must be EARLY -- before
    ``ingest_shards``/``verify_run`` resolves any namespace, opens the ledger, or
    makes any transport call -- and it must NAME THE LOCUS as the reason: a user
    who just ran ``kbu clearinghouse stats`` from a laptop will run
    ``kbu clearinghouse load`` next, and a bare ``BerdlLoadRefusedError`` from
    deep in a transport is not an adequate answer. Resolving the locus here and
    raising a :class:`click.ClickException` gives a clean non-zero exit with a
    stderr message that says exactly why, in both human and ``--json`` mode,
    with zero transport calls made.
    """
    locus = _locus(cap)
    if locus != "in_pod":
        raise click.ClickException(
            f"clearinghouse {verb} is IN-POD ONLY and this process is "
            f"{locus!r}: it writes through a Spark session that exists only "
            "inside the BERDL JupyterHub pod, so nothing has been staged and no "
            "transport call has been made. Run this from inside the pod. (The "
            f"locus {locus!r} is the reason, not a missing flag.)"
        )


# ---------------------------------------------------------------------------
# Hash-input parsing (a --hash value or a --hashes-file, no hash handling)
# ---------------------------------------------------------------------------


def _read_hashes(hash_value: Optional[str], hashes_file: Optional[str]) -> list[str]:
    """Collect caller-supplied hash strings from ``--hash`` and/or a file.

    This does NO encoding, validation, or normalisation of the hashes — that is
    the capability's job (Rule 4: every hash is encoded and bound there). This
    only gathers the raw strings the operator supplied. A file contributes one
    hash per non-blank line.
    """
    out: list[str] = []
    if hash_value:
        out.append(hash_value)
    if hashes_file:
        with open(hashes_file, encoding="utf-8") as fh:
            for line in fh:
                stripped = line.strip()
                if stripped:
                    out.append(stripped)
    return out


def _parameter_set_filter(
    parameter_set_hashes: tuple[str, ...], default_parameters: bool
) -> Optional[list[str]]:
    """Union ``--parameter-set-hash`` and ``--default-parameters`` into one filter.

    ``--default-parameters`` is exact shorthand for
    ``--parameter-set-hash <DEFAULT_PARAMETER_SET_HASH>``, so combining the two
    UNIONS them rather than letting either win: an operator asking for "the
    default run and this one tuned run" means both, and silently dropping one
    of them would answer a question nobody asked.

    Returns ``None`` when neither flag was given -- which is "no filter at
    all", NOT "match nothing". That distinction is the capability's
    (``None`` applies no filter, ``[]`` matches nothing), and conflating them
    here would turn a plain ``results`` call into one that returns no rows.

    Order is preserved and duplicates collapsed, so passing the default hash
    both ways yields one value, not two.
    """
    out: list[str] = []
    for value in parameter_set_hashes:
        if value not in out:
            out.append(value)
    if default_parameters and DEFAULT_PARAMETER_SET_HASH not in out:
        out.append(DEFAULT_PARAMETER_SET_HASH)
    return out or None


def _exit_on_integrity_failure(envelope: dict[str, Any]) -> None:
    """Exit non-zero when a built envelope carries a parameter-set integrity finding.

    Called AFTER :func:`_emit`, never instead of it: the envelope is still
    published (a dashboard reads the findings out of
    ``data.parameter_set_integrity``, and an operator needs to see WHAT is
    broken), and only then does the process exit non-zero so the finding is a
    FAILURE rather than a warning a script can ignore.
    """
    report = envelope.get("data", {}).get("parameter_set_integrity") or {}
    if report.get("failures"):
        raise SystemExit(1)


def _load_failures(envelope: dict[str, Any]) -> list[str]:
    """Every batch of a ``load`` envelope that was NOT accepted, with its why.

    Two classes, both of which a load used to be able to exit zero over:

    - A batch REFUSED by the pre-commit join assertions. A non-empty shard run
      that resolves zero keys is a wrong join key, and fill-only's "a batch
      with no surviving rows is committed without a write" made it look like a
      clean idempotent no-op.
    - A batch whose bytes have not arrived -- ``syncing`` (re-run; the ledger
      resumes) or a failed delivery past the transfer deadline. Neither is a
      completed load, so neither may exit zero: "nothing was written" and
      "everything was already there" are the same envelope otherwise.
    """
    lines: list[str] = []
    for report in envelope.get("data", {}).get("tables") or ():
        assertions = report.get("join_assertions") or {}
        if assertions and not assertions.get("ok", True):
            lines.extend(str(line) for line in assertions.get("failures") or ())
        transfer = report.get("transfer")
        if transfer:
            lines.append(str(report.get("error") or transfer))
        # The staged (lw-18) route names a refused or failed unit's reasons
        # in ``failures``; the driver-side route never sets that key.
        lines.extend(str(line) for line in report.get("failures") or ())
    return lines


def _exit_on_load_failure(envelope: dict[str, Any]) -> None:
    """Exit non-zero when any batch was refused or had not arrived.

    After :func:`_emit`, for the same reason :func:`_exit_on_integrity_failure`
    is: the operator needs the per-batch counts, and only then the status.
    """
    if _load_failures(envelope):
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# ``kbu clearinghouse`` group
# ---------------------------------------------------------------------------


@click.group(name="clearinghouse")
def clearinghouse_cmd() -> None:
    """Read verbs over the fifteen-table BERDL clearinghouse.

    All read verbs work off-pod and DEGRADE rather than fail (an unavailable
    in-pod-only field is omitted and reported in ``warnings``). Under ``--json``
    every verb emits exactly one envelope object; see the module docs for the
    output contract and the docs page for the locus table.
    """


# ---------------------------------------------------------------------------
# tables
# ---------------------------------------------------------------------------


def _build_tables(cap: Any) -> dict[str, Any]:
    """Build the ``tables`` envelope: the fifteen tables with counts + specs."""
    tables = cap.tables()
    return _envelope(
        "tables",
        locus=_locus(cap),
        data={"tables": tables},
        warnings=[],
    )


@clearinghouse_cmd.command(name="tables")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def tables_cmd(as_json: bool) -> None:
    """List the fifteen tables with kind, entity_type, partition spec, row count."""
    _emit(_build_tables(_capability()), as_json=as_json)


# ---------------------------------------------------------------------------
# stats
# ---------------------------------------------------------------------------


def _build_stats(cap: Any, *, include_files: bool) -> dict[str, Any]:
    """Build the ``stats`` envelope: per-table row counts (+ optional files).

    The capability owns the degradation: off-pod with ``include_files`` it
    returns the row-count rows WITHOUT file fields and populates its own
    ``warnings`` list. Those warnings are lifted straight into the envelope so
    a degraded answer never has an empty ``warnings`` (output-contract rule 3).
    """
    result = cap.stats(include_files=include_files)
    return _envelope(
        "stats",
        locus=_locus(cap),
        data={"tables": result.get("tables", [])},
        warnings=list(result.get("warnings", [])),
    )


@clearinghouse_cmd.command(name="stats")
@click.option(
    "--include-files",
    "include_files",
    is_flag=True,
    default=False,
    help="Also report Iceberg data-file counts and average sizes (IN-POD ONLY; "
    "omitted with a warning off-pod).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def stats_cmd(include_files: bool, as_json: bool) -> None:
    """Per-table row counts; with --include-files, data-file counts and sizes."""
    _emit(
        _build_stats(_capability(), include_files=include_files),
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# known
# ---------------------------------------------------------------------------


def _build_known(cap: Any, *, entity_type: str, hashes: list[str]) -> dict[str, Any]:
    """Build the ``known`` envelope: which supplied hashes are in ``<T>_entity``."""
    warnings: list[str] = []
    if not hashes:
        warnings.append("no hashes supplied (--hash or --hashes-file); nothing probed.")
    present = cap.known(entity_type, hashes)
    return _envelope(
        "known",
        locus=_locus(cap),
        data={
            "entity_type": entity_type,
            "requested": len(hashes),
            "present": present,
        },
        warnings=warnings,
    )


@clearinghouse_cmd.command(name="known")
@click.option("--type", "entity_type", required=True, help="Entity type.")
@click.option("--hash", "hash_value", default=None, help="A single hash to probe.")
@click.option(
    "--hashes-file",
    "hashes_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="File of hashes, one per line.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def known_cmd(
    entity_type: str,
    hash_value: Optional[str],
    hashes_file: Optional[str],
    as_json: bool,
) -> None:
    """Report which of the supplied hashes are present in <type>_entity."""
    hashes = _read_hashes(hash_value, hashes_file)
    _emit(
        _build_known(_capability(), entity_type=entity_type, hashes=hashes),
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------


def _build_show(cap: Any, *, entity_type: str, hash_value: str) -> dict[str, Any]:
    """Build the ``show`` envelope: presence + content + current-state results.

    Composes three sanctioned capability reads for one hash — this is
    orchestration, NOT query logic: entity-table presence via ``known()``, the
    type-specialized content row via ``content()``, and current-state results
    via ``results()``. The capability owns every table name, hash encoding, and
    query.
    """
    present = bool(cap.known(entity_type, [hash_value]))
    content = cap.content(entity_type, [hash_value])
    results = cap.results(entity_type, [hash_value])
    return _envelope(
        "show",
        locus=_locus(cap),
        data={
            "entity_type": entity_type,
            "hash": hash_value,
            "present": present,
            "content": content,
            "results": results,
        },
        warnings=[],
    )


@clearinghouse_cmd.command(name="show")
@click.option("--type", "entity_type", required=True, help="Entity type.")
@click.option("--hash", "hash_value", required=True, help="The hash to show.")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def show_cmd(entity_type: str, hash_value: str, as_json: bool) -> None:
    """Show one entity: presence + type-specialized content + current-state results."""
    _emit(
        _build_show(_capability(), entity_type=entity_type, hash_value=hash_value),
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# content
# ---------------------------------------------------------------------------


def _build_content(
    cap: Any, *, entity_type: str, hashes: list[str], all_types: bool
) -> dict[str, Any]:
    """Build the ``content`` envelope: content rows for the supplied hashes.

    ``--all-types`` reads the explicitly-lossy ``all_content`` UNION-ALL view
    (shared columns only) via ``content_all_types()``; without it, the full
    type-specialized rows come from ``content()`` for the named type.
    """
    warnings: list[str] = []
    if not hashes:
        warnings.append("no hashes supplied (--hash or --hashes-file); nothing read.")
    if all_types:
        warnings.append(
            "--all-types reads the lossy all_content view: only columns common "
            "to all five content tables are returned (no sequence, "
            "fasta_reference, definition, ...). Name a --type without "
            "--all-types for full rows."
        )
        rows = cap.content_all_types(hashes)
    else:
        rows = cap.content(entity_type, hashes)
    return _envelope(
        "content",
        locus=_locus(cap),
        data={
            "entity_type": None if all_types else entity_type,
            "all_types": all_types,
            "requested": len(hashes),
            "content": rows,
        },
        warnings=warnings,
    )


@clearinghouse_cmd.command(name="content")
@click.option(
    "--type",
    "entity_type",
    default=None,
    help="Entity type (required unless --all-types).",
)
@click.option("--hash", "hash_value", default=None, help="A single hash.")
@click.option(
    "--hashes-file",
    "hashes_file",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="File of hashes, one per line.",
)
@click.option(
    "--all-types",
    "all_types",
    is_flag=True,
    default=False,
    help="Read the explicitly-lossy all_content UNION-ALL view across all five "
    "types (shared columns only).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def content_cmd(
    entity_type: Optional[str],
    hash_value: Optional[str],
    hashes_file: Optional[str],
    all_types: bool,
    as_json: bool,
) -> None:
    """Content rows for the supplied hashes; --all-types for the lossy view."""
    if not all_types and not entity_type:
        raise click.UsageError("--type is required unless --all-types is given.")
    hashes = _read_hashes(hash_value, hashes_file)
    _emit(
        _build_content(
            _capability(),
            entity_type=entity_type or "",
            hashes=hashes,
            all_types=all_types,
        ),
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# results
# ---------------------------------------------------------------------------


def _annotate_with_registry_text(
    cap: Any, rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Add each row's registry text beside its ``parameter_set_hash``.

    A bare hash is opaque -- "which of these two runs used a threshold of
    1e-5?" is unanswerable from a 64-character digest -- so the human output
    needs the registry's ``canonical_json`` ON the row, next to the hash it
    explains, not in a separate lookup table the reader has to join by eye.

    One ``parameter_sets()`` call covers every distinct hash in the page, so
    this costs one extra query regardless of row count. A hash with no
    registry row gets ``None``, which renders as the empty cell -- an orphan
    (``parameter_set_orphans`` is the verb that reports those as failures).

    Returns ``(rows, warnings)``. If the lookup refuses because a STORED hash
    is malformed, the annotation is skipped and a warning is returned rather
    than the whole ``results`` read failing: the rows themselves are still
    the right answer, and bad stored data is the integrity verb's business.
    No hash is parsed, validated or normalised here -- the values are passed
    through to the capability, which owns every hash check (Rule 4).
    """
    digests: list[str] = []
    for row in rows:
        value = row.get("parameter_set_hash")
        if isinstance(value, str) and value not in digests:
            digests.append(value)
    if not digests:
        return rows, []
    try:
        registry = cap.parameter_sets(digests)
    except ValueError as exc:
        return rows, [
            "could not annotate results with their parameter-set text: "
            f"{exc} Run `kbu clearinghouse health` for the full "
            "parameter-set integrity report."
        ]
    text = {
        entry.get("parameter_set_hash"): entry.get("canonical_json")
        for entry in registry
    }
    return [
        {**row, "parameter_set": text.get(row.get("parameter_set_hash"))}
        if "parameter_set_hash" in row
        else row
        for row in rows
    ], []


def _build_results(
    cap: Any,
    *,
    entity_type: str,
    hash_value: Optional[str],
    source: Optional[str],
    result_type: Optional[str],
    parameter_set_hashes: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Build the ``results`` envelope: current-state results for ``<T>_result``.

    With ``--hash`` the point-filtered ``results()`` is used; without it, the
    whole-table ``current_state()`` is used. ``--source`` and ``--result-type``
    are passed through to the capability as the (list-shaped) filters it
    accepts.

    ``parameter_set_hashes`` (from ``--parameter-set-hash`` /
    ``--default-parameters``, unioned by :func:`_parameter_set_filter`) is
    handed to the capability, which pushes it into the derivation as a
    PRE-FILTER so each parameter set wins its own current-state window. The
    CLI does no filtering of its own.

    Every returned row is then annotated with its registry text (see
    :func:`_annotate_with_registry_text`), so the human table shows what each
    hash MEANS beside the hash. The field is additive, so
    ``schema_version`` does not move.
    """
    sources = [source] if source else None
    result_types = [result_type] if result_type else None
    if hash_value:
        rows = cap.results(
            entity_type,
            [hash_value],
            sources=sources,
            result_types=result_types,
            parameter_set_hashes=parameter_set_hashes,
        )
    else:
        rows = cap.current_state(
            entity_type,
            sources=sources,
            result_types=result_types,
            parameter_set_hashes=parameter_set_hashes,
        )
    rows, warnings = _annotate_with_registry_text(cap, list(rows))
    return _envelope(
        "results",
        locus=_locus(cap),
        data={
            "entity_type": entity_type,
            "hash": hash_value,
            "source": source,
            "result_type": result_type,
            "parameter_set_hashes": parameter_set_hashes,
            "results": rows,
        },
        warnings=warnings,
    )


@clearinghouse_cmd.command(name="results")
@click.option("--type", "entity_type", required=True, help="Entity type.")
@click.option("--hash", "hash_value", default=None, help="Filter to one hash.")
@click.option("--source", "source", default=None, help="Filter to one source.")
@click.option(
    "--result-type", "result_type", default=None, help="Filter to one result_type."
)
@click.option(
    "--parameter-set-hash",
    "parameter_set_hashes",
    multiple=True,
    metavar="HASH",
    help=(
        "Filter to this parameter_set_hash. Repeatable; unions with "
        "--default-parameters."
    ),
)
@click.option(
    "--default-parameters",
    "default_parameters",
    is_flag=True,
    default=False,
    help=(
        "Shorthand for --parameter-set-hash <the default (empty) parameter "
        "set>. Unions with any --parameter-set-hash given."
    ),
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def results_cmd(
    entity_type: str,
    hash_value: Optional[str],
    source: Optional[str],
    result_type: Optional[str],
    parameter_set_hashes: tuple[str, ...],
    default_parameters: bool,
    as_json: bool,
) -> None:
    """Current-state results for <type>_result (whole-table, or filtered by hash)."""
    _emit(
        _build_results(
            _capability(),
            entity_type=entity_type,
            hash_value=hash_value,
            source=source,
            result_type=result_type,
            parameter_set_hashes=_parameter_set_filter(
                parameter_set_hashes, default_parameters
            ),
        ),
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# sources
# ---------------------------------------------------------------------------


def _build_sources(
    cap: Any, *, entity_type: Optional[str], by_parameter_set: bool = False
) -> dict[str, Any]:
    """Build the ``sources`` envelope: distinct source values with row counts.

    The DEFAULT grain is one row per source and does not move: a consumer
    keyed on ``source`` must not start seeing duplicate rows under an
    unchanged ``schema_version``. ``--by-parameter-set`` opts into the finer
    ``(source, parameter_set_hash)`` grain, which also carries the registry's
    ``canonical_json``. ``by_parameter_set`` is echoed into ``data`` so a
    consumer can tell from the envelope alone which grain it is holding.
    """
    rows = cap.sources(entity_type, by_parameter_set=by_parameter_set)
    return _envelope(
        "sources",
        locus=_locus(cap),
        data={
            "entity_type": entity_type,
            "by_parameter_set": by_parameter_set,
            "sources": rows,
        },
        warnings=[],
    )


@clearinghouse_cmd.command(name="sources")
@click.option(
    "--type",
    "entity_type",
    default=None,
    help="Restrict to one entity type (default: all five result tables).",
)
@click.option(
    "--by-parameter-set",
    "by_parameter_set",
    is_flag=True,
    default=False,
    help=(
        "One row per (source, parameter_set_hash) with the registry text, "
        "instead of one row per source."
    ),
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def sources_cmd(
    entity_type: Optional[str], by_parameter_set: bool, as_json: bool
) -> None:
    """Distinct source values with row counts, per result table."""
    _emit(
        _build_sources(
            _capability(),
            entity_type=entity_type,
            by_parameter_set=by_parameter_set,
        ),
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# parameter-sets
# ---------------------------------------------------------------------------


def _build_parameter_sets(
    cap: Any, *, hashes: Optional[list[str]]
) -> dict[str, Any]:
    """Build the ``parameter-sets`` envelope: what each registered hash means.

    Thin over :meth:`ClearinghouseCapability.parameter_sets`, which returns
    ONE representative row per hash even when the append-only registry holds
    several for it (a retry appends one). The CLI does not de-duplicate --
    that is the capability's job and it does it in SQL.
    """
    rows = cap.parameter_sets(hashes)
    return _envelope(
        "parameter-sets",
        locus=_locus(cap),
        data={"hashes": hashes, "parameter_sets": rows},
        warnings=[],
    )


@clearinghouse_cmd.command(name="parameter-sets")
@click.option(
    "--hash",
    "hashes",
    multiple=True,
    metavar="HASH",
    help="Restrict to this parameter_set_hash. Repeatable. Default: all.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def parameter_sets_cmd(hashes: tuple[str, ...], as_json: bool) -> None:
    """List the parameter-set registry: what each parameter_set_hash means."""
    _emit(
        _build_parameter_sets(_capability(), hashes=list(hashes) or None),
        as_json=as_json,
    )


# ---------------------------------------------------------------------------
# aliases / resolve
# ---------------------------------------------------------------------------


def _build_aliases(
    cap: Any,
    *,
    entity_type: Optional[str],
    entity_hash: Optional[str],
    alias_sources: Optional[list[str]],
    alias_ids: Optional[list[str]],
) -> dict[str, Any]:
    """Build the ``aliases`` envelope: every identifier known for the entities.

    ``entity_type=None`` reads the ``all_alias`` view (all five types); it is
    NOT defaulted to one type. ``alias_sources`` / ``alias_ids`` keep the
    capability's ``None`` (no filter) vs ``[]`` (match nothing) distinction;
    the command layer passes ``None`` for an unpassed option.
    """
    rows = cap.aliases(
        entity_type,
        entity_hash,
        alias_sources=alias_sources,
        alias_ids=alias_ids,
    )
    return _envelope(
        "aliases",
        locus=_locus(cap),
        data={
            "entity_type": entity_type,
            "hash": entity_hash,
            "alias_sources": alias_sources,
            "alias_ids": alias_ids,
            "aliases": rows,
        },
        warnings=[],
    )


def _resolve_failure(
    cap: Any,
    *,
    entity_type: Optional[str],
    alias_source: str,
    alias_id: str,
    kind: str,
    message: str,
) -> dict[str, Any]:
    """Build the ONE failure envelope ``resolve`` publishes before exiting 1."""
    return _envelope(
        "resolve",
        locus=_locus(cap),
        data={
            "entity_type": entity_type,
            "alias_source": alias_source,
            "alias_id": alias_id,
            "found": False,
            "hash": None,
            "error": {"kind": kind, "message": message},
        },
        warnings=[message],
    )


def _build_resolve(
    cap: Any,
    *,
    entity_type: Optional[str],
    alias_source: str,
    alias_id: str,
) -> tuple[dict[str, Any], bool]:
    """Build the ``resolve`` envelope; return ``(envelope, ok)``.

    "Not known" is a SUCCESSFUL answer (``found: false``, ``hash: null``, ok).
    ``ok`` is False -- and the envelope is a failure envelope carrying
    ``data.error`` -- for: a contested alias (``AliasAmbiguousError``), a
    non-invertible source (``AliasNotInvertibleError``, pointing at the
    ``aliases`` verb), and bad input (``ValueError``: unknown source or type).
    The two alias errors are ``RuntimeError`` subclasses, so each is caught by
    name. Anything else (transport/query errors) propagates: non-zero exit.
    """
    from ...domains.kbase.berdl.clearinghouse_capability import (
        AliasAmbiguousError,
        AliasNotInvertibleError,
    )

    def fail(kind: str, message: str) -> tuple[dict[str, Any], bool]:
        return (
            _resolve_failure(
                cap,
                entity_type=entity_type,
                alias_source=alias_source,
                alias_id=alias_id,
                kind=kind,
                message=message,
            ),
            False,
        )

    try:
        found = cap.resolve(alias_source, alias_id, entity_type=entity_type)
    except AliasAmbiguousError as exc:
        return fail("ambiguous", str(exc))
    except AliasNotInvertibleError as exc:
        return fail(
            "not_invertible",
            f"{exc} (use `kbu clearinghouse aliases --alias-source "
            f"{alias_source} --alias-id {alias_id}` for the set)",
        )
    except ValueError as exc:
        return fail("invalid_input", str(exc))
    return (
        _envelope(
            "resolve",
            locus=_locus(cap),
            data={
                "entity_type": entity_type,
                "alias_source": alias_source,
                "alias_id": alias_id,
                "found": found is not None,
                "hash": found,
            },
            warnings=[],
        ),
        True,
    )


@clearinghouse_cmd.command(name="aliases")
@click.option(
    "--type",
    "entity_type",
    default=None,
    help="Read one <type>_alias table (default: the all_alias view, all five).",
)
@click.option("--hash", "entity_hash", default=None, help="Restrict to one entity hash.")
@click.option(
    "--alias-source",
    "alias_sources",
    multiple=True,
    metavar="SOURCE",
    help="Restrict to this alias_source. Repeatable. Default: no filter.",
)
@click.option(
    "--alias-id",
    "alias_ids",
    multiple=True,
    metavar="ID",
    help="Restrict to this alias_id. Repeatable. Default: no filter.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def aliases_cmd(
    entity_type: Optional[str],
    entity_hash: Optional[str],
    alias_sources: tuple[str, ...],
    alias_ids: tuple[str, ...],
    as_json: bool,
) -> None:
    """List every identifier (alias) known for the selected entities."""
    try:
        envelope = _build_aliases(
            _capability(),
            entity_type=entity_type,
            entity_hash=entity_hash,
            # `() -> [] -> None`: an unpassed option is "no filter", never
            # "match nothing" (same idiom as parameter-sets --hash).
            alias_sources=list(alias_sources) or None,
            alias_ids=list(alias_ids) or None,
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    _emit(envelope, as_json=as_json)


@clearinghouse_cmd.command(name="resolve")
@click.option("--alias-source", "alias_source", required=True, help="The alias_source.")
@click.option("--alias-id", "alias_id", required=True, help="The alias_id.")
@click.option(
    "--type",
    "entity_type",
    default=None,
    help="Read one <type>_alias table (default: the all_alias view, all five).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def resolve_cmd(
    alias_source: str, alias_id: str, entity_type: Optional[str], as_json: bool
) -> None:
    """Print the entity hash currently carrying an identifier.

    Exits 0 when the alias is not known. Exits 1 for a contested alias, a
    non-invertible source, or an invalid source/type.
    """
    envelope, ok = _build_resolve(
        _capability(),
        entity_type=entity_type,
        alias_source=alias_source,
        alias_id=alias_id,
    )
    _emit(envelope, as_json=as_json)
    if not ok:
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------


def _build_health(cap: Any) -> dict[str, Any]:
    """Build the ``health`` envelope: data-file fragmentation, threshold-flagged.

    Composes ``stats(include_files=True)`` and flags every table whose average
    Iceberg data-file size is below :data:`HEALTH_MIN_AVG_FILE_SIZE_BYTES`. It
    only REPORTS the fragmentation condition — compaction is owned elsewhere.
    Off-pod the file fields are unavailable, so the capability's own warning is
    lifted into the envelope and no table can be evaluated (a degraded answer
    with a non-empty ``warnings`` — output-contract rule 3).

    It ALSO runs the parameter-set registry integrity check
    (``parameter_set_orphans()``) and carries the whole report in
    ``data.parameter_set_integrity``. Those findings are FAILURES, not
    warnings, and they are deliberately kept out of ``warnings``:
    fragmentation is a table that wants compacting, whereas an orphaned,
    malformed, conflicting or mis-hashed registry entry means a stored result
    cannot be attributed to the parameters that produced it. ``health`` exits
    NON-ZERO when any finding is present (see
    :func:`_exit_on_integrity_failure`), so a monitor notices.

    ``data.alias_integrity`` (``alias_orphans()``) is the DELIBERATE opposite.
    An alias whose entity has no row yet is legal (the alias arrives before the
    entity), so that report carries no ``failures`` key, is NOT read by
    :func:`_exit_on_integrity_failure`, and is NOT put in ``warnings`` (a
    warning marks a degraded answer; an orphan count is a complete answer about
    a legitimate state). A non-zero orphan count leaves ``health`` exiting zero.
    """
    result = cap.stats(include_files=True)
    warnings = list(result.get("warnings", []))
    fragmented: list[dict[str, Any]] = []
    evaluated = 0
    for report in result.get("tables", []):
        avg = report.get("avg_file_size_bytes")
        if avg is None:
            # File fields absent (off-pod, or an empty table): cannot evaluate.
            continue
        evaluated += 1
        if avg < HEALTH_MIN_AVG_FILE_SIZE_BYTES:
            fragmented.append(
                {
                    "name": report.get("name"),
                    "avg_file_size_bytes": avg,
                    "data_file_count": report.get("data_file_count"),
                    "row_count": report.get("row_count"),
                }
            )
    if evaluated == 0 and not warnings:
        warnings.append(
            "no table could be evaluated for fragmentation (no data-file sizes "
            "available); run health in-pod for file metadata."
        )
    integrity = cap.parameter_set_orphans()
    alias_integrity = cap.alias_orphans()
    return _envelope(
        "health",
        locus=_locus(cap),
        data={
            "threshold_bytes": HEALTH_MIN_AVG_FILE_SIZE_BYTES,
            "tables_evaluated": evaluated,
            "tables": fragmented,
            "parameter_set_integrity": integrity,
            "alias_integrity": alias_integrity,
        },
        warnings=warnings,
    )


@clearinghouse_cmd.command(name="health")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def health_cmd(as_json: bool) -> None:
    """Flag fragmented tables and parameter-set registry integrity failures."""
    envelope = _build_health(_capability())
    _emit(envelope, as_json=as_json)
    _exit_on_integrity_failure(envelope)


# ===========================================================================
# Operator verbs: plan / shard / load / verify
#
# These drive the SHARD stage (plan, shard -- anywhere, no pod, no credentials)
# and the INGEST stage (load, verify -- IN-POD ONLY). They are the same facade
# discipline as the read verbs: each builds ONE envelope via a ``_build_*``
# helper and emits it under the SAME output contract. The command layer holds
# NO ingest logic of its own -- ``plan``/``shard`` call the sanctioned
# shard-stage module functions (clearinghouse_manifest.shard_plan and the
# sharder), and ``load``/``verify`` call ClearinghouseCapability.ingest_shards /
# .verify_run, which own the dev 1206 pre-write assertion, the dev 1194
# postflight check, and the run ledger. A verb NEVER weakens those guards: a
# write-target mismatch or an ambiguous ledger is reported and the verb exits
# non-zero; it never drives past the guard.
# ===========================================================================


def _shard_stage() -> Any:
    """Lazy-import the shard-stage modules (pure; no pod, no credentials).

    Returned as a tuple ``(manifest_module, shard_module)``. Imported inside
    the function so ``kbu --help`` and the read verbs never pull pyarrow or the
    manifest parser, mirroring :func:`_capability`.
    """
    from ...domains.kbase.berdl import (
        clearinghouse_manifest as manifest_module,
    )
    from ...domains.kbase.berdl import (
        clearinghouse_shard as shard_module,
    )

    return manifest_module, shard_module


def _manifest_error_types() -> tuple[type[BaseException], ...]:
    """Return the manifest/shard-time error types ``plan``/``shard`` translate.

    A :class:`~clearinghouse_manifest.ManifestError` (the plan-time validation
    failure that names the offending key) becomes a clean non-zero
    :class:`click.ClickException` rather than a traceback. Imported lazily so the
    CLI import stays pod-free; falls back to :class:`ValueError` (ManifestError's
    own base) if the import is unavailable.
    """
    try:
        from ...domains.kbase.berdl.clearinghouse_manifest import ManifestError

        return (ManifestError,)
    except Exception:  # pragma: no cover - defensive: keep the CLI importable
        return (ValueError,)


def _default_run_id(shard_dir: str) -> str:
    """Derive a default ``run_id`` from a shard directory's name.

    ``verify`` names a LOAD EXECUTION, and an execution id is a ULID the load
    minted, so there is no derivable default that is right -- this is a
    last-resort fallback for the case where the operator shards, loads and
    verifies under one caller-chosen id. A ``verify`` whose id names no
    execution reports exactly that (``no inventory at ...``) rather than
    inventing an answer. ``load`` does NOT use this: omitting its ``--run-id``
    mints a new execution.
    """
    from pathlib import Path

    name = Path(shard_dir).resolve().name
    return name or "run"


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


def _build_plan(manifest_path: str) -> dict[str, Any]:
    """Build the ``plan`` envelope: per-table row ESTIMATES and target shard sizes.

    Resolves the manifest through
    :func:`clearinghouse_manifest.load_manifest` +
    :func:`~clearinghouse_manifest.shard_plan` (the single plan-time validator --
    an invalid manifest raises :class:`ManifestError` naming the offending key,
    which :func:`plan_cmd` turns into a non-zero exit) and reports, per target
    table, the estimated row count and the shard count/target size sharding
    WOULD produce. It WRITES NOTHING and runs anywhere; it is not locus-gated.

    PLAN NEVER ITERATES SOURCE RECORDS. It used to count with
    ``sum(1 for _ in adapter.iter_records())`` -- a FULL SCAN of the source to
    print one number, which on the real 264M-document protein store costs the
    same read as the sharding run it is meant to be a cheap preview of. The
    count now comes from :meth:`SourceAdapter.estimate_rows`, which is
    metadata-only by contract (parquet footer, ``estimated_document_count()``,
    ``COUNT(*)``) and may legitimately be ``None``. ``estimate_method`` names
    the mechanism beside the number, because an estimate whose provenance is
    unstated cannot be judged -- and ``"unavailable"`` is a better answer than
    an accurate number nobody can afford.
    """
    import math

    manifest_module, shard_module = _shard_stage()
    manifest = manifest_module.load_manifest(manifest_path)
    plans = manifest_module.shard_plan(manifest)  # validates; raises on bad key

    target_bytes = shard_module.DEFAULT_TARGET_BYTES
    tables: list[dict[str, Any]] = []
    warnings: list[str] = []
    # Estimate each source ONCE and reuse it for every target table that source
    # feeds (a source with kinds=[entity, content] shards the same records to
    # two tables).
    source_stats: dict[str, tuple[Optional[int], str, int]] = {}
    for plan in plans:
        stats = source_stats.get(plan.source_name)
        if stats is None:
            src = next(s for s in manifest.sources if s.name == plan.source_name)
            adapter = shard_module.get_adapter(src)
            row_count = adapter.estimate_rows()
            estimate_method = adapter.estimate_rows_method()
            est_bytes = max(1, adapter.estimate_bytes())
            if row_count is None:
                warnings.append(
                    f"source {plan.source_name!r}: no cheap row-count estimate "
                    f"is available from the {src.adapter!r} adapter for this "
                    "source; row_count is null. plan never scans a source to "
                    "produce one."
                )
            stats = (row_count, estimate_method, est_bytes)
            source_stats[plan.source_name] = stats
        row_count, estimate_method, est_bytes = stats
        shard_count = max(1, math.ceil(est_bytes / target_bytes))
        tables.append(
            {
                "table": plan.table,
                "source": plan.source_name,
                "entity_type": plan.entity_type,
                "kind": plan.kind,
                "row_count": row_count,
                "estimate_method": estimate_method,
                "estimated_source_bytes": est_bytes,
                "target_shard_bytes": target_bytes,
                "estimated_shards": shard_count,
            }
        )
    return _envelope(
        "plan",
        locus="anywhere",
        data={"manifest": manifest_path, "tables": tables},
        warnings=warnings,
    )


@clearinghouse_cmd.command(name="plan")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False))
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def plan_cmd(manifest: str, as_json: bool) -> None:
    """Resolve a manifest; report per-table row counts and target shard sizes. Writes nothing."""
    try:
        envelope = _build_plan(manifest)
    except _manifest_error_types() as exc:
        # An invalid manifest exits non-zero with the offending key named (the
        # ManifestError message already names the source/block/key), and nothing
        # is written -- shard_plan validates before any file could be produced.
        raise click.ClickException(str(exc)) from exc
    _emit(envelope, as_json=as_json)


# ---------------------------------------------------------------------------
# shard
# ---------------------------------------------------------------------------


def _build_shard(
    manifest_path: str, *, out_dir: str, target_bytes: Optional[int]
) -> dict[str, Any]:
    """Build the ``shard`` envelope: the bronze shards written under ``out_dir``.

    Thin over :func:`clearinghouse_shard.shard_manifest`, which validates the
    manifest at plan time (so a bad manifest fails BEFORE any file is written)
    and writes one directory per target table of sorted bronze parquet. Runs
    anywhere -- sharding needs CPU and disk, no pod and no credentials. Reports
    one row per written shard (table, batch, path, rows, hash range, sha256),
    plus the run inventory's own ids and the per-source skip counts, so an
    operator sees what was DROPPED without opening ``run.json``.

    One invocation is one UNIT of a run and appends itself to
    ``<out>/run.json`` atomically when it finishes. ``manifest_path`` is handed
    down so the inventory's ``manifest_sha256`` is of the real file bytes
    rather than of a re-rendering of the parsed object.
    """
    manifest_module, shard_module = _shard_stage()
    kwargs: dict[str, Any] = {}
    if target_bytes is not None:
        kwargs["target_bytes"] = target_bytes
    # Resolve the manifest to a Manifest object here (raising ManifestError,
    # which the shard command wraps as a ClickException) BEFORE any file is
    # written: shard_manifest takes the parsed object, not a path, and
    # validates the whole plan before writing, so a bad manifest fails with
    # nothing on disk.
    manifest = manifest_module.load_manifest(manifest_path)
    reports = shard_module.shard_manifest(
        manifest, out_dir, manifest_path=manifest_path, **kwargs
    )
    shards = [
        {
            "table": report.table,
            "batch": report.batch_id,
            "path": str(report.path),
            "rows": report.rows,
            "rows_deduplicated": report.rows_deduplicated,
            "key_column": report.key_column,
            "hash_min": report.hash_min,
            "hash_max": report.hash_max,
            "sha256": report.sha256,
            "source": list(report.sources),
            "unit_id": report.unit_id,
            "attempt_id": report.attempt_id,
            "slice": report.slice,
            "split": report.split,
        }
        for report in reports
    ]
    run = shard_module.read_run_manifest(out_dir)
    return _envelope(
        "shard",
        locus="anywhere",
        data={
            "manifest": manifest_path,
            "out_dir": out_dir,
            "run_id": run.get("run_id"),
            "unit_id": reports[0].unit_id if reports else None,
            "run_manifest": str(shard_module.run_manifest_path(out_dir)),
            "shards": shards,
            "shard_count": len(shards),
            "skipped": run.get("skipped", []),
            "sources": run.get("sources", []),
        },
        warnings=[],
    )


@clearinghouse_cmd.command(name="shard")
@click.argument("manifest", type=click.Path(exists=True, dir_okay=False))
@click.option(
    "--out",
    "out_dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Bronze output directory (one subdirectory per target table).",
)
@click.option(
    "--target-bytes",
    "target_bytes",
    type=int,
    default=None,
    help="Target uncompressed bytes per shard (default ~512 MiB).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def shard_cmd(
    manifest: str, out_dir: str, target_bytes: Optional[int], as_json: bool
) -> None:
    """Build bronze parquet shards from a manifest under --out. Runs anywhere."""
    try:
        envelope = _build_shard(manifest, out_dir=out_dir, target_bytes=target_bytes)
    except _manifest_error_types() as exc:
        raise click.ClickException(str(exc)) from exc
    _emit(envelope, as_json=as_json)


# ---------------------------------------------------------------------------
# load
# ---------------------------------------------------------------------------


def _build_load(
    cap: Any,
    *,
    shard_dir: str,
    run_id: Optional[str],
    dry_run: bool,
    reconcile: bool,
    coverage_floor: Optional[float] = None,
    transfer_deadline_seconds: Optional[int] = None,
    staged_prefix: Optional[str] = None,
    dataset: Optional[str] = None,
) -> dict[str, Any]:
    """Build the ``load`` envelope: the ledger's outcome for each shard batch.

    STAGED (lw-18): with ``staged_prefix`` the Spark-native route runs
    (:mod:`clearinghouse_staged_ingest`), ``shard_dir`` is the delivery
    directory and ``dataset`` may redirect the target (for example
    ``clearinghouse_links_rehearsal``). Its envelope adds ``rows_written`` --
    the sum of the snapshots' ``added-records`` -- and skips the namespace-wide
    registry orphan check, whose reads are hard-wired to the production
    namespace and would audit a namespace this load did not touch.

    IN-POD ONLY -- but the locus refusal happens in :func:`load_cmd` BEFORE this
    is reached, so a bare :class:`BerdlLoadRefusedError` from deep in a
    transport never surfaces (success criterion (a)). This is thin over
    :meth:`ClearinghouseCapability.ingest_shards`, which owns the dev 1206
    pre-write assertion, the lake-5 schema preflight, the dev 1194 postflight
    check, the fill-only filter, the per-namespace lock and the durable
    execution ledger.

    ``run_id`` names the LOAD EXECUTION, not the shard run: omitted, the
    capability mints a fresh one (and a fresh batch id per batch, with the
    source run's ids kept as provenance); given an existing one, that
    execution resumes.

    ``--dry-run`` is the operator's last gate: ``ingest_shards``' own
    ``dry_run=True`` reads the inventory, runs the pre-write assertion and the
    schema preflight, checks each batch's integrity and reports the rows each
    batch WOULD append after the fill-only filter -- writing nothing at all
    (no ``load()``, no ledger line, no lock). ``--reconcile`` decides a batch
    left ``started`` by the exact count of rows carrying its
    ``ingest_batch_id``.

    THE NAMESPACE-WIDE REGISTRY ORPHAN CHECK RUNS AT THE END, always. It is
    :meth:`ClearinghouseCapability.parameter_set_orphans` -- the same callable
    ``verify`` and ``health`` use, not a second set of rules -- and its
    findings make this command exit non-zero
    (:func:`_exit_on_integrity_failure`, after the envelope is emitted) while
    the per-batch results above are left exactly as the ingest reported them.
    An orphan another writer left is a real failure of the namespace and must
    not be exited zero over; it is also not a reason to un-mark a batch this
    load proved landed.
    """
    if staged_prefix is not None:
        staged_kwargs: dict[str, Any] = {"staged_prefix": staged_prefix}
        if dataset is not None:
            staged_kwargs["dataset"] = dataset
        result = cap.ingest_shards(
            shard_dir,
            run_id=run_id,
            dry_run=dry_run,
            reconcile=reconcile,
            coverage_floor=coverage_floor,
            transfer_deadline_seconds=transfer_deadline_seconds,
            **staged_kwargs,
        )
    else:
        result = cap.ingest_shards(
            shard_dir,
            run_id=run_id,
            dry_run=dry_run,
            reconcile=reconcile,
            coverage_floor=coverage_floor,
            transfer_deadline_seconds=transfer_deadline_seconds,
        )
    warnings: list[str] = []
    # A refused or not-yet-arrived batch is a DEGRADED answer, and the
    # envelope contract says warnings is never empty for one. The exit status
    # follows from the same list (_exit_on_load_failure).
    warnings.extend(_load_failures({"data": result}))
    if dry_run:
        warnings.append(
            "dry-run: no rows were ingested and no ledger line was written; "
            "the reported action for each batch is what a real load WOULD do."
        )
    lock = result.get("lock") or {}
    if lock.get("took_over_from"):
        warnings.append(
            "the namespace ingest lock was held by a process that is gone "
            f"(previous holder: {lock['took_over_from']}); it was taken over "
            "by this run."
        )
    return _envelope(
        "load",
        locus=_locus(cap),
        data={
            "shard_dir": shard_dir,
            "run_id": result.get("run_id", run_id),
            "execution_id": result.get("execution_id"),
            "source_run_id": result.get("source_run_id"),
            "namespace": result.get("namespace"),
            "state_dir": result.get("state_dir"),
            "dry_run": result.get("dry_run", dry_run),
            "reconcile": reconcile,
            "lock": result.get("lock"),
            # ECHOED, because they are DECLARED thresholds: a coverage number
            # with no floor beside it cannot be judged, and a "still syncing"
            # with no deadline beside it cannot be waited on.
            "coverage_floor": result.get("coverage_floor"),
            "transfer_deadline_seconds": result.get("transfer_deadline_seconds"),
            "tables": result.get("tables", []),
            **(
                {
                    "mode": "staged",
                    "staged_prefix": result.get("staged_prefix"),
                    "rows_written": result.get("rows_written"),
                    "parameter_set_integrity": None,
                }
                if staged_prefix is not None
                else {"parameter_set_integrity": cap.parameter_set_orphans()}
            ),
        },
        warnings=warnings
        + (
            [
                "staged load: the namespace-wide parameter-set orphan check was "
                "not run (its reads are hard-wired to the production namespace)."
            ]
            if staged_prefix is not None
            else []
        ),
    )


@clearinghouse_cmd.command(name="load")
@click.argument("shard_dir", type=click.Path(exists=True, file_okay=False))
@click.option(
    "--run-id",
    "run_id",
    default=None,
    help="LOAD EXECUTION id to resume (default: mint a new execution). This "
    "names the execution, not the shard run -- one shard run can be loaded "
    "more than once (scratch, then production) and each load is proven by "
    "its own per-batch counts.",
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    default=False,
    help="The operator's last gate: run the pre-write assertion and report the "
    "action each shard would take, but write nothing (genuinely read-only).",
)
@click.option(
    "--reconcile",
    "reconcile",
    is_flag=True,
    default=False,
    help="Resolve an ambiguous 'started' batch against the table's Iceberg "
    "snapshot history instead of refusing.",
)
@click.option(
    "--coverage-floor",
    "coverage_floor",
    type=float,
    default=None,
    help="The DECLARED floor for the share of a result batch's distinct join "
    "keys that must resolve against <type>_entity (default 1.0 -- a result "
    "row whose entity_hash names no entity is an orphan). Lower it for a "
    "deliberately partial load; it can never waive a non-empty batch that "
    "resolves ZERO keys, which is a wrong join key.",
)
@click.option(
    "--transfer-deadline-hours",
    "transfer_deadline_hours",
    type=float,
    default=None,
    help="How long after run.json's mtime a missing or mismatched batch is "
    "still ARRIVING rather than a failed delivery (default 6). run.json "
    "existing is not proof that the batches arrived.",
)
@click.option(
    "--staged-prefix",
    "staged_prefix",
    default=None,
    help="SPARK-NATIVE route (lw-18): the s3a:// prefix the delivery's "
    "<table>/<batch_id>.parquet files were staged under. SHARD_DIR is then the "
    "delivery directory (delivery.json, vault-shard.json); the Parquet is read "
    "by the executors and rows written are reported from the Iceberg snapshot "
    "summary.",
)
@click.option(
    "--dataset",
    "dataset",
    default=None,
    help="Target dataset (namespace) for a --staged-prefix load, e.g. "
    "clearinghouse_links_rehearsal. Default: the production clearinghouse. "
    "Refused without --staged-prefix.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def load_cmd(
    shard_dir: str,
    run_id: Optional[str],
    dry_run: bool,
    reconcile: bool,
    coverage_floor: Optional[float],
    transfer_deadline_hours: Optional[float],
    staged_prefix: Optional[str],
    dataset: Optional[str],
    as_json: bool,
) -> None:
    """Ingest a published shard run (IN-POD ONLY), fill-only and resumably.

    SHARD_DIR is a LOCAL directory on this pod holding the ``run.json`` a
    completed ``kbu clearinghouse shard`` run published, plus the batch files
    it names. The batches are read here by the driver and appended as
    DataFrames -- Spark executors cannot read the pod's local disk.

    Every batch is filtered against the keys the target already holds before
    it is appended, so re-running this command is cheap and changes nothing;
    a batch with no surviving rows is committed without a write at all.

    THAT IS ALSO WHY THE PRE-COMMIT ASSERTIONS EXIST. "No surviving rows"
    is right for a re-run and wrong for a wrong join key, and the two are
    otherwise the same envelope and the same exit status. Before any batch is
    committed, and REPORTING A COUNT FOR EACH, this asserts on the INPUTS:
    the expected input is non-empty, every join key is non-null, each target
    slot is claimed by at most one source row, and the share of source keys
    that resolve against the target's identity table is at or above
    --coverage-floor. A non-empty batch resolving ZERO keys exits non-zero
    whatever the floor says.

    It also checks that the batches ARRIVED: run.json existing is not proof,
    because a sync client does not guarantee the producer's write order. A
    batch whose bytes are missing or do not match its published sha256 is
    retried as still-syncing (with progress persisted, so a re-run resumes)
    until --transfer-deadline-hours, after which it is reported as a FAILED
    DELIVERY naming the batch and the expected versus observed digest.

    Runs in the FOREGROUND to completion and is expected to be killed by a pod
    restart. It is NOT a daemon; resumability comes from the ledger under
    $KBU_CLEARINGHOUSE_STATE_DIR -- re-run with --run-id <execution id>, and
    add --reconcile to decide a batch the kill left mid-append.
    """
    cap = _capability()
    # The locus refusal must be EARLY and must name the locus as the reason: a
    # user who just ran `stats` off their laptop will run `load` next, and a
    # bare BerdlLoadRefusedError from deep in a transport is not an adequate
    # answer. This resolves the locus at THIS boundary, before ingest_shards
    # touches any namespace, ledger, or transport.
    if dataset is not None and staged_prefix is None:
        raise click.UsageError(
            "--dataset is only accepted with --staged-prefix: the driver-side "
            "route's fill-only reads are hard-wired to the production namespace, "
            "so redirecting only its writes would fill-only against the wrong table."
        )
    _require_in_pod_or_refuse(cap, "load")
    envelope = _build_load(
        cap,
        shard_dir=shard_dir,
        run_id=run_id,
        dry_run=dry_run,
        reconcile=reconcile,
        coverage_floor=coverage_floor,
        transfer_deadline_seconds=(
            None
            if transfer_deadline_hours is None
            else int(transfer_deadline_hours * 3600)
        ),
        staged_prefix=staged_prefix,
        dataset=dataset,
    )
    _emit(envelope, as_json=as_json)
    # The namespace-wide orphan check's findings are a FAILURE, so the exit
    # code says so -- after the envelope is emitted, so the operator sees what
    # is broken. The per-batch results in it are untouched.
    _exit_on_integrity_failure(envelope)
    # So is a batch the pre-commit assertions refused, and so is one whose
    # bytes have not arrived. A load that joined nothing used to exit zero.
    _exit_on_load_failure(envelope)


# ---------------------------------------------------------------------------
# verify
# ---------------------------------------------------------------------------


def _build_verify(
    cap: Any, *, shard_dir: str, run_id: str, unit: Optional[str] = None
) -> dict[str, Any]:
    """Build the ``verify`` envelope: a completed run re-checked against its ledger.

    IN-POD ONLY (the refusal is in :func:`verify_cmd`, before this). Thin over
    :meth:`ClearinghouseCapability.verify_run`, which reads the run ledger and
    confirms every ingested table's live ``COUNT(*)`` is at least the ledger's
    recorded rows and that every recorded snapshot still exists. A LEDGER
    discrepancy is REPORTED in ``warnings`` (and the per-table ``ok`` flag),
    not raised -- the whole point of verify is to tell the operator what a load
    reported FAILED on a null postflight actually did, so it must answer rather
    than fail.

    ``verify_run`` also runs the parameter-set registry integrity check and
    folds its findings into its ``discrepancies``. Those findings are
    FAILURES, so they are reported differently from the ledger ones: the full
    report travels in ``data.parameter_set_integrity``, the findings are
    EXCLUDED from ``warnings`` (a warning is for a degraded answer, and this
    answer is not degraded -- the data is wrong), and ``verify`` exits
    non-zero when any is present. ``data.discrepancies`` keeps the complete
    combined list, exactly as ``verify_run`` returned it, so nothing a
    consumer already reads disappears.

    THE ENVELOPE IS THE RECEIPT, in ``data.receipt``
    (:func:`clearinghouse_ingest.build_receipt`), and it RECONCILES AGAINST
    ITEMS SUBMITTED rather than against rows written: "loaded 19,268" is not a
    complete reconciliation when the plan submitted 19,276, and the eight
    residual items are the interesting number. One item can also carry several
    GO terms, so a ``<type>_result`` row count is not an item count -- the two
    are reported separately and neither stands in for the other. The item half
    comes from the producer's ``PUBLISH.json`` beside the shard directory,
    because an item with no verdict produced no row and is invisible to
    anything downstream of the export; without that file the item fields are
    ``null`` with a note, never a row count in disguise.
    """
    from ...domains.kbase.berdl import clearinghouse_ingest as ci

    kwargs = {} if unit is None else {"unit": unit}
    result = cap.verify_run(shard_dir, run_id=run_id, **kwargs)
    # THE RECEIPT. Derived from the verify result and the producer's own
    # PUBLISH.json, both of which are stable, so re-running verify reproduces
    # the same body -- see clearinghouse_ingest.build_receipt for why that is
    # the requirement and not a nicety.
    receipt = ci.build_receipt(
        result, publish_record=ci.read_publish_record(shard_dir)
    )
    discrepancies = list(result.get("discrepancies", []))
    integrity = result.get("parameter_set_integrity") or {}
    integrity_failures = set(integrity.get("failures", []))
    ledger_discrepancies = [
        line for line in discrepancies if line not in integrity_failures
    ]
    return _envelope(
        "verify",
        locus=_locus(cap),
        data={
            "shard_dir": shard_dir,
            "run_id": result.get("run_id", run_id),
            "namespace": result.get("namespace"),
            "tables": result.get("tables", []),
            "batches": result.get("batches", []),
            "units": result.get("units", []),
            "parameter_set_hashes": result.get("parameter_set_hashes", []),
            "receipt": receipt,
            "discrepancies": discrepancies,
            "parameter_set_integrity": integrity,
        },
        warnings=ledger_discrepancies + list(receipt.get("notes") or []),
    )


@clearinghouse_cmd.command(name="verify")
@click.argument("shard_dir", type=click.Path(exists=True, file_okay=False))
@click.option(
    "--run-id",
    "run_id",
    default=None,
    help="Run id to verify (default: derived from the shard-dir name).",
)
@click.option("--unit", "unit", default=None, help="Verify only this unit.")
@click.option(
    "--receipt",
    "receipt_path",
    default=None,
    type=click.Path(dir_okay=False),
    help="Also write the receipt here (conventionally "
    "<run-dir>/LOADED.json, beside the shard directory). RE-EXPORTABLE: the "
    "receipt is derived from the ledger, the inventory and the target's "
    "snapshot history, so re-running verify reproduces the same body -- a "
    "crash between the Iceberg commit and the receipt write loses the "
    "acknowledgement, not the data, and this is how it is recovered.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def verify_cmd(
    shard_dir: str,
    run_id: Optional[str],
    unit: Optional[str],
    receipt_path: Optional[str],
    as_json: bool,
) -> None:
    """Re-check a completed run's row counts and snapshots against the ledger (IN-POD ONLY).

    The envelope's ``data.receipt`` is the LOAD RECEIPT: items submitted,
    items with a verdict, items unresolved, result rows written, declines by
    reason, the target table's snapshot ids and the parameter_set_hash the
    rows landed under. ``--receipt`` writes it where the producer reads it
    back. Re-running this command reproduces the same receipt.

    WRITING IT IS OPT-IN because this verb otherwise WRITES NOTHING -- no
    load(), no ledger line, no file -- and that guarantee is what makes it
    safe to run against a namespace an operator is unsure about. The
    producer's PUBLISH.json declares the path to pass.
    """
    cap = _capability()
    _require_in_pod_or_refuse(cap, "verify")
    resolved_run_id = run_id or _default_run_id(shard_dir)
    envelope = _build_verify(
        cap, shard_dir=shard_dir, run_id=resolved_run_id, unit=unit
    )
    if receipt_path is not None:
        from ...domains.kbase.berdl import clearinghouse_ingest as ci

        written = ci.write_receipt(receipt_path, envelope["data"]["receipt"])
        envelope["data"]["receipt_file"] = str(written)
    _emit(envelope, as_json=as_json)
    _exit_on_integrity_failure(envelope)


# ---------------------------------------------------------------------------
# load-kbdl-genomes
# ---------------------------------------------------------------------------


def _read_object_ids(object_ids: tuple[str, ...], from_file: Optional[str]) -> list[str]:
    """``--object-id`` values plus one id per non-blank, non-``#`` line of ``--from-file``."""
    ids = [value.strip() for value in object_ids if value.strip()]
    if from_file:
        with open(from_file, encoding="utf-8") as fh:
            for line in fh:
                stripped = line.split("#", 1)[0].strip()
                if stripped:
                    ids.append(stripped)
    return ids


@clearinghouse_cmd.command(name="load-kbdl-genomes")
@click.option("--object-id", "object_ids", multiple=True, help="A KBDL Genome object id (repeatable).")
@click.option(
    "--from-file", "from_file", type=click.Path(exists=True, dir_okay=False), default=None,
    help="A text file with one genome object id per line ('#' starts a comment).",
)
@click.option(
    "--external-ids", "external_ids_file", type=click.Path(exists=True, dir_okay=False), default=None,
    help="JSON {genome_object_id: {ncbi_assembly, fitness_org, img_taxon, fasta_object_id, "
    "taxon_id, gene_call_tool}}; the first production run's map comes from "
    "kbutillib.domains.kbase.berdl.clearinghouse_genome_inputs.build_external_ids.",
)
@click.option(
    "--term-map", "term_map", type=click.Path(exists=True, dir_okay=False), default=None,
    help="W1's persisted term -> function-text TSV (default: $KBU_CLEARINGHOUSE_TERM_FUNCTION_MAP).",
)
@click.option("--namespace", default=f"{TENANT}.{NAMESPACE}", show_default=True, help="Write target '<tenant>.<dataset>'.")
@click.option(
    "--object-dir", "object_dir", type=click.Path(file_okay=False), default=None,
    help="Directory of <object_id>.json genome objects (default ~/.kbdl/genome-objects).",
)
@click.option(
    "--fetch-missing", "fetch_missing", is_flag=True, default=False,
    help="Download a missing genome object from KBDL (read-only; works only where KBDL answers).",
)
@click.option(
    "--archive-dir", "archive_dirs", multiple=True, type=click.Path(file_okay=False),
    help="Annotation-result archive directory (repeatable; default: ~/.kbdl/job-results/KBDLGenomeAnnotation "
    "and its Dropbox mirror).",
)
@click.option(
    "--annotation-file", "annotation_files", multiple=True, type=click.Path(),
    help="An extra annotation result file or directory (repeatable).",
)
@click.option(
    "--index-cache", "index_cache", type=click.Path(dir_okay=False), default=None,
    help="Cache the prefix -> result-file index here.",
)
@click.option("--live-fallback", "live_fallback", is_flag=True, default=False,
              help="For a genome with nothing archived, fetch the ledger-named jobs live from KBDL.")
@click.option(
    "--dry-run", "dry_run", is_flag=True, default=False,
    help="Build and validate every row and report the counts; touch no lake (works off-pod).",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def load_kbdl_genomes_cmd(
    object_ids: tuple[str, ...],
    from_file: Optional[str],
    external_ids_file: Optional[str],
    term_map: Optional[str],
    namespace: str,
    object_dir: Optional[str],
    fetch_missing: bool,
    archive_dirs: tuple[str, ...],
    annotation_files: tuple[str, ...],
    index_cache: Optional[str],
    live_fallback: bool,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Load KBDL Genome objects and their annotation results (IN-POD, fill-only).

    Turns each genome object (CanonicalGenome JSON) and its KBDLGenomeAnnotation
    results into genome / gene / protein / function entities, genome aliases and
    gene_x_genome / gene_x_protein / protein_x_function links under the
    measured KBDL annotator methods. Annotation results are found in the sweeper
    archive by gene-id prefix. Idempotent: a re-run writes zero rows. Safe to run
    beside other waves (one batch per genome under the namespace writer lock).

    A real run is IN-POD ONLY and is refused off-pod before anything is read
    for writing; --dry-run builds every row and reports the counts anywhere.
    Exits non-zero when any genome could not be loaded.
    """
    from ...domains.kbase.berdl.clearinghouse_genome_loader import load_kbdl_genomes

    ids = _read_object_ids(object_ids, from_file)
    if not ids:
        raise click.UsageError("give at least one --object-id or a --from-file")
    external_ids = None
    if external_ids_file:
        with open(external_ids_file, encoding="utf-8") as fh:
            external_ids = json.load(fh)
    cap = None
    locus = "n/a (dry run)"
    if not dry_run:
        cap = _capability()
        _require_in_pod_or_refuse(cap, "load-kbdl-genomes")
        locus = _locus(cap)
    try:
        report = load_kbdl_genomes(
            ids,
            namespace=namespace,
            external_ids=external_ids,
            dry_run=dry_run,
            term_function_map=term_map,
            object_dir=object_dir,
            fetch_missing=fetch_missing,
            archive_dirs=list(archive_dirs) or None,
            extra_annotation_files=list(annotation_files),
            index_cache_path=index_cache,
            live_fallback=live_fallback,
            capability=cap,
        )
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc
    data = report.to_dict()
    warnings = [f"{oid}: {why}" for oid, why in sorted(report.failed.items())]
    for genome in report.genomes:
        warnings.extend(f"{genome.genome_object_id[:12]}: {note}" for note in genome.notes)
    envelope = _envelope("load-kbdl-genomes", locus=locus, data=data, warnings=warnings)
    _emit(envelope, as_json=as_json)
    if report.failed:
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# vault-shard (lw-17)
# ---------------------------------------------------------------------------


@clearinghouse_cmd.command(name="vault-shard")
@click.option("--prefix", required=True, help="Two-hex hash prefix of the shard, '00'..'ff'.")
@click.option(
    "--term-map", "term_map", type=click.Path(exists=True, dir_okay=False), required=True,
    help="W1's persisted term -> function-text TSV (KO, COG, EC, GO by-definition texts).",
)
@click.option(
    "--out", "out_dir", type=click.Path(file_okay=False), required=True,
    help="Output directory for the shard's delivery (must be empty or absent).",
)
@click.option(
    "--vault-root", "vault_root", type=click.Path(file_okay=False), default=None,
    help="The FuncFinder vault root (default: Filipe Liu's annotation_quality vault on poplar).",
)
@click.option(
    "--observed-at", "observed_at", default=None,
    help="ISO-8601 'Z' timestamp every row carries (default: now). Pass the SAME value for all 256 "
    "shards of a run; a rerun with the same value is byte-identical.",
)
@click.option(
    "--max-quarantined", "max_quarantined", type=click.IntRange(min=0), default=None,
    help="Proteins whose sequence does not hash to their key are left out and listed in "
    "vault-shard.json; more than this many refuses the shard (default: 10; 0 refuses on the first).",
)
@click.option("--batch-proteins", "batch_proteins", type=click.IntRange(min=1), default=None, hidden=True)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def vault_shard_cmd(
    prefix: str,
    term_map: str,
    out_dir: str,
    vault_root: Optional[str],
    observed_at: Optional[str],
    max_quarantined: Optional[int],
    batch_proteins: Optional[int],
    as_json: bool,
) -> None:
    """Transform ONE hash-prefix shard of the FuncFinder vault into a delivery (W3a stage 1).

    Runs on poplar, reads the vault's Parquet stacks with pyarrow and writes the
    shard's protein, alias, function and protein_x_function rows, already hashed
    and sorted by their fill-only keys, in the lw-1 delivery format. Touches no
    lake, no network. A protein whose sequence does not hash to its key is left
    out, with its aliases and links, and listed in vault-shard.json; more than
    --max-quarantined of them refuses the shard. Exits non-zero on any refusal.
    """
    from ...domains.kbase.berdl import clearinghouse_vault_delivery as vd

    kwargs: dict[str, Any] = {}
    if batch_proteins is not None:
        kwargs["batch_proteins"] = batch_proteins
    if max_quarantined is not None:
        kwargs["max_quarantined"] = max_quarantined
    try:
        report = vd.transform_vault_shard(
            vault_root or vd.DEFAULT_VAULT_ROOT,
            prefix,
            term_map,
            out_dir,
            observed_at=observed_at or _now_iso(),
            **kwargs,
        )
    except vd.VaultShardError as exc:
        raise click.ClickException(str(exc)) from exc
    warnings = [
        f"quarantined protein {q['hash']} ({q['reason']}): its sequence hashes to {q['sequence_sha256']}"
        for q in report["quarantined_proteins"]
    ]
    envelope = _envelope("vault-shard", locus="n/a (reads the vault, writes a delivery)", data=report, warnings=warnings)
    _emit(envelope, as_json=as_json)


# ===========================================================================
# ``kbu clearinghouse backfill`` -- the one-command fill path
# ===========================================================================
#
# WHY THIS IS A SUBGROUP AND NOT FIVE MORE VERBS. `shard` and `load` are the
# two halves of the pipeline, addressed one invocation at a time. `backfill`
# DRIVES them over a whole source: it decides the units of work, runs the two
# halves per unit, verifies each one, and keeps the record of which finished.
# The verbs below are that driver's surface, and they emit the SAME envelope
# as everything else in this module (`backfill-run`, `backfill-status`, ... as
# the `verb`), so a dashboard reading `kbu clearinghouse` output needs no new
# parser.
#
# EVERY POLICY DECISION LIVES IN clearinghouse_backfill, NOT HERE. What a unit
# is, what `--limit` means for each adapter kind, when a unit is `done` versus
# `partial` versus `incomplete`, what `--resume` may and may not change --
# those are in the module, tested without click. These functions parse options,
# refuse off-pod, build the envelope and set the exit code.


def _backfill_module() -> Any:
    """Lazy-import the backfill driver (pure; no pod, no credentials).

    Imported inside the function for the same reason as :func:`_shard_stage`:
    ``kbu --help`` must not pull pyarrow or the manifest parser.
    """
    from ...domains.kbase.berdl import clearinghouse_backfill as backfill_module

    return backfill_module


def _backfill_error_types() -> tuple[type[BaseException], ...]:
    """The planning/driving errors the backfill verbs turn into clean exits.

    A :class:`~clearinghouse_backfill.BackfillError` (a conflicting
    ``--resume``, an unknown preset, a ``--slice`` against a non-mongo
    manifest), a :class:`~clearinghouse_manifest.ManifestError` (an
    unresolved ``${VAR}``) and a
    :class:`~clearinghouse_shard.ManifestSourceError` are all OPERATOR errors
    with a message that already names the problem, so they become a non-zero
    ``ClickException`` rather than a traceback.

    ``ManifestSourceError`` is the ADAPTER REFUSING its own read, and the
    ``kbdl_hash`` adapter is why it is listed: a hash job that failed, an
    archive that lost visibility, and a KBDL whose standardizer version does
    not match this pod's are each a terminal cause the run must stop on, and
    each already carries a message that names the archive and what to do. A
    traceback would bury all three.
    """
    try:
        from ...domains.kbase.berdl.clearinghouse_backfill import BackfillError
        from ...domains.kbase.berdl.clearinghouse_manifest import ManifestError
        from ...domains.kbase.berdl.clearinghouse_shard import ManifestSourceError

        return (BackfillError, ManifestError, ManifestSourceError)
    except Exception:  # pragma: no cover - defensive: keep the CLI importable
        return (ValueError,)


def _resolve_backfill_target(
    spec: str, *, slice_spec: Optional[str], limit: Optional[int]
) -> tuple[Any, Any, Any, Any, Optional[str]]:
    """Resolve a preset-or-path to ``(module, manifest, path, plan, preset)``.

    Loading the manifest EXPANDS its placeholders (see
    :func:`clearinghouse_manifest.load_manifest`), so everything downstream --
    the unit plan, the digest recorded in the run's identity, the adapters --
    sees one resolved manifest. An unresolved ``${VAR}`` therefore fails HERE,
    before a run id is minted or a directory is created.
    """
    backfill = _backfill_module()
    manifest_module, _shard_module = _shard_stage()
    manifest_path, preset = backfill.resolve_manifest_path(spec)
    manifest = manifest_module.load_manifest(manifest_path)
    plan = backfill.plan_units(manifest, slice_spec=slice_spec, limit=limit)
    return backfill, manifest, manifest_path, plan, preset


def _backfill_plan_data(
    *,
    plan: Any,
    run_id: str,
    out: Any,
    preset: Optional[str],
    manifest_path: Any,
    tenant: str,
    dataset: str,
    limit: Optional[int],
    resume: bool,
) -> dict[str, Any]:
    """The fields every ``run``/``shard`` envelope carries about the plan."""
    return {
        "preset": preset,
        "manifest": str(manifest_path),
        "run_id": run_id,
        "out": str(out),
        "tenant": tenant,
        "dataset": dataset,
        "unit_kind": plan.kind,
        "unit_count": len(plan.units),
        "slice": plan.slice_spec,
        "slice_key_range": list(plan.key_range),
        "limit": limit,
        "resume": resume,
        "units_dropped_by_limit": plan.units_dropped_by_limit,
    }


@clearinghouse_cmd.group(name="backfill")
def backfill_cmd() -> None:
    """Fill the clearinghouse from a source, one unit of work at a time.

    ``run`` is the one-command path: it shards a unit onto this pod's local
    disk, ingests it fill-only, VERIFIES it, and only then records the unit
    done -- so a run killed mid-unit resumes that unit once and loses nothing
    else. ``shard`` and ``load`` are the two halves on their own, and
    ``status`` merges the state file, each unit's inventory and each unit's
    ledger into one answer.
    """


# ---------------------------------------------------------------------------
# backfill list
# ---------------------------------------------------------------------------


def _build_backfill_list() -> dict[str, Any]:
    """Build the ``backfill-list`` envelope: every shipped preset.

    Runs ANYWHERE and needs nothing: no pod, no credentials, and not even the
    environment a RUN of a preset would need. A preset whose placeholders
    cannot be resolved here is still listed, with its ``needs_env`` and an
    ``error`` string -- because "which variables do I have to export" is
    exactly the question this verb exists to answer, and a verb that failed on
    the unset variable could not answer it.
    """
    backfill = _backfill_module()
    presets = [backfill.describe_preset(preset) for preset in backfill.available_presets()]
    warnings = [
        f"preset {row['name']!r} could not be fully resolved: {row['error']}"
        for row in presets
        if row.get("error")
    ]
    return _envelope(
        "backfill-list",
        locus="anywhere",
        data={"presets": presets, "preset_dir": str(backfill.preset_root())},
        warnings=warnings,
    )


@backfill_cmd.command(name="list")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def backfill_list_cmd(as_json: bool) -> None:
    """List every shipped backfill preset with its adapters, tables and needs."""
    _emit(_build_backfill_list(), as_json=as_json)


# ---------------------------------------------------------------------------
# backfill run
# ---------------------------------------------------------------------------


def _build_backfill_run(
    cap: Any,
    *,
    spec: str,
    slice_spec: Optional[str],
    limit: Optional[int],
    dataset: str,
    resume: bool,
    run_id: Optional[str],
    out_dir: Optional[str],
    retry_failed_archives: bool,
) -> dict[str, Any]:
    """Build the ``backfill-run`` envelope: every unit this invocation drove.

    IN-POD ONLY -- the refusal is in :func:`backfill_run_cmd`, BEFORE this, so
    nothing is planned, no run id is minted and no directory is created off
    pod.

    THE ORDER PER UNIT IS shard -> ingest -> verify -> record, and the record
    is written last. See :func:`clearinghouse_backfill.run_backfill`.

    THE NAMESPACE-WIDE REGISTRY ORPHAN CHECK RUNS AT THE END, always, and is
    the same :meth:`ClearinghouseCapability.parameter_set_orphans` that
    ``load``, ``verify`` and ``health`` use -- not a second set of rules. Its
    findings are reported IN FULL and make this command exit non-zero
    (:func:`_exit_on_integrity_failure`), and they do NOT un-mark a unit this
    run verified: an orphan is a property of the namespace, possibly left by
    another writer, and retracting proof that this run's rows landed would be
    a lie told to make a different problem look tidier.
    """
    backfill, manifest, manifest_path, plan, preset = _resolve_backfill_target(
        spec, slice_spec=slice_spec, limit=limit
    )
    resolved_run_id = run_id or _new_backfill_run_id()
    out = backfill.resolve_out(out_dir, resolved_run_id)
    if resume:
        # --resume ADOPTS the state file's run id, which is what makes
        # `--resume --out DIR` work without the operator remembering the id.
        adopted = backfill.find_run_for_out(out) if run_id is None else run_id
        if adopted is None:
            raise backfill.BackfillError(
                f"backfill run --resume found no run to resume at {out}: "
                f"neither a {backfill.BACKFILL_STATE_FILE} there nor a "
                "registration naming that out path. Pass --run-id <id> (its "
                "default --out is ~/clearinghouse-shards/<id>/), or drop "
                "--resume to start a new run."
            )
        resolved_run_id = adopted
        out = backfill.resolve_out(out_dir, resolved_run_id)

    # FREEZE THE UNIT LIST BEFORE ANYTHING IS SUBMITTED. For an adapter-unit
    # plan (the genome archives) the unit set was DISCOVERED from a live
    # service; this persists it in the run's state file on the first
    # invocation and drives the persisted list on every later one, so a
    # --resume cannot pick up an archive uploaded since or renumber its
    # --limit window. Inert for slice and single plans.
    plan = backfill.freeze_adapter_units(
        out, run_id=resolved_run_id, plan=plan, limit=limit
    )
    registration = backfill.register_run(
        run_id=resolved_run_id,
        out=out,
        tenant=TENANT,
        dataset=dataset,
        manifest=manifest,
        manifest_path=manifest_path,
        slice_spec=plan.slice_spec,
        limit=limit,
        preset=preset,
        unit_kind=plan.kind,
        resume=resume,
    )
    out.mkdir(parents=True, exist_ok=True)
    backfill.record_planned_units(out, run_id=resolved_run_id, units=plan.units)

    result = backfill.run_backfill(
        cap,
        manifest=manifest,
        manifest_path=manifest_path,
        plan=plan,
        out=out,
        run_id=resolved_run_id,
        limit=limit,
        resume=resume,
        tenant=TENANT,
        dataset=dataset,
        retry_failed_archives=retry_failed_archives,
    )
    units = result["units"]
    incomplete = backfill.exit_states(units)
    warnings: list[str] = []
    partial = [u["unit"] for u in units if u["state"] == backfill.UNIT_PARTIAL]
    if partial:
        warnings.append(
            f"{len(partial)} unit(s) are PARTIAL, not done, because --limit "
            f"stopped them ({partial[:5]}{', ...' if len(partial) > 5 else ''}). "
            "The rows that landed are correct and stay; a later run without "
            "--limit processes these units again and fill-only discards what "
            "is already there."
        )
    if plan.vanished_units:
        warnings.append(
            f"{len(plan.vanished_units)} FROZEN unit(s) are no longer reported "
            f"by the source ({list(plan.vanished_units[:5])}"
            f"{', ...' if len(plan.vanished_units) > 5 else ''}). The unit list "
            "was frozen when this run was created, so these were part of the "
            "corpus this run claims to cover; each is still attempted and its "
            "adapter refuses with the cause, which leaves the unit incomplete "
            "and exits non-zero rather than shrinking the run to fit the loss."
        )
    if plan.units_dropped_by_limit:
        warnings.append(
            f"--limit {limit} capped the UNIT COUNT for this adapter: "
            f"{plan.units_dropped_by_limit} unit(s) of the frozen sorted list "
            "were not attempted at all."
        )
    data = _backfill_plan_data(
        plan=plan,
        run_id=resolved_run_id,
        out=out,
        preset=preset,
        manifest_path=manifest_path,
        tenant=TENANT,
        dataset=dataset,
        limit=limit,
        resume=resume,
    )
    data.update(
        {
            "retry_failed_archives": retry_failed_archives,
            "registration": registration,
            "units": units,
            "incomplete_units": incomplete,
            "state_file": str(backfill.state_path(out)),
            "parameter_set_integrity": cap.parameter_set_orphans(),
        }
    )
    return _envelope("backfill-run", locus=_locus(cap), data=data, warnings=warnings)


def _new_backfill_run_id() -> str:
    """Mint a backfill run id from the sharder's ONE ULID minter."""
    from ...domains.kbase.berdl.clearinghouse_shard import new_ulid

    return new_ulid()


def _exit_on_incomplete_units(envelope: dict[str, Any]) -> None:
    """Exit non-zero when any unit is ``incomplete``. Called AFTER :func:`_emit`.

    An ``incomplete`` unit is a RETRYABLE FAILURE that nobody asked for, and
    it exits non-zero even when every batch that was emitted verified --
    "the rows I wrote are correct" is not "the unit is finished". ``partial``
    (a ``--limit`` stop) deliberately does NOT exit non-zero: it is the
    outcome the operator asked for, and failing on it would train them to
    ignore the exit code of the sampling runs they do most often.
    """
    if envelope.get("data", {}).get("incomplete_units"):
        raise SystemExit(1)


_SLICE_HELP = (
    "Restrict a mongo backfill to a two-lowercase-hex-digit key prefix ('00') "
    "or an inclusive range of them ('00-0f'). Each prefix is ONE UNIT of "
    "work, mapped to the adapter's half-open [AA, next(BB)) range via its "
    "min_key/max_key locator keys (max_key omitted for 'ff', which has no "
    "successor). Omitted, all 256 prefixes run as units. REFUSED for any "
    "other adapter -- a slice is a range of a mongo sort key."
)

_LIMIT_HELP = (
    "Cap the work per unit. Adapter-defined: records per source per slice for "
    "mongo, records of the frozen ordered selection for the arc store, and the "
    "NUMBER OF UNITS for an adapter whose units are not slices (the first N of "
    "its frozen sorted list). A unit a --limit stopped is recorded PARTIAL, "
    "never done, and is processed again by a later run without --limit."
)


@backfill_cmd.command(name="run")
@click.argument("preset")
@click.option("--slice", "slice_spec", default=None, help=_SLICE_HELP)
@click.option("--limit", "limit", type=int, default=None, help=_LIMIT_HELP)
@click.option(
    "--dataset",
    "dataset",
    default=NAMESPACE,
    show_default=True,
    help="Target dataset. Part of the run's IMMUTABLE identity: a scratch run "
    "and a production run can never share a run id or a ledger, because "
    "--resume refuses a dataset that differs from the registered one.",
)
@click.option(
    "--resume",
    "resume",
    is_flag=True,
    default=False,
    help="Adopt the run recorded at --out (or named by --run-id), skip units "
    "already done, and redo an unfinished one. Reconciles the ledger BEFORE "
    "deleting anything, reuses every published batch, and regenerates only "
    "unpublished files. REFUSES any option that conflicts with the run's "
    "registered identity.",
)
@click.option("--run-id", "run_id", default=None, help="Run id (default: a new ULID).")
@click.option(
    "--out",
    "out_dir",
    type=click.Path(file_okay=False),
    default=None,
    help="Local shard directory (default: ~/clearinghouse-shards/<run_id>/).",
)
@click.option(
    "--retry-failed-archives",
    "retry_failed_archives",
    is_flag=True,
    default=False,
    help="Passed to the kbdl_hash adapter through the run context: submit a "
    "recorded NEW hash-job attempt for archives an earlier run left "
    "incomplete through member errors. Inert for every other adapter.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def backfill_run_cmd(
    preset: str,
    slice_spec: Optional[str],
    limit: Optional[int],
    dataset: str,
    resume: bool,
    run_id: Optional[str],
    out_dir: Optional[str],
    retry_failed_archives: bool,
    as_json: bool,
) -> None:
    """Shard, ingest, verify and record EACH UNIT in turn (IN-POD ONLY).

    PRESET is a shipped preset name (see ``backfill list``) or a path to a
    manifest. Everything runs here, in this process, inside the pod: the pod
    PULLS from the source, shards onto its own local disk under --out, reads
    those files back itself and appends them as DataFrames (Spark executors
    cannot see the pod's local disk), verifies the unit against the ledger,
    and only then records the unit done.

    Runs in the FOREGROUND and is expected to be killed by a pod restart. It
    is not a daemon. Re-run with --resume: units already done are skipped,
    the unit that was in flight is redone exactly once, and every published
    batch is reused rather than regenerated.

    Exits non-zero if any unit is INCOMPLETE, or if the namespace-wide
    parameter-set registry check finds an orphan -- without un-marking any
    unit this run verified.
    """
    cap = _capability()
    # The locus refusal is FIRST, before the preset is resolved, before a run
    # id is minted and before any directory is created: a `backfill run` off a
    # laptop must leave nothing behind at all.
    _require_in_pod_or_refuse(cap, "backfill run")
    try:
        envelope = _build_backfill_run(
            cap,
            spec=preset,
            slice_spec=slice_spec,
            limit=limit,
            dataset=dataset,
            resume=resume,
            run_id=run_id,
            out_dir=out_dir,
            retry_failed_archives=retry_failed_archives,
        )
    except _backfill_error_types() as exc:
        raise click.ClickException(str(exc)) from exc
    _emit(envelope, as_json=as_json)
    # Both checks run, and both after the envelope: an operator needs to see
    # WHAT is wrong, and the exit code then says that something is.
    _exit_on_incomplete_units(envelope)
    _exit_on_integrity_failure(envelope)


# ---------------------------------------------------------------------------
# backfill shard
# ---------------------------------------------------------------------------


def _build_backfill_shard(
    *,
    spec: str,
    out_dir: str,
    slice_spec: Optional[str],
    limit: Optional[int],
    resume: bool,
    run_id: Optional[str],
) -> dict[str, Any]:
    """Build the ``backfill-shard`` envelope: the SHARD half, unit by unit.

    Runs ANYWHERE -- sharding needs CPU and disk, no pod and no credentials --
    which is what makes it useful on its own: a unit can be built on a big
    machine and loaded from the pod later. ``--resume`` NEVER deletes a
    published batch: a unit whose ``run.json`` exists has finished sharding
    and is left untouched, and a unit with no inventory has only unpublished
    (possibly truncated) files, which are what gets cleared.

    No ingest, no verification and therefore NO UNIT STATE: ``backfill-state``
    records a unit only once it has been proven to have landed, which this
    half cannot do. ``status`` on a shard-only directory reports the units as
    planned-not-started, which is the truth.
    """
    backfill, manifest, manifest_path, plan, preset = _resolve_backfill_target(
        spec, slice_spec=slice_spec, limit=limit
    )
    out = Path(out_dir).expanduser()
    resolved_run_id = run_id
    if resume and resolved_run_id is None:
        resolved_run_id = backfill.find_run_for_out(out)
    if resolved_run_id is None:
        resolved_run_id = _new_backfill_run_id()
    out.mkdir(parents=True, exist_ok=True)
    # Same freeze as `backfill run` -- see there. Sharding is the half that
    # submits the hash jobs, so the list has to be fixed before it too.
    plan = backfill.freeze_adapter_units(
        out, run_id=resolved_run_id, plan=plan, limit=limit
    )
    backfill.record_planned_units(out, run_id=resolved_run_id, units=plan.units)
    reports = backfill.shard_units(
        manifest=manifest,
        manifest_path=manifest_path,
        plan=plan,
        out=out,
        run_id=resolved_run_id,
        limit=limit,
        resume=resume,
        tenant=TENANT,
        dataset=NAMESPACE,
    )
    data = _backfill_plan_data(
        plan=plan,
        run_id=resolved_run_id,
        out=out,
        preset=preset,
        manifest_path=manifest_path,
        tenant=TENANT,
        dataset=NAMESPACE,
        limit=limit,
        resume=resume,
    )
    data["units"] = reports
    return _envelope(
        "backfill-shard",
        locus="anywhere",
        data=data,
        warnings=[
            "backfill shard writes shards only -- nothing was ingested and no "
            "unit was recorded done. A unit is recorded only once its rows are "
            "proven to have landed, which this half cannot do; run "
            "`backfill run --resume` or `backfill load` from the pod."
        ],
    )


@backfill_cmd.command(name="shard")
@click.argument("preset")
@click.option(
    "--out",
    "out_dir",
    required=True,
    type=click.Path(file_okay=False),
    help="Shard directory root; one subdirectory per unit under <out>/units/.",
)
@click.option("--slice", "slice_spec", default=None, help=_SLICE_HELP)
@click.option("--limit", "limit", type=int, default=None, help=_LIMIT_HELP)
@click.option(
    "--resume",
    "resume",
    is_flag=True,
    default=False,
    help="Reuse every unit that already published a run.json and clear only "
    "unpublished files from the rest. Never deletes a published batch.",
)
@click.option("--run-id", "run_id", default=None, help="Run id (default: a new ULID).")
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def backfill_shard_cmd(
    preset: str,
    out_dir: str,
    slice_spec: Optional[str],
    limit: Optional[int],
    resume: bool,
    run_id: Optional[str],
    as_json: bool,
) -> None:
    """Build every planned unit's shards under --out. Runs anywhere."""
    try:
        envelope = _build_backfill_shard(
            spec=preset,
            out_dir=out_dir,
            slice_spec=slice_spec,
            limit=limit,
            resume=resume,
            run_id=run_id,
        )
    except (*_backfill_error_types(), *_manifest_error_types()) as exc:
        raise click.ClickException(str(exc)) from exc
    _emit(envelope, as_json=as_json)


# ---------------------------------------------------------------------------
# backfill load
# ---------------------------------------------------------------------------


def _build_backfill_load(
    cap: Any,
    *,
    shard_dir: str,
    run_id: Optional[str],
    dataset: str,
    dry_run: bool,
    reconcile: bool,
    unit: Optional[str],
) -> dict[str, Any]:
    """Build the ``backfill-load`` envelope: the INGEST half of a shard run.

    IN-POD ONLY (the refusal is in :func:`backfill_load_cmd`, before this).
    Thin over :meth:`ClearinghouseCapability.ingest_shards` plus, when
    anything was written, its UNIT VERIFICATION -- which now includes the
    per-unit registry check: a unit completes only when every one of its
    batches is proven AND every ``parameter_set_hash`` its result batches
    carry is present in the target's registry.

    ``--run-id`` names the LOAD EXECUTION, not the shard run. Loading another
    run's shards is therefore A NEW LOAD: the capability mints a fresh
    execution, rewrites each row's ``ingest_batch_id`` to its own, and keeps
    the shard batch ids as provenance -- so the SAME shard directory can be
    loaded into scratch, checked, and promoted to production, with each load
    provable by its own per-batch counts and the mapping between them
    recorded. ``data.id_mapping`` is that mapping.

    ``--unit`` restricts both the ingest and the verification to one unit.
    Note that the ingest still walks the whole inventory in order, so a unit
    loaded out of order is REFUSED rather than loaded: a result batch may
    depend on a registry batch an earlier unit published.

    THE NAMESPACE-WIDE REGISTRY ORPHAN CHECK RUNS AT THE END, always, exactly
    as in ``load``.
    """
    backfill = _backfill_module()
    ingest = cap.ingest_shards(
        shard_dir,
        run_id=run_id,
        dry_run=dry_run,
        reconcile=reconcile,
        tenant=TENANT,
        dataset=dataset,
        unit=unit,
    )
    execution_id = ingest.get("execution_id") or ingest.get("run_id")
    verification: dict[str, Any] = {}
    if not dry_run and execution_id:
        verification = cap.verify_run(shard_dir, run_id=execution_id, unit=unit)
    warnings: list[str] = []
    if dry_run:
        warnings.append(
            "dry-run: no rows were ingested, no ledger line was written and no "
            "verification was run; the reported action for each batch is what "
            "a real load WOULD do."
        )
    lock = ingest.get("lock") or {}
    if lock.get("took_over_from"):
        warnings.append(
            "the namespace ingest lock was held by a process that is gone "
            f"(previous holder: {lock['took_over_from']}); it was taken over "
            "by this run."
        )
    warnings.extend(str(line) for line in verification.get("discrepancies") or [])
    unverified = [
        str(report.get("unit_id"))
        for report in verification.get("units") or []
        if not report.get("ok")
    ]
    return _envelope(
        "backfill-load",
        locus=_locus(cap),
        data={
            "shard_dir": shard_dir,
            "unit": unit,
            "run_id": ingest.get("run_id", run_id),
            "execution_id": execution_id,
            "source_run_id": ingest.get("source_run_id"),
            # THE MAPPING a re-load records: this execution's id against the
            # shard run whose batch ids the rows were sharded with.
            "id_mapping": {
                "shard_run_id": ingest.get("source_run_id"),
                "load_execution_id": execution_id,
            },
            "namespace": ingest.get("namespace"),
            "state_dir": ingest.get("state_dir"),
            "dry_run": ingest.get("dry_run", dry_run),
            "reconcile": reconcile,
            "lock": ingest.get("lock"),
            "tables": ingest.get("tables", []),
            "units": verification.get("units", []),
            "unverified_units": unverified,
            "discrepancies": verification.get("discrepancies", []),
            "parameter_set_integrity": cap.parameter_set_orphans(),
        },
        warnings=warnings,
    )


@backfill_cmd.command(name="load")
@click.argument("shard_dir", type=click.Path(exists=True, file_okay=False))
@click.option(
    "--run-id",
    "run_id",
    default=None,
    help="LOAD EXECUTION id to resume (default: mint a new execution). This "
    "names the execution, not the shard run: loading another run's shards is "
    "a new load that keeps the shard batch ids as provenance and records the "
    "mapping in data.id_mapping.",
)
@click.option(
    "--unit",
    "unit",
    default=None,
    help="Restrict the ingest AND the verification to one unit id. A unit "
    "loaded out of order is refused -- its result batches may depend on a "
    "registry batch an earlier unit published.",
)
@click.option(
    "--dataset", "dataset", default=NAMESPACE, show_default=True, help="Target dataset."
)
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    default=False,
    help="Run the pre-write assertion and report what each batch would do, "
    "writing nothing (genuinely read-only; no verification either).",
)
@click.option(
    "--reconcile",
    "reconcile",
    is_flag=True,
    default=False,
    help="Resolve an ambiguous 'started' batch against the table's Iceberg "
    "snapshot history instead of refusing.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def backfill_load_cmd(
    shard_dir: str,
    run_id: Optional[str],
    unit: Optional[str],
    dataset: str,
    dry_run: bool,
    reconcile: bool,
    as_json: bool,
) -> None:
    """Ingest and VERIFY a backfill shard directory (IN-POD ONLY).

    SHARD_DIR is a local directory holding the run.json a completed shard run
    published, plus the batch files it names -- either <out>/units/<unit>/ from
    a `backfill shard`, or any `kbu clearinghouse shard` output.

    Unlike `kbu clearinghouse load`, this also runs the UNIT VERIFICATION
    (including the per-unit registry check) after the ingest, so the command's
    answer is "did this land and is it provable", not only "what did I
    append". Exits non-zero on an unverified unit or a registry orphan.
    """
    cap = _capability()
    _require_in_pod_or_refuse(cap, "backfill load")
    envelope = _build_backfill_load(
        cap,
        shard_dir=shard_dir,
        run_id=run_id,
        dataset=dataset,
        dry_run=dry_run,
        reconcile=reconcile,
        unit=unit,
    )
    _emit(envelope, as_json=as_json)
    if envelope["data"]["unverified_units"] or envelope["data"]["discrepancies"]:
        raise SystemExit(1)
    _exit_on_integrity_failure(envelope)


# ---------------------------------------------------------------------------
# backfill status
# ---------------------------------------------------------------------------


def _build_backfill_status(
    *, run_id: Optional[str], out_dir: Optional[str]
) -> dict[str, Any]:
    """Build the ``backfill-status`` envelope: three records merged into one.

    Runs ANYWHERE: every input is a local file (the state file, each unit's
    ``run.json``, each unit's ledger), so an operator can read a run's state
    without a pod and without Spark. Nothing is read from the lake here, which
    is why the row counts are the LEDGER's -- what the loads recorded writing.
    ``kbu clearinghouse verify`` is what checks those against the live tables.

    Reports all SIXTEEN tables, iterated from
    :func:`clearinghouse_schema.table_configs`, so the ``parameter_set``
    registry appears beside the fifteen per-type tables rather than being
    dropped by an ``ENTITY_TYPES x KINDS`` loop that cannot see it.
    """
    backfill = _backfill_module()
    if out_dir is None and run_id is None:
        raise backfill.BackfillError(
            "backfill status needs --run-id, or --out to find the run from. "
            "With neither there is nothing to look up: a run's state file "
            "lives under its --out and its registration under its run id."
        )
    out = Path(out_dir).expanduser() if out_dir else backfill.resolve_out(None, run_id)
    resolved_run_id = run_id or backfill.find_run_for_out(out)
    if resolved_run_id is None:
        raise backfill.BackfillError(
            f"backfill status found no run at {out}: neither a "
            f"{backfill.BACKFILL_STATE_FILE} there nor a registration naming "
            "that out path. Pass --run-id, or check the path."
        )
    report = backfill.status_report(run_id=resolved_run_id, out=out)
    warnings: list[str] = []
    totals = report["totals"]
    if totals.get(backfill.UNIT_INCOMPLETE):
        warnings.append(
            f"{totals[backfill.UNIT_INCOMPLETE]} unit(s) are INCOMPLETE -- a "
            "retryable failure remains. Re-run `backfill run --resume`."
        )
    if totals.get(backfill.UNIT_PARTIAL):
        warnings.append(
            f"{totals[backfill.UNIT_PARTIAL]} unit(s) are PARTIAL (--limit "
            "stopped them). A later run without --limit processes them again."
        )
    if report["unexpected_tables"]:
        warnings.append(
            "the ledger records rows for table(s) that are not in the "
            f"clearinghouse schema: {report['unexpected_tables']}. They are "
            "reported separately rather than folded into a total."
        )
    return _envelope(
        "backfill-status", locus="anywhere", data=report, warnings=warnings
    )


@backfill_cmd.command(name="status")
@click.option("--run-id", "run_id", default=None, help="The backfill run id.")
@click.option(
    "--out",
    "out_dir",
    type=click.Path(file_okay=False),
    default=None,
    help="The run's shard directory. Used to FIND the run when --run-id is "
    "omitted, via its state file or the registration that recorded this path.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Emit JSON.")
def backfill_status_cmd(
    run_id: Optional[str], out_dir: Optional[str], as_json: bool
) -> None:
    """Merge the state file, each unit's run.json and each unit's ledger.

    Reports units done / partial / incomplete / pending with their reasons,
    batches and rows ingested per table across all sixteen tables (the
    parameter-set registry included), skips by reason, and any watermark an
    adapter persisted through the run context. Reads only local files, so it
    runs anywhere.
    """
    try:
        envelope = _build_backfill_status(run_id=run_id, out_dir=out_dir)
    except _backfill_error_types() as exc:
        raise click.ClickException(str(exc)) from exc
    _emit(envelope, as_json=as_json)
