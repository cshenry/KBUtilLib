"""One-shot, READ-ONLY capture of the live_2026_12 clearinghouse fixture.

Run from the repo root with the repo's src on the path:

    env PYTHONPATH=src python tests/clearinghouse_explorer/fixtures/live_2026_12/capture.py

Only SELECT / SHOW / DESCRIBE statements are issued. Every statement is keyset
paged (never OFFSET) and every call's wall time is recorded.
"""
from __future__ import annotations

import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

from kbutillib.domains.kbase.berdl import BerdlCapability
from kbutillib.domains.kbase.berdl.clearinghouse_schema import (
    ENTITY_TYPES,
    JOIN_KEY_COLUMNS,
    JOIN_TABLES,
    table_configs,
)

HERE = Path(__file__).resolve().parent
NS = "kbaseincubator.clearinghouse"
GENOME = "cd3bc72862c40271cd0797698b5b450e0daf9832208faa31a3e3ab4cde8cd3fb"
N_GENES = 20
PAGE = 1000
CHUNK = 40

cap = BerdlCapability()
LOG: list[dict] = []
METADATA: list[dict] = []


def q(sql: str, label: str, limit: int = PAGE) -> dict:
    s = sql.upper().replace("SHOW CREATE TABLE", "SHOW_CREATE_TABLE")
    assert s.split()[0] in ("SELECT", "SHOW", "DESCRIBE", "SHOW_CREATE_TABLE"), sql
    assert not any(k in s.split() for k in ("INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "OFFSET")), sql
    t = time.time()
    # The off-pod REST layer IGNORES the SQL LIMIT: the row cap is the `limit` argument
    # (default 100), so it must always be passed and must equal the SQL LIMIT.
    for attempt in range(2):
        r = cap.query(sql, limit=limit)
        ok = bool(isinstance(r, dict) and r.get("success"))
        if ok or "503" not in str(r.get("error", "")):
            break
        time.sleep(2 * (attempt + 1))  # transient 503 from the hub: back off and retry
    wall = round(time.time() - t, 3)
    print(f'[{len(LOG)+1}] {wall:7.2f}s ok={ok} {label}', file=sys.stderr, flush=True)
    LOG.append({"label": label, "sql": sql, "wall_s": wall, "success": ok,
                "row_count": r.get("row_count") if isinstance(r, dict) else None})
    if not ok:
        raise RuntimeError(f"query failed [{label}]: {sql}\n{r}")
    return r


def lit(v: str) -> str:
    return "'" + str(v).replace("'", "''") + "'"


def inlist(vals) -> str:
    return "(" + ",".join(lit(v) for v in vals) + ")"


KEYS: dict[str, tuple[str, ...]] = {}
for t in ENTITY_TYPES:
    KEYS[f"{t}_entity"] = ("entity_hash",)
    KEYS[f"{t}_content"] = ("entity_hash",)
    KEYS[f"{t}_result"] = ("entity_hash", "result_type", "source", "parameter_set_hash")
    KEYS[f"{t}_alias"] = ("entity_hash", "alias_source", "alias_id", "observation")
for t in JOIN_TABLES:
    KEYS[t] = tuple(JOIN_KEY_COLUMNS)
KEYS["method"] = ("method_name",)
KEYS["parameter_set"] = ("parameter_set_hash",)


def fetch(table: str, where: str, label: str, limit: int | None = None) -> list[dict]:
    """Keyset-page `table` filtered by `where`; ordered by the table key."""
    keys = KEYS[table]
    kl = ", ".join(keys)
    rows: list[dict] = []
    last = None
    while True:
        cond = where
        if last is not None:
            cond = f"({where}) AND ({kl}) > ({', '.join(lit(x) for x in last)})"
        n = PAGE if limit is None else min(PAGE, limit - len(rows))
        r = q(f"SELECT * FROM {NS}.{table} WHERE {cond} ORDER BY {kl} LIMIT {n}", f"{label} [{table}]", n)
        rows.extend(r["data"])
        if limit is not None and len(rows) >= limit:
            return rows[:limit]
        if len(r["data"]) < n:
            return rows
        last = tuple(r["data"][-1][k] for k in keys)


def fetch_in(table: str, col: str, vals, label: str, extra: str = "TRUE") -> list[dict]:
    vals = sorted(set(vals))
    out: list[dict] = []
    for i in range(0, len(vals), CHUNK):
        out += fetch(table, f"{col} IN {inlist(vals[i:i+CHUNK])} AND {extra}", label)
    return sorted(out, key=lambda r: tuple(str(r[k]) for k in KEYS[table]))


def dump(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=1, sort_keys=True, default=str) + "\n")


def meta(sql: str, label: str, limit: int = PAGE) -> dict:
    t0 = time.time()
    try:
        r = q(sql, label, limit)
        METADATA.append({"sql": sql, "label": label, "wall_s": LOG[-1]["wall_s"], "response": r})
        return r
    except RuntimeError as exc:
        METADATA.append({"sql": sql, "label": label, "wall_s": round(time.time() - t0, 3),
                         "error": str(exc)})
        return {}


def main() -> int:
    t_start = time.time()
    captured_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    commit = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    clean = HERE / "clean"
    raw = HERE / "raw"
    declared = [c["name"] for c in table_configs()]

    # ---- clean/ ----------------------------------------------------------
    ent: dict[str, list] = {}
    ent["genome_entity"] = fetch("genome_entity", f"entity_hash = {lit(GENOME)}", "genome")
    ent["genome_content"] = fetch("genome_content", f"entity_hash = {lit(GENOME)}", "genome")
    ent["genome_alias"] = fetch("genome_alias", f"entity_hash = {lit(GENOME)}", "genome")

    all_gxg = fetch("gene_x_genome", f"object_hash = {lit(GENOME)}", "full occurrence list")
    dump(raw / "gene_x_genome_full.json", all_gxg)
    first = all_gxg[:N_GENES]  # already ordered by the full join key
    ent["gene_x_genome"] = first
    genes = [r["subject_hash"] for r in first]
    ent["gene_entity"] = fetch_in("gene_entity", "entity_hash", genes, "genes")
    ent["gene_content"] = fetch_in("gene_content", "entity_hash", genes, "genes")
    ent["gene_x_protein"] = fetch_in("gene_x_protein", "subject_hash", genes, "genes")
    proteins = {r["object_hash"] for r in ent["gene_x_protein"]}
    ent["protein_entity"] = fetch_in("protein_entity", "entity_hash", proteins, "proteins")
    ent["protein_content"] = fetch_in("protein_content", "entity_hash", proteins, "proteins")
    ent["protein_x_function"] = fetch_in("protein_x_function", "subject_hash", proteins, "proteins")
    funcs = {r["object_hash"] for r in ent["protein_x_function"]}
    ent["function_entity"] = fetch_in("function_entity", "entity_hash", funcs, "functions")
    ent["function_content"] = fetch_in("function_content", "entity_hash", funcs, "functions")
    ent["function_x_ontology_term"] = fetch_in("function_x_ontology_term", "subject_hash", funcs, "functions")
    terms = {r["object_hash"] for r in ent["function_x_ontology_term"]}
    ent["ontology_term_entity"] = fetch_in("ontology_term_entity", "entity_hash", terms, "terms")
    ent["ontology_term_content"] = fetch_in("ontology_term_content", "entity_hash", terms, "terms")
    # symmetric/alias edges: read both columns, keep rows with BOTH endpoints in the extract
    ffs = fetch_in("function_x_function", "subject_hash", funcs, "functions") + \
        fetch_in("function_x_function", "object_hash", funcs, "functions")
    seen, ff = set(), []
    for r in ffs:
        k = tuple(r[c] for c in KEYS["function_x_function"])
        if k not in seen and r["subject_hash"] in funcs and r["object_hash"] in funcs:
            seen.add(k); ff.append(r)
    ent["function_x_function"] = sorted(ff, key=lambda r: tuple(str(r[c]) for c in KEYS["function_x_function"]))
    tts = fetch_in("ontology_term_x_ontology_term", "subject_hash", terms, "terms") + \
        fetch_in("ontology_term_x_ontology_term", "object_hash", terms, "terms")
    seen, tt = set(), []
    for r in tts:
        k = tuple(r[c] for c in KEYS["ontology_term_x_ontology_term"])
        if k not in seen and r["subject_hash"] in terms and r["object_hash"] in terms:
            seen.add(k); tt.append(r)
    ent["ontology_term_x_ontology_term"] = sorted(tt, key=lambda r: tuple(str(r[c]) for c in KEYS["ontology_term_x_ontology_term"]))
    ent["function_result"] = fetch_in("function_result", "entity_hash", funcs, "functions")
    ent["method"] = fetch("method", "TRUE", "all methods")
    psh = {r["parameter_set_hash"] for r in ent["method"] if r.get("parameter_set_hash")}
    psh |= {r["parameter_set_hash"] for r in ent["function_result"] if r.get("parameter_set_hash")}
    ent["parameter_set"] = fetch_in("parameter_set", "parameter_set_hash", psh, "parameter sets")
    for name, rows in ent.items():
        dump(clean / f"{name}.json", rows)

    # ---- raw/ metadata ---------------------------------------------------
    meta(f"SHOW TABLES FROM {NS}", "show tables")
    counts = {}
    for t in declared:
        meta(f"SHOW CREATE TABLE {NS}.{t}", f"show create {t}")
        meta(f"DESCRIBE {NS}.{t}", f"describe {t}")
        meta(f"SELECT count(*) AS file_count, sum(record_count) AS record_count, "
             f"sum(file_size_in_bytes) AS file_size_in_bytes FROM {NS}.\"{t}$files\"", f"files agg {t}")
        meta(f"SELECT * FROM {NS}.\"{t}$partitions\"", f"partitions {t}")
        meta(f"SELECT * FROM {NS}.\"{t}$snapshots\" ORDER BY committed_at DESC LIMIT 5", f"snapshots {t}", limit=5)
        meta(f"SELECT file_path, record_count, file_size_in_bytes, lower_bounds, upper_bounds "
             f"FROM {NS}.\"{t}$files\" ORDER BY file_path LIMIT 1000", f"files bounds {t}")
        counts[t] = q(f"SELECT count(*) AS n FROM {NS}.{t}", f"count {t}")["data"][0]["n"]
    dump(raw / "metadata.json", METADATA)
    dump(raw / "table_counts.json", {"captured_at": captured_at, "counts": counts, "total": sum(counts.values())})

    # ---- advisories ------------------------------------------------------
    a = {}
    r = q(f"SELECT count(*) AS n, count(observed_at) AS n_observed_at, count(ingest_batch_id) AS n_batch FROM {NS}.ontology_term_content", "adv1")
    a["1_ontology_term_content_null_provenance"] = {"observed": r["data"][0]}
    ms = ent["method"]
    a["2_method_source_dataset"] = {"observed": [{"method_name": m["method_name"], "source_dataset": m["source_dataset"]} for m in ms]}
    a["3_method_algorithm"] = {"observed": sorted({m["algorithm"] for m in ms})}
    shown = [d["Table"] for m in METADATA if m["label"] == "show tables" for d in m["response"]["data"]]
    views = [t for t in shown if t not in declared]
    probe = {}
    for v in views:
        t0 = time.time()
        try:
            r = cap.query(f"SELECT * FROM {NS}.{v} LIMIT 1")
        except Exception as exc:  # noqa: BLE001
            r = {"success": False, "error": repr(exc)}
        probe[v] = {"success": bool(r.get("success")), "error": str(r.get("error"))[:300] if not r.get("success") else None,
                    "wall_s": round(time.time() - t0, 3)}
    a["4_show_tables_extra_views"] = {"observed": {"show_tables_count": len(shown), "extras": views, "probe": probe}}
    r = q(f"SELECT count(*) AS n, count(taxon_id) AS n_taxon_id, count(assembly_accession) AS n_assembly_accession, count(is_closed) AS n_is_closed FROM {NS}.genome_content", "adv5")
    a["5_genome_content_sparse"] = {"observed": r["data"][0]}
    a["6_alias_table_counts"] = {"observed": {f"{t}_alias": counts[f"{t}_alias"] for t in ENTITY_TYPES}}
    dump(raw / "advisories.json", a)

    dump(HERE / "live_queries.json", LOG)
    dump(HERE / "capture_info.json", {
        "captured_at": captured_at, "kbutillib_commit": commit, "genome": GENOME,
        "n_genes_in_clean": N_GENES, "total_wall_s": round(time.time() - t_start, 1),
        "n_queries": len(LOG), "clean_row_counts": {k: len(v) for k, v in ent.items()},
        "raw_gene_x_genome_rows": len(all_gxg)})
    print("done", len(LOG), "queries", round(time.time() - t_start, 1), "s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
