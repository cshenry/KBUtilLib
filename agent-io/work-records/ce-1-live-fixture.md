# Work record: ce-1-live-fixture

- task_id: ce-1-live-fixture
- branch: maestro/developer/live-fixture-ce-1-live-fixture (cut from main 803f14f)
- commit_shas: 92f365cc56a33e91808132f245204ad940fedab2 (capture script), 5af54c5 (fixture + tests; full SHA via `git log`), plus the trailing work-record commit

## summary
Captured a real-row clearinghouse fixture live and read-only from `kbaseincubator.clearinghouse` (off-pod REST, primary-laptop, 2026-12-10), per BINDING SPEC S1: `clean/` is a referentially closed extract (genome cd3bc728..., first 20 `gene_x_genome` rows by full join key, their genes/proteins/functions/terms, closed edge sets, `function_result`, all 12 methods, referenced parameter sets); `raw/` holds the full 3,668-row occurrence list, per-table metadata responses recorded with their exact SQL (S2 replay key), table counts, and the six advisories re-verified live. `test_fixture_shape.py` (31 tests with the parametrization) checks consistency offline. The capture script is committed beside the fixture for regeneration.

## files_touched
- tests/clearinghouse_explorer/fixtures/live_2026_12/{README.md, capture.py, capture_info.json, live_queries.json}
- tests/clearinghouse_explorer/fixtures/live_2026_12/clean/*.json (20 tables)
- tests/clearinghouse_explorer/fixtures/live_2026_12/raw/{gene_x_genome_full,metadata,table_counts,advisories}.json
- tests/clearinghouse_explorer/test_fixture_shape.py
- agent-io/work-records/ce-1-live-fixture.md
No non-test source file changed.

## success_criteria_check
- fixture dir with real production rows, genome with exactly 3,668 gene_x_genome rows: pass (raw list is 3,668, unique, key-ordered).
- 12 method rows: pass.
- metadata rows for all 29 declared tables: pass for SHOW CREATE, DESCRIBE, `$snapshots` (all 29), `$files`/`$partitions` for the 20 non-empty tables. For the 9 empty tables `$files`/`$partitions` return HTTP 503 off-pod; recorded verbatim as errors, not invented. Partial by necessity.
- test_fixture_shape.py passes: pass.
- no non-test source change: pass.
- no base-passing test fails: pass (2636 passed = 2605 base + 31 new).
- Drift rule: no drift in headline numbers (6,529,095 rows, 29 tables, 3,668, 12 methods, 13 parameter_sets all match). All six advisories still hold.

## tests_run
- Baseline command plus `tests/clearinghouse_explorer/` : 2636 passed, 25 skipped, 0 failed (45 s).

## caveats
- Off-pod REST ignores the SQL LIMIT; row cap is the `limit=` kwarg (default 100). Recorded in README; important for ce-2's reader.
- `$files`/`$partitions` 503 on empty tables (list in README).
- `$files` per-file bounds map keys are column ids ("1".."8") with truncated string bounds, as returned.
- Fixture is ~5.8 MB (raw/gene_x_genome_full.json is 2.7 MB, metadata.json 2.2 MB).
- The `clean/` closure rule: terms are those reached by function_x_ontology_term from extracted functions; function_x_function and ontology_term_x_ontology_term keep only rows with both endpoints inside the extract (read from both columns).
- Spec numbers came from the envelope's S1 text; the "$(CE1_REST)" placeholder was resolved from the conductor's correction message and the taskplan.
