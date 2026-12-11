"""Data shared by the explorer's HTML and JSON representations."""

from collections import defaultdict
from dataclasses import asdict
import json

from ..domains.identity import parameter_set_hash, standardizers
from ..domains.kbase.berdl import clearinghouse_schema as schema
from ..domains.kbase.berdl.clearinghouse_derivation import ORDER_COLUMNS, SLOT_KEY_COLUMNS
from ..domains.kbase.berdl.clearinghouse_links import GENE_ID_PATTERN
from ..domains.kbase.berdl.clearinghouse_reader import ScanBudgetExceeded
from . import checks


def entity_rows(reader, kind, table_kind, digest):
    table = schema.table_name(kind, table_kind)
    return reader.table_rows(table, where={"entity_hash": digest}, limit=1).rows


def pages(reader, table, where):
    after = None
    while True:
        page = reader.table_rows(table, where=where, after=after, limit=200)
        yield from page.rows
        after = page.next_cursor
        if after is None:
            return


def current_results(reader, kind, digest):
    latest = {}
    for row in pages(reader, schema.table_name(kind, "result"), {"entity_hash": digest}):
        key = tuple(row[column] for column in SLOT_KEY_COLUMNS)
        rank = tuple((row[column] is not None, row[column]) for column in ORDER_COLUMNS)
        if key not in latest or rank > latest[key][0]:
            latest[key] = rank, row
    return [row for _, row in latest.values()]


def edge_sections(kind):
    for table, (subject, object_) in schema.JOIN_TABLE_ENDPOINTS.items():
        if subject == object_ == kind:
            yield table, "both"
        elif subject == kind:
            yield table, "out"
        elif object_ == kind:
            yield table, "in"


def label_edges(reader, table, rows, directions):
    kinds = schema.JOIN_TABLE_ENDPOINTS[table]
    columns = ("subject_hash", "object_hash")
    hashes = defaultdict(list)
    for column, kind in zip(columns, kinds):
        if column in directions:
            hashes[kind].extend(row[column] for row in rows if row[column])
    labels = {kind: reader.neighbours(kind, values) for kind, values in hashes.items()}
    return [
        {
            **row,
            **{
                f"{column}_label": labels[kind].get(row[column])
                for column, kind in zip(columns, kinds) if column in directions
            },
        }
        for row in rows
    ]


def edge_page(reader, table, digest, direction, after):
    page = reader.edges(table, digest, direction, after=after)
    columns = {"in": ("subject_hash",), "out": ("object_hash",),
               "both": ("subject_hash", "object_hash")}[direction]
    rows = label_edges(reader, table, page.rows, columns)
    return rows, page.next_cursor


