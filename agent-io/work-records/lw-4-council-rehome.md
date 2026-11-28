# Work record: lw-4-council-rehome

- task_id: lw-4-council-rehome (PRD clearinghouse-link-waves-v1)
- branch: maestro/developer/clearinghouse-link-waves-lw-4-council-rehome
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
- GO inventory is read unpinned from ontology_term_entity (`term_id LIKE 'GO:%'`, column names assumed from the entity schema); function_result snapshot id must be passed explicitly (the BERDL MCP cannot read metadata tables). Not run against the live lake.
