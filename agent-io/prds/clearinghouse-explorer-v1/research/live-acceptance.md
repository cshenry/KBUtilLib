# Clearinghouse Explorer v1 - live acceptance (ce-6)

- Date: 2026-12-11, primary-laptop, off-pod, standalone (`--no-king`), against `kbaseincubator.clearinghouse` (production). Read-only; no write to any lakehouse namespace (server log has zero POST/PUT/DELETE; the only local writes were the scratch sqlite state).
- Code: main 227f084 (ce-1..ce-5), conductor-baseline venv (Python 3.11), `PYTHONPATH=src`, `CLEARINGHOUSE_EXPLORER_STATE_PATH` in the session scratchpad.
- Deviation: ports 8765 and 8766 were already held by unrelated local services (another app answered /health on 8765; ControlDashboard on 8766). The explorer ran on 18765 instead. Those services were not touched.
- A second instance (port 18766, same code, started through `build_app(timeout_s=500)` from a scratch script, no source change) was used only to observe the genome gene grid, see observation 3.
- Per S20, counts are compared with independent queries from the same session. Snapshot ids come from the schema-drift check (`snapshots_read`) and the table overview `last_snapshot` values; they are listed at the end.
- Wall times are curl `time_total` against the running server, cold unless stated. Fragment/API twins often re-use the cache filled by the HTML page just before, so a ~2 ms API time is a cache hit. HTML pages are shells that lazy-load fragments; the fragment times are the real cost.

## Summary

| # | Result |
|---|---|
| 1 | PASS - 29/29 declared tables, total 6,529,095 = historical; 3 all_* extras advisory. 9 tables show unavailable (503), not zero. |
| 2 | PASS - delta 0 on all 20 tables with counts; baseline-drift "0 changed counts". |
| 3 | FINDING - 3,668 genes, coordinate order, all 5 methods: correct. But with the default 30 s section deadline the genes section times out (HTTP 200, status `timeout`, 0 rows); with the deadline lifted it takes 12-31 s per page. |
| 4 | PASS - 10 edges, KofamScan KO:K01754, hash check pass, length check pass. |
| 5 | PASS - 15 incoming edges, all prokka. Hash check "unevaluable" (standardizer 1.1), noted. |
| 6 | PASS with notes - KO:K00001 gives one term; KBDL gene id gives one gene row plus one genome row; text search returns ranked function hits after index build (22 min). |
| 7 | FINDING - non-scan checks: 0 fail; 15 scan-class checks skipped off-pod (no Spark route). Required advisories partly observable only via an independent query. |
| 8 | Recorded below. |

## 1. Home / inventory

`GET /api/` returns 29 section links; `/api/frag/inventory`: 29 declared tables, catalog `present` for all 29. Inventory check: `advisory`, "29/29 declared tables, 3 extras", extras `all_content`, `all_entity`, `all_result` (issue `undeclared`), missing tables none.

Counts (overview fragment, `record_count`) vs the production counts in the task: all equal.
genome_entity 66, gene 329,262, protein 325,544, function 352,072, ontology_term 334,454 (entity and content identical), function_result 49,156, parameter_set 13, genome_alias 133, method 12, function_x_ontology_term 298,966, ontology_term_x_ontology_term 90,156, function_x_function 449,817, protein_x_function 2,283,180, gene_x_protein 337,433, gene_x_genome 337,433. Sum 6,529,095 across 20 tables. Difference from 2026-12-05 / 2026-12-10: none.

Nine tables have no count: genome_x_genome, genome_result, protein_result, gene_result, ontology_term_result, protein_alias, gene_alias, function_alias, ontology_term_alias. The `$files`/`$partitions` metadata call returns HTTP 503 for each; the app returns an `error` of type `BerdlTransportError` (http_status 503) with `record_count` null and the counts check says "9 counts unavailable". None is shown as zero. Expected, per the task.

Also observed: `method-partitions` advisory "Partition metadata unavailable" (genome_x_genome); `layout` advisory "9 layouts need attention" (the same 9, reason metadata-unavailable).

## 2. Baseline import

`baseline import albert-2026-12-04 .../afe5736d-dc8c-46a7-a23b-f594b148758d.json` -> baseline_id 1, 20 counts imported (0.9 s). Re-reading the 29 overview fragments: every table with a count has `baseline=albert-2026-12-04`, `baseline_count` equal to `record_count`, `delta` 0. Check `baseline-drift`: advisory, "0 changed counts against baseline albert-2026-12-04". No decrease anywhere.