def json_object(value):
    try:
        decoded = json.loads(value)
    except (ValueError, TypeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def occurrence_order(row):
    gene_id = row["link_key"] or ""
    metadata = json_object(row["metadata"])
    begin = metadata.get("begin")
    try:
        begin = int(begin)
    except (ValueError, TypeError):
        begin = float("inf")
    key = tuple(row[column] or "" for column in schema.JOIN_KEY_COLUMNS)
    if gene_id.startswith("KBDL:") and GENE_ID_PATTERN.fullmatch(gene_id):
        _, contig, cds = gene_id.split(".")
        return 0, int(contig), int(cds), begin, key
    return 1, metadata.get("contig_hash") or "", begin, key


def chunked(reader, table, column, keys, issues):
    keys = list(dict.fromkeys(key for key in keys if key))
    refused = set()
    for start in range(0, len(keys), 200):
        chunk = keys[start:start + 200]
        try:
            yield from pages(reader, table, {column: chunk})
        except ScanBudgetExceeded as exc:
            issues.append(exc)
            refused.update(chunk)
    return refused


def genome_grid(reader, digest, offset):
    methods = sorted({
        row["partition"]["method_name"]
        for row in reader.partitions(schema.PROTEIN_X_FUNCTION)
        if row.get("partition") and row["partition"].get("method_name")
    })
    rows = []
    issues = []
    table = schema.GENE_X_GENOME
    after = None
    try:
        while len(rows) < 20_000:
            page = reader.edges(table, digest, "in", after=after, limit=500)
            rows.extend(page.rows)
            after = page.next_cursor
            if after is None:
                break
    except ScanBudgetExceeded as exc:
        issues.append(exc)
    capped = len(rows) == 20_000 and after is not None
    occurrences = sorted(rows, key=occurrence_order)[offset:offset + 100]
    encodings = defaultdict(list)
    proteins = []
    read = chunked(reader, schema.GENE_X_PROTEIN, "subject_hash",
                   [row["subject_hash"] for row in occurrences], issues)
    refused_genes = yield_rows(read, lambda row: encodings[
        row["subject_hash"], row["link_key"]
    ].append(row["object_hash"]))
    for row in occurrences:
        proteins.extend(encodings[row["subject_hash"], row["link_key"]])
    protein_content = {}
    refused_lengths = yield_rows(
        chunked(reader, schema.table_name("protein", "content"), "entity_hash", proteins, issues),
        lambda row: protein_content.update({row["entity_hash"]: row["seq_length"]}),
    )
    calls = defaultdict(list)
    functions = []

    def collect(row):
        calls[row["subject_hash"], row["method_name"]].append(row["object_hash"])
        functions.append(row["object_hash"])

    refused_calls = yield_rows(
        chunked(reader, schema.PROTEIN_X_FUNCTION, "subject_hash", proteins, issues), collect
    )
    labels = {}
    refused_labels = yield_rows(
        chunked(reader, schema.table_name("function", "content"), "entity_hash", functions, issues),
        lambda row: labels.update({row["entity_hash"]: row["definition"]}),
    )
    terms = defaultdict(list)
    term_hashes = []

    def collect_term(row):
        terms[row["subject_hash"]].append(row["object_hash"])
        term_hashes.append(row["object_hash"])

    refused_term_links = yield_rows(
        chunked(reader, schema.FUNCTION_X_ONTOLOGY_TERM, "subject_hash", functions, issues),
        collect_term,
    )
    term_ids = {}
    refused_terms = yield_rows(
        chunked(reader, schema.table_name("ontology_term", "content"), "entity_hash",
                term_hashes, issues),
        lambda row: term_ids.update({row["entity_hash"]: row["term_id"]}),
    )

    grid = []
    for row in occurrences:
        gene, gene_id = row["subject_hash"], row["link_key"]
        encoded = list(dict.fromkeys(encodings[gene, gene_id]))
        coordinates = json_object(row["metadata"])
        order = occurrence_order(row)
        cells = {}
        normalized = []
        for method in methods:
            found = list(dict.fromkeys(
                function for protein in encoded for function in calls[protein, method]
            ))
            texts = {labels[function] for function in found if labels.get(function)}
            text_refused = (
                gene in refused_genes or any(p in refused_calls for p in encoded)
                or any(f in refused_labels for f in found)
            )
            refused = (
                text_refused or any(f in refused_term_links for f in found)
                or any(t in refused_terms for f in found for t in terms[f])
            )
            unevaluable = any(not labels.get(f) for f in found) or any(
                not term_ids.get(t) for f in found for t in terms[f]
            )
            status = "refused" if refused else "unevaluable" if unevaluable else "ok" if found else "missing"
            if found and not text_refused and all(labels.get(f) for f in found):
                normalized.append(frozenset(" ".join(text.lower().split()) for text in texts))
            cells[method] = {
                "status": status,
                "texts": [
                    " ".join([labels.get(f) or f, *sorted({
                        term_ids[t] for t in terms[f] if term_ids.get(t)
                    })])
                    for f in found
                ],
            }
        grid.append({
            "gene_hash": gene,
            "gene_id": gene_id,
            "contig": order[1] if order[0] == 0 else coordinates.get("contig_hash"),
            **{name: coordinates.get(name) for name in ("begin", "end", "strand")},
            "proteins": [
                {"hash": p, "length": protein_content.get(p),
                 "status": "refused" if p in refused_lengths else
                 "ok" if protein_content.get(p) is not None else "unevaluable"}
                for p in encoded
            ],
            "encoding_status": "refused" if gene in refused_genes else
            "ok" if encoded else "missing",
            "calls": cells,
            "disagrees": len(set(normalized)) > 1,
        })
    return grid, methods, capped, issues, offset + 100 if offset + 100 < len(rows) else None


def yield_rows(iterator, accept):
    """Consume a partial stream and retain the keys of rejected chunks."""
    while True:
        try:
            row = next(iterator)
        except StopIteration as done:
            return done.value
        accept(row)


def parameter_row(row):
    try:
        digest = parameter_set_hash(json.loads(row["canonical_json"]))
    except (TypeError, ValueError):
        return {**row, "hash_check": "unevaluable"}
    return {**row, "computed_hash": digest,
            "hash_check": "pass" if digest == row["parameter_set_hash"] else "fail"}


def computed_checks(reader, kind, digest):
    identity = next(iter(entity_rows(reader, kind, "entity", digest)), {})
    content = reader.entity(kind, digest) or {}
    hash_result = checks.evaluate_hash(kind, {
        **identity, "preimage": content.get(checks.PREIMAGE.get(kind)),
        "content_version": content.get("standardizer_version"),
    })
    rows = [{"check": "hash", **hash_result}]
    if kind in ("gene", "protein"):
        sequence = content.get("sequence")
        length = content.get("seq_length")
        rows.append({
            "check": "sequence length",
            "status": "unevaluable" if sequence is None or length is None else
            "pass" if len(sequence) == length else "fail",
            "computed_length": len(sequence) if sequence is not None else None,
            "stored_length": length,
        })
    if kind == "gene":
        for edge in pages(reader, schema.GENE_X_PROTEIN, {"subject_hash": digest}):
            protein = reader.entity("protein", edge["object_hash"]) or {}
            result = checks.evaluate_translation({
                **edge, "dna": content.get("sequence"),
                "protein_found": protein.get("entity_hash"),
                "protein_version": protein.get("standardizer_version"),
            })
            rows.append({"check": "translation", "protein_hash": edge["object_hash"], **result})
        if not any(row["check"] == "translation" for row in rows):
            rows.append({"check": "translation", "status": "unevaluable",
                         "reason": "No encoded proteins"})
    return rows


def check_row(state, reader, check_id):
    if check_id == "inventory":
        # Preserve typed access errors from the live catalog read.
        reader.table_names(fresh=True)
    result = state.latest_result(check_id)
    current = state.current_result(check_id, reader) if result or check_id == "inventory" else None
    if result is None and current is None:
        return {"check_id": check_id, "status": "never run", "current": False,
                "cost_class": checks.CHECKS[check_id].cost_class}
    return {**asdict(current or result), "current": current is not None and current.current}
