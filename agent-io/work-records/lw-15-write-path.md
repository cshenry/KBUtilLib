# lw-15-write-path

## task_id
lw-15-write-path (PRD clearinghouse-link-waves-v1, follow-up to the lw-11 rehearsal; fixes F1-F4)

## branch
maestro/developer/clearinghouse-link-waves-lw-15-write-path (base 352925501a5958f592d829cf69f9bda0134af843)

## commit_shas
- 268bc00c778a5d345708790016f5df347b86cdbb F3 genome_inputs import
- 6f756de0cb97862f05b5beada1c7951542c896eb F2 _alias_clock datetime
- 6fb91536d2fb540e40beac6023ae0348216340eb F1 DataFrame conversion + failed-ingest check
- 6a430b7300ec2bcf32a6c92f69daf149186189fe F4 register(fill_only=True)
- trailing commit: this work record

## summary
**F3**: both lazy imports in clearinghouse_genome_inputs.py (fetch_genome_objects, live_results_for_prefix) now use `...external`. New tests register a stand-in module under `kbutillib.domains.external.kbdl_service_utils` and call each function with no `client=`, so the import line itself runs.
**F2**: `_alias_clock` returns `(aware UTC datetime, ulid)`. Consumers: register_methods, register_links, _append_alias_rows, the registry rows and clearinghouse_genome_loader.py:932/955 all just place the value in a row; none compares or serialises it (reads of observed_at from the lake are already datetimes). The F1 converter also parses ISO strings for TIMESTAMP columns.
**F1a**: module function `rows_to_spark_dataframe(spark, fqn, rows)` plus `ClearinghouseCapability._dataframe_payload` / `_load_rows`. Every register_* verb now writes through `_load_rows` (convert, load as append, check). The schema is `spark.table(fqn).schema`, never inferred; column order from the schema; unknown row key -> ValueError naming key, row index, table; missing column -> None; TIMESTAMP columns given ISO text are parsed; anything with a `schema` attribute passes through; a list with no session raises RuntimeError. Type detection is by `dataType.typeName()` ('timestamp'/'timestamp_ntz', fallback class name), so pyspark is never imported and the fake schema works.
**Namespace choice**: the FQN is `f"{write_ns}.{table}"` where write_ns is what `_assert_write_target` returned, i.e. `BerdlCapability._write_target_namespace(dataset, tenant)` ("tenant.dataset"), the same function `load()` uses for its write target and existence probe. NOT `_FQN_PREFIX` (import-time constant, used only by READS). `_load_rows` passes the identical write_ns to the converter and to `load(namespace=)`, so they cannot disagree. Test: write_ns "tenantx.scratch" makes the converter read `tenantx.scratch.gene_entity`.
**F1b**: `BerdlCapability.load` (capability.py ~:717) returns `{"ingest_result": <whatever data_lakehouse_ingest.ingest returned>, "tables": <per-table PREFLIGHT reports built before ingest ran>}`. That is why the outer list looked fine. `_check_postflight(load_result, expected_tables=())` now first calls new `_check_ingest_result`: raises new `ClearinghouseIngestFailedError` (RuntimeError) if `ingest_result` is a dict with falsy `success`, or has a `tables` key that is empty, or whose entries name tables (name/table/table_name) none of which is an expected one. An `ingest_result` that is not a dict (bare test double "ok") or has no `success`/`tables` is not judged. The shape of a SUCCESSFUL ingest's per-table entries is not documented in this repo, so only the measured failure (`tables: []`) and an unambiguous naming mismatch refuse.
**F4**: `register(..., fill_only=False)`. With True (entity/content only; result -> ValueError) rows whose entity_hash `_held_values(name, "entity_hash", ...)` finds are dropped; result gets `written` and `already_present`; nothing fresh -> no load() and `{"ingest_result": None, "tables": [], "load_called": False, "written": 0, "already_present": N}`. Default behaviour unchanged (test asserts the duplicate append). clearinghouse_ontology_wave.py docstring now says to pass fill_only=True.

## dataframes= call-site audit (src/kbutillib/domains/kbase/berdl/)
| site (post-fix) | passed | action |
|---|---|---|
| clearinghouse_capability.register | list of dicts | via _load_rows (converted, ingest checked) |
| _append_alias_rows (register_aliases, observe_alias) | list of dicts | via _load_rows |
| _register_methods (method table) | list of dicts | via _load_rows |
| _register_links (join tables) | list of dicts | via _load_rows |
| _write_parameter_set_registry | list of dicts | via _load_rows |
| ingest_shards (survivors) | Spark DataFrame whenever a session exists (spark.createDataFrame in _fill_only_payload); list only for a collaborator with NO session | NOT converted (a real pod always has a session, so it is already a DataFrame). Ingest-result check added (`_check_postflight(result, [table])`). Comment + docstring corrected. |
| clearinghouse_delivery_consumer.py | no dataframes= call; calls cap.register (:498) and register_links | covered through the verbs |
| clearinghouse_genome_loader / protein_loader | call cap.register, register_aliases, _register_links, _register_methods | covered through the verbs |
| clearinghouse_bootstrap_adapter.py:754 | schema-only load, no dataframes (docstring says so) | none needed |
| clearinghouse_schema.py:1451 bootstrap() | load without dataframes (schema-only) | none needed |
| **council_sink.py:521 CouncilSink.append_rows** | a **pandas** DataFrame, not a pyspark one | **NOT changed**: outside the clearinghouse write path, no declared-schema helper for the council namespace here. data_lakehouse_ingest validates pyspark DataFrames, so this likely fails the same silent way. FLAG for a follow-up. |