## 3. Genome cd3bc728...cde8cd3fb

- HTML page 2.07 s, API twin 0.55 s. Sections: content 2.2 s, aliases 3.8 s, results 0.9 s, checks 1.1 s, type ambiguity 13.5 s.
- Genes section (`/frag/entity/genome/<hash>/genes`), default server (timeout_s=30): HTTP 200 after 30.01 s and again after 30.0 s on a retry, with `status: timeout`, `error: BerdlDeadlineExceeded "BERDL section deadline exceeded"`, `rows: []`, plan cost_class scan, est_bytes 403-679 MB of the 1 GB budget. **FINDING: against production the genome gene grid does not render under the default 30 s section deadline**; the page would show an error in place of the grid. The failure is reported honestly (not a silent empty grid).
- With the same code and `timeout_s=500` (scratch launcher): offset 0 29.7 s, offset 100 30.8 s, offset 200 23.0 s, offset 3600 12.4 s. Each page `status ok`, no issues, `capped` false.
  - offset 0: 100 rows KBDL:cd3bc72862c40271.1.1 to .1.100; offset 100 and 200 contiguous; offset 3600: 68 rows (.2.256 to .2.323) => 3,600 + 68 = **3,668 genes**, cursor null at the end.
  - Coordinate order (contig, begin) verified ascending within each fetched page.
  - Method columns on every fetched page: bakta@1.11.4, dram2@2.0.0-beta17, kofamscan@1.3.0, prokka@1.14.6, rast_api@2018-0531 (all `/kbdl-default`), each with `status: ok` and texts where present. Gene 1 shows bakta/prokka/rast/dram2/kofamscan calls and `disagrees: true`.
  - Only offsets 0, 100, 200, 3600 were fetched (not all 37 pages), to bound read load.
- Cause: each page re-reads all genome occurrences from gene_x_genome (3,668 rows, 500 per REST page) then the follow-on chunked lookups; est_bytes grows to ~700 MB. This is a performance finding for the maintainers, not a blocker, so no source change was made. A configurable section deadline already exists in `build_app(timeout_s=...)` but the `serve` verb does not expose it.

## 4. Protein cf273988...a70ee1

HTML 3.89 s, API 0.56 s. `/api/edges/protein_x_function/<hash>?direction=out`: 2.6 s, **10 edges**, no cursor. Per-method counts: bakta 2, dram2 3, kofamscan 1, prokka 3, rast_api 1. The KofamScan edge has `link_key` **KO:K01754** (also dram2 KO:K01754, prokka COG:COG1171, bakta/dram2/prokka EC:4.3.1.19). Computed checks (1.4 s): `hash` pass (computed hash equals entity hash), `sequence length` pass (326 = 326). PASS.

## 5. Function c9621a4e...f848

HTML 0.83 s, API 0.74 s. `/api/edges/protein_x_function/<hash>?direction=in`: 2.6 s, **15 edges**; edge-counts agree, all 15 under prokka@1.14.6 and 0 for the other four methods. Content: "L-threonine ammonia-lyase", standardizer 1.1. Computed `hash` check: `unevaluable` ("unsupported standardizer version"), noted, not a failure. PASS.

## 6. Search

- `KO:K00001` (0.79 s, route `curie`): one result, ontology_term, label KO:K00001, detail **"ADH; alcohol dehydrogenase"** (hash ea1ed31f...). PASS.
- `KBDL:cd3bc72862c40271.1.245` (0.63 s, route `gene_id`): two rows: one `gene` (hash e4067e5a...) and one `genome` (cd3bc728..., the same gene id matched through the gene_x_genome link_key). One gene as required; the extra genome row is a note for the maintainers (the id also matches the genome edge).
- `index build`: **22 m 06 s** off-pod (999-row REST pages), function_content 352,072 and ontology_term_content 334,454 rows, snapshots_then equals snapshots_now (function_content 2050378057803676809, ontology_term_content 2318853965429334040). `/frag/index` shows `stale: false`.
- `alcohol dehydrogenase` after the build (0.27 s): 50 rows (`truncated: true`), 42 function and 8 ontology_term, route `text`; the top hits are "Alcohol dehydrogenase", "Alcohol dehydrogenase 2", "alcohol dehydrogenase 4", ... PASS.

## 7. Integrity (`check run all`, 30.2 s wall, exit 0)

Run via the CLI with spark_jobs enabled; off-pod there is no Spark route.

