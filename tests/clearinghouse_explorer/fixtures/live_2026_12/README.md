# live_2026_12 clearinghouse fixture

Real production rows, captured live and read-only from `kbaseincubator.clearinghouse` (BERDL, off-pod REST,
`hub.berdl.kbase.us`) on **2026-12-11T05:24:42+00:00** (2026-12-10 local), from primary-laptop.
KBUtilLib commit the capture ran against: `92f365cc56a33e91808132f245204ad940fedab2` (branch `maestro/developer/live-fixture-ce-1-live-fixture`, cut from `main` 803f14f).
Nothing here is invented or hand-edited: the rows are real production rows. Only SELECT / SHOW / DESCRIBE statements were issued.
Regenerate with `env PYTHONPATH=src python tests/clearinghouse_explorer/fixtures/live_2026_12/capture.py`.

Genome: `cd3bc72862c40271cd0797698b5b450e0daf9832208faa31a3e3ab4cde8cd3fb`.

## Layout

- `clean/<table>.json` (S1a): a referentially CLOSED extract (a list of row dicts per table): the genome, the first 20 of its
  `gene_x_genome` rows by full join key, those genes' entity+content, `gene_x_protein`, the encoded proteins' entity+content and ALL their
  `protein_x_function` rows, every function / ontology term reached, every `function_x_ontology_term` / `function_x_function` /
  `ontology_term_x_ontology_term` row whose both endpoints are in the extract (symmetric tables read from both columns), the genome's
  `genome_alias`, `function_result` for the extracted functions, all 12 `method` rows and the `parameter_set` rows they or the results reference.
  Row counts of `clean/` (these are NOT production counts):

| clean table | rows |
|---|---|
| function_content | 100 |
| function_entity | 100 |
| function_result | 54 |
| function_x_function | 3 |
| function_x_ontology_term | 124 |
| gene_content | 20 |
| gene_entity | 20 |
| gene_x_genome | 20 |
| gene_x_protein | 20 |
| genome_alias | 2 |
| genome_content | 1 |
| genome_entity | 1 |
| method | 12 |
| ontology_term_content | 121 |
| ontology_term_entity | 121 |
| ontology_term_x_ontology_term | 18 |
| parameter_set | 11 |
| protein_content | 20 |
| protein_entity | 20 |
| protein_x_function | 133 |

- `raw/gene_x_genome_full.json` (S1b): the genome's full 3668-row occurrence list, for paging tests only.
- `raw/metadata.json` (S1b): every recorded metadata response as `{sql, label, wall_s, response | error}`. `sql` is the exact text sent (the replay key
  for ce-2's FakeCapability). Per declared table (29): `SHOW CREATE TABLE`, `DESCRIBE`, the `$files` aggregate (count, sum record_count,
  sum file_size_in_bytes), per-file `$files` rows with lower/upper bounds (up to 1000 files), `$partitions`, latest 5 `$snapshots`; plus `SHOW TABLES`.
- `raw/table_counts.json`: production `count(*)` per declared table. These are whole-production counts, never counts of `clean/`.
- `raw/advisories.json`: the six expected production advisories, each re-verified live (below).
- `live_queries.json`: every live statement with exact SQL and wall time. `capture_info.json`: capture summary.

## Drift since 2026-12-05

**None in the headline numbers.** Re-measured 2026-12-10 and identical to the 2026-12-05 expectation: 29 declared tables; 6,529,095 total rows
(every per-table count matches the task's list); genome `cd3bc728...` has exactly 3,668 `gene_x_genome` rows; 12 `method` rows; 13 `parameter_set` rows.
The W3a loader stage that landed on `main` since 2026-12-05 has not changed any of these counts. Nine declared tables are empty (0 rows):
`genome_x_genome`, the five `*_result` tables other than `function_result`, and the four non-genome `*_alias` tables.
Snapshot timestamps were not compared with the 2026-12-05 probe.

All six advisories still hold (details in `raw/advisories.json`):
1. `ontology_term_content` has 334,454 rows, 0 with `observed_at`, 0 with `ingest_batch_id`.
2. `method.source_dataset` is a 64-hex hash or a snapshot id on all 12 methods.
3. `method.algorithm` mixes slugs (`ontology-definition`, `kegg-ko-ec`) with labels (`Bakta protein annotation`, `RAST tutorial API`, ...).
4. `SHOW TABLES` returns 32 entries: the 29 declared plus `all_content`, `all_entity`, `all_result` (there is no `all_alias`); each returns HTTP 400 when queried off-pod.
5. `genome_content`: 1 of 66 genomes has `taxon_id`, 1 has `assembly_accession`, 0 have `is_closed`.
6. Only `genome_alias` has rows (133); the other four alias tables are empty.

## Live-endpoint observations the reader must know (new facts, not drift)

1. The off-pod REST layer **ignores the SQL `LIMIT`**. The row cap is the `limit` argument of `BerdlCapability.query(sql, limit=N)` (default 100).
   `... LIMIT 5` with `limit=1000` returned 1000 rows; with no `limit` argument, `LIMIT 1000` returned only 100 rows. Pass `limit=` equal to the SQL LIMIT on every call.
   (My first capture pass truncated every page to 100 rows because of this; it was discarded and re-captured.)
2. `"t$files"` and `"t$partitions"` answer **HTTP 503 for empty tables** (recorded verbatim as `error` entries in `raw/metadata.json`): function_alias, gene_alias, gene_result, genome_result, genome_x_genome, ontology_term_alias, ontology_term_result, protein_alias, protein_result.
   `SHOW CREATE TABLE`, `DESCRIBE`, `$snapshots` and `count(*)` work for them.
3. The hub also returns occasional transient 503s; the capture retries each statement once after 2 s.

## Wall time of every live query

255 statements; 229.1 s summed query time; 230.0 s end-to-end for the final capture run. 27 statements ended success:false
(the empty-table `$files` / `$partitions` 503s; each figure includes the retry wait). The per-statement list with exact SQL is `live_queries.json`.

| statement group | n | mean s | max s | total s |
|---|---|---|---|---|
| files bounds | 29 | 2.43 | 13.55 | 70.5 |
| files agg | 29 | 2.16 | 6.73 | 62.7 |
| partitions | 29 | 2.14 | 6.53 | 62.1 |
| snapshots | 29 | 0.26 | 0.41 | 7.6 |
| count | 29 | 0.22 | 0.64 | 6.3 |
| describe | 29 | 0.17 | 0.33 | 5.1 |
| show create | 29 | 0.17 | 0.36 | 5.0 |
| clean extract: functions | 18 | 0.20 | 0.31 | 3.5 |
| clean extract: terms | 16 | 0.17 | 0.20 | 2.7 |
| raw: full occurrence list (4 pages) | 4 | 0.26 | 0.28 | 1.1 |
| clean extract: genes | 3 | 0.20 | 0.26 | 0.6 |
| clean extract: genome | 3 | 0.19 | 0.21 | 0.6 |
| clean extract: proteins | 3 | 0.16 | 0.17 | 0.5 |
| advisory probes | 2 | 0.14 | 0.14 | 0.3 |
| show tables | 1 | 0.21 | 0.21 | 0.2 |
| clean extract: parameter sets | 1 | 0.20 | 0.20 | 0.2 |
| clean extract: all methods | 1 | 0.16 | 0.16 | 0.2 |