## files_touched
- src/kbutillib/domains/kbase/berdl/clearinghouse_capability.py
- src/kbutillib/domains/kbase/berdl/clearinghouse_genome_inputs.py
- src/kbutillib/domains/kbase/berdl/clearinghouse_ontology_wave.py (docstring)
- tests/berdl/fake_spark.py (new), test_clearinghouse_write_path.py (new), test_clearinghouse_register_fill_only.py (new), test_clearinghouse_genome_inputs_imports.py (new)
- tests/berdl/test_clearinghouse_alias_writes.py, test_clearinghouse_capability.py, test_clearinghouse_delivery_consumer.py, test_clearinghouse_links.py, test_clearinghouse_protein_loader.py
- agent-io/work-records/lw-15-write-path.md

## existing tests changed (none weakened)
- test_clearinghouse_alias_writes.py::test_clock_is_generated_utc_and_fresh_ulid_per_call: regex-on-string assertion replaced by "aware datetime with zero UTC offset" (F2 contract).
- test_clearinghouse_protein_loader.py ~:678: `json.dumps(r, sort_keys=True)` -> `default=str` because rows now carry a datetime (was a string); same uniqueness check.
- Fakes only (assertions untouched): `_FakeWriteCapability` (test_clearinghouse_capability.py), `StrictLake` (delivery_consumer), `_MiniLake` (links) now expose `spark_session()` returning `fake_spark.FakeSpark`. `FakeDataFrame` is a list subclass of row dicts (plus .schema/.rows/left_anti join), so existing list-iterating fakes and `==` payload assertions keep working, now over CONVERTED rows. Side effect: `_MiniLake`/`StrictLake` ingest_shards tests formerly ran the no-session pure-function survivors path and now run the Spark path (against the same fill_only_survivors via arrow); all still pass. test_clearinghouse_ingest.py's own fake is unchanged and still covers the no-session path.

## success_criteria_check
- F1a one helper, declared schema, unknown key error, missing None, passthrough, every site: pass (audit above; council_sink flagged, out of scope).
- F1b verbs raise on failed ingest / no table: pass (each of register entity, register result, register_aliases, observe_alias, register_methods, register_links raises; registry-then-result stops after the registry load).
- F2 aware datetime + consumers + converter coercion: pass.
- F3 both imports + executing tests: pass.
- F4 keyword, default unchanged, docstring: pass.
- Real-pyspark behaviour: UNVERIFIED (see limit).

## tests_run
- Exact baseline command, 600 s budget: **2459 passed, 6 skipped, 1 failed** (baseline 2437 passed, 1 failed; +22 new tests). The one failure is the pre-existing tests/berdl/test_dataset_publish.py::test_the_shipped_readmes_are_byte_for_byte_as_specified[skani_distances.md-...].
- Mutations (broke, saw failure, restored; counts exclude that pre-existing failure):
  - F3 import back to `..external`: 2 failed.
  - F1 skip conversion (`frame = payload`): 6 failed.
  - F1b ingest check disabled: 5 failed.
  - F2 clock back to ISO string: 1 failed.
  - F4 filter removed: 2 failed.
  - unknown key silently dropped: 1 failed.
  - timestamp coercion removed: 1 failed.

## THE LIMIT
Nothing here has run against real pyspark or the real data_lakehouse_ingest (neither is installed). FakeSpark answers only the calls this code makes, so real Spark behaviour is unproven: that `createDataFrame(tuples, schema=<table schema>)` accepts tz-aware datetimes for TIMESTAMP and None in every column, that `spark.table("tenant.dataset.table")` resolves unquoted, that `typeName()` is 'timestamp' for these columns, and the shape of a successful ingest's `tables` entries. The in-pod rehearsal re-run is the first real test.

## caveats
1. `_FQN_PREFIX` remains hard-wired for all READS (including the new fill_only `_held_values` read, same as load_kbdl_genomes). Under a redirected dataset, reads and writes still disagree; de-hard-wiring is out of scope and flagged.
2. fill_only does not collapse duplicates within one batch (matches the genome loader).
3. The failed-ingest check is deliberately lenient about unknown ingest-result shapes (see F1b); a failure reported in a form other than success=False / empty tables would not be caught.
4. ClearinghouseIngestFailedError is exported from the module's __all__ but not from berdl/__init__.py (the package-exports test pins that list).
5. council_sink pandas payload: see audit.