- Fail-class: none failed. `schema-drift` pass, `entity-content-count` pass, `method-grammar` pass.
- Advisory (ran): `inventory` (3 extras all_content/all_entity/all_result), `counts` (9 unavailable), `baseline-drift` (0 changed), `method-partitions`, `layout` (9), `method-spec-drift`.
  - `method-spec-drift`: flags `source_dataset` on ontology-definition@cog-24/ncbi-cog, ontology-definition@2026-11-24/kegg-ko, the kbase-ontology-source methods, kofamscan, prokka, source_gff, and `algorithm` ("KofamScan", "Prokka") on kofamscan and prokka (and others in the truncated detail list). Present as required.
- **Skipped (15, "Run this Spark check in-pod", cost_class scan, engine skipped):** dup-keys, entity-content-1to1, join-orphans, alias-orphans, parameter-set-orphans, relation-vocab, link-key-null, symmetric-order, hash-format, null-rates, metadata-keys, metadata-canonical, hash-rederive, translation, coordinates. This is the expected off-pod behaviour; in-pod verification is Albert's.
- **FINDING:** the required advisory "ontology_term_content observed_at/ingest_batch_id NULL on all rows" comes from `null-rates`, which is skipped off-pod, so the app could not report it in this run. Confirmed independently with a read-only SELECT in this session: ontology_term_content total 334,454, `COUNT(observed_at)` 0, `COUNT(ingest_batch_id)` 0 (all NULL). For comparison function_content: 352,072 total, 102,377 non-null in each column.

## 8. Wall times (cold unless noted; HTML shells lazy-load fragments)

| Page / call | Time |
|---|---|
| `/` (HTML) / `/api/` | 0.12 s / 0.002 s |
| `/frag/inventory` | 5.04 s |
| table overview fragments (29) | 0.64 - 1.98 s typical; function_alias 8.5 s, function_content 7.4 s; failures at 503 return at once |
| genome page (HTML / API) | 2.07 s / 0.55 s |
| genome fragments content, aliases, results, checks, types | 2.2, 3.8, 0.9, 1.1, 13.5 s |
| genome genes fragment, default deadline | 30.0 s (timeout) |
| genome genes, deadline lifted: offsets 0, 100, 200, 3600 | 29.7, 30.8, 23.0, 12.4 s |
| gene_x_genome in-edges for the genome | 2.7 s |
| protein page (HTML / API) | 3.89 s / 0.56 s |
| protein fragments content, checks, types | 1.2, 1.4, 2.3 s |
| protein_x_function out-edges / edge-counts | 2.6 s / 2.7 s |
| function page (HTML / API) | 0.83 s / 0.74 s |
| function content, checks | 0.8, 1.4 s |
| protein_x_function in-edges / edge-counts | 2.6 s / 3.0 s |
| ontology_term page / gene page | 2.6 s / 2.6 s |
| `/methods` HTML / API | 11.7 s / 2.2 s |
| `/method/kofamscan@1.3.0/kbdl-default` | 1.6 s |
| `/parameter-sets` | 1.8 s |
| `/table/...`, `/integrity`, `/search` HTML shells | 0.002 - 0.007 s |
| search KO:K00001 / gene id | 0.79 s / 0.63 s |
| search "alcohol dehydrogenase" (after index) | 0.27 s |
| unknown protein hash (404 page) | 7.4 s |
| `index build` | 22 min 06 s |
| `check run all` | 30.2 s |
| `baseline import` | 0.9 s |

Hash lookups on join tables (edges) cost 2.6-3.0 s each here, versus the 1-4.5 s in the task notes; each plans as a full scan (~100 MB for protein_x_function).

## Snapshot ids (schema-drift, 2026-12-11 16:52Z)

genome_entity 1984884615621725986; protein_entity 8057968430890702714; gene_entity 3591225471182353079; function_entity 6034850540775864351; ontology_term_entity 6771864203477032818; genome_content 5215166260745196773; protein_content 6754174067297250705; gene_content 4912429318759231096; function_content 2050378057803676809; ontology_term_content 2318853965429334040; function_result 4132044048185878117; parameter_set 4484226042074470916; genome_alias 8441158005845429880; method 2587104277456996485; function_x_ontology_term 3614947553077564286; ontology_term_x_ontology_term 5122503198070143843; function_x_function 266024733435695230; protein_x_function 6948297189594216078; gene_x_protein 3808263995977133694; gene_x_genome 4633114183623373821. The nine empty tables have no snapshot (null).

Last-snapshot timestamps of the data tables are all 2026-11-21 to 2026-12-04, i.e. no ingest since the 2026-12-04 counts.
