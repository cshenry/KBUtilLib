# Work record: lw-4-council-rehome

- task_id: lw-4-council-rehome (PRD clearinghouse-link-waves-v1)
- branch: maestro/developer/clearinghouse-link-waves-r2-lw-4-council-rehome (RETRY 1; attempt 1 was on ...-lw-4-council-rehome)
- base: 33d67a59991876bdafc7b86178f22a1bbfc87016
- commit_shas: 2e7f0bf (feature + tests + fixture; full SHA from `git log`), plus the trailing work-record commit

## files_touched
- src/kbutillib/domains/kbase/berdl/clearinghouse_council_rehome.py (new)
- tests/berdl/test_clearinghouse_council_rehome.py (new, 27 tests)
- tests/berdl/fixtures/council_rehome/function_result_slice.json (new; real rows)
- agent-io/work-records/lw-4-council-rehome.md

## summary
`build_council_rehome` (pure) turns council function_result rows into validated `method` rows and `function_x_ontology_term` links (relation `maps_to`, metadata `{basis:'inferred', evidence:<payload>}`). One method per (source, parameter_set_hash). Payload parsed with `parse_float=str`, so fractional numbers stay as their original decimal text; nesting, nulls and ints are preserved. link_key = sha256 of the canonical payload (several observations of one pair all kept; byte-identical collapse). GO ids with no ontology_term entity in the supplied inventory are skipped and listed in `report['skipped_go_ids']`. Report separates items (function_result rows) from link rows. `run_council_rehome` reads with SELECT only (`VERSION AS OF <snapshot>`), nothing writes or deletes function_result. All rows go through lw-1's `validate_method_rows` / `validate_link_rows`; a test pushes them through `register_links`.

Payload shapes (read from the lake 2026-11-27; the writers of the two go_council_mapping shapes are not in this repo): kbu-council and ontomap use `assigned: [{go_id, confidence}]`; council uses `go_ids` + aligned `go_confidences`. All 760 ontomap rows measured are retrieval abstentions (`assigned == []`), so that method yields no links in practice.

## source -> method_name mapping
| raw source | method_name | algorithm / algorithm_version |
|---|---|---|
| kbu-council/go_mf@4 | go-council@4/kbu-council-<64hex psh> | raw source / 4 |
| council/go_mf@4 | go-council@4/council-<64hex psh> | raw source / 4 |
| ontomap-go-text-union/1.0.0 | ontomap-go-text-union@1.0.0/ontomap-<64hex psh> | raw source / 1.0.0 |

The prompt's own naming already conforms to lw-1's pattern (the raw source is not used verbatim in the name). Raw source string is kept in `algorithm`, `source_dataset` ("function_result source=<src> snapshot_id=<id>") and `description`. Lengths <=128; a test fullmatches every name. The four measured slots give four methods (kbu-council has two parameter sets, one for ok items, one 'outcome: unresolved' with 8 rows).

## success_criteria_check
- Hand-written expected rows, basis inferred / relation maps_to: pass (literal expected row in test_kbu_single_term_row_is_the_hand_written_one; multi-term rows checked).
- Evidence nesting preserved: pass (evidence == parsed payload, incl. null confidence, route_fingerprints, council block).
- Fractional numbers as lossless decimal strings: pass (SYNTHETIC test; no real payload carries a float).
- Payload-digest link_key: pass.
- One method per (source, parameter_set_hash) named with full hash: pass.
- Reports and skips GO ids with no ontology_term entity: pass.
- No write/delete on function_result: pass (SELECT-only SQL asserted; no write path in module; input not mutated).
- Every emitted link passes register_links validation: pass (via _MiniLake, plus second fill-only pass).
- Regression framing: pass (see tests_run).

## tests_run
- New file alone: 27 passed.
- Baseline command from the prompt (exact): 2319 passed, 0 failed, 6 skipped (base 2292 passed, 0 failed, 6 skipped; +27 new). Failing list empty before and after.
- No council modules touched, so no council test files were run.

## pre-existing tests changed
None.

## caveats
- Evidence = the whole payload verbatim (including function_text, route_fingerprints, failed_calls on unresolved rows). The prompt says "the payload's own evidence fields ... whatever it carries"; I chose whole-payload rather than a curated subset. Repeats per GO term of one payload (~1.2 KB each for council rows).
- The registry text is normalized to canonical form and refused if it does not hash to its key.
- Methods are emitted for every (source, hash) present in the input, including ones with zero links (ontomap, kbu unresolved).
- Fixture rows are real but a few are chosen/trimmed to columns (observed_at dropped); the ontomap row is a verbatim copy. The council abstention with `council: null` does not exist in the lake, so that variant is not fixtured.
- Not run against the live lake. function_result and ontology_term_content snapshot ids must both be passed explicitly (the BERDL MCP cannot read metadata tables). (Attempt 1's unpinned entity-table GO read is superseded; see Retry 1.)

## Retry 1 (after reviewer FAIL)
Reviewer defect: `fetch_go_term_hashes` selected `term_id` from `ontology_term_entity`, which has no such column (it lives only in `ontology_term_content`); the fake query_fn could not catch it. Attempt 1's two commits were cherry-picked (reviewer accepted the rest) and these fixes made:
1. `fetch_go_term_hashes` now reads `entity_hash ... WHERE term_id LIKE 'GO:%'` from `ONTOLOGY_TERM_CONTENT_TABLE` (built from `schema.table_name('ontology_term','content')`; the old `ONTOLOGY_TERM_ENTITY_TABLE` constant is removed). SELECT only.
2. The GO read is pinned: `fetch_go_term_hashes(query_fn, ontology_snapshot_id)` validates digits-only (same rule as `snapshot_id`, ValueError otherwise) and queries `VERSION AS OF <id>`. `run_council_rehome` takes a required keyword `ontology_snapshot_id`; the result report records it as `ontology_term_content_snapshot_id` next to `snapshot_id`. Method naming and method `source_dataset` are unchanged (the method rows still bind only the function_result snapshot).
3. New test `test_every_issued_sql_column_exists_in_its_declared_table`: parses every SQL the module issues (council x3, registry, GO inventory), and asserts each selected / filtered / ordered column is in the declared column list of that table, resolved via `schema.table_columns` / `schema.parameter_set_columns` and `schema.table_name`. Also tests for ontology snapshot validation, required kwarg and the report field. The fake query_fn now matches `ontology_term_content` and asserts `VERSION AS OF`.
Mutation check: pointing the GO read back at the entity table makes the new schema test fail (with a permissive fake that the old tests would accept, it is the only failing test; with the strict fake, 2 fail). Restored afterwards.
Tests: new file 35 passed (was 27). Baseline command (exact): 2327 passed, 6 skipped, 0 failed (base 2292 passed; +35 = 27 + 8 new).
