# lw-18-spark-native-ingest

## task_id
lw-18-spark-native-ingest (PRD clearinghouse-link-waves-v1, phase P8b, wave W3 stage 2). Spec: taskplan.json P8b prompt + success_criteria, AMENDED by KBERDL `research/lw18-build-prompt-addendum.md` (Albert, 2026-12-12), which wins where they conflict.

## branch
maestro/developer/clearinghouse-link-waves-lw-18-spark-native-ingest (base local main 551ceec)

## commit_shas
- e72efb9 feat: lw-18 Spark-native ingest of a staged delivery (W3/W4)
- c2359dc fix: lw-18 review round 1 -- stop on a failed unit, top-level ok, NULL-safe metadata
- (this work record, committed after)
Rebased onto local main 98dae04 (one unrelated Explorer commit, no file overlap) before the fast-forward; the pre-rebase SHAs were 7061238 / ba350d1, and the test numbers below cite them. After the rebase, tests/berdl + tests/clearinghouse_explorer + tests/cli + tests/interfaces: 3526 passed, 2 failed (the two baseline council-CLI tests).

## summary
A Spark-native bulk ingest of a STAGED delivery, selected by `ClearinghouseCapability.ingest_shards(delivery_dir, staged_prefix="s3a://...", dataset=..., run_id=..., reconcile=..., dry_run=...)` and on the CLI by `kbu clearinghouse load DELIVERY_DIR --staged-prefix s3a://... --dataset clearinghouse_links_rehearsal`. Implementation: new `clearinghouse_staged_ingest.py` (`ingest_staged_delivery`, `staged_units`, `bind_staged_execution`, `file_range_layout`). The Parquet is read by the executors with `spark.read.parquet`; the driver collects only counts, one aggregate row per table and Iceberg snapshot/file metadata (proved by a spy test). `BerdlCapability.load()` now RAISES `BerdlIngestFailedError` on `success: false` or a fail/error/abort table status (KBUtilLib issue 01M9P38QV52VWB5VZZ1YPWSWG1).

Per unit (one table of one shard, one fresh ULID every appended row carries), in order, before anything is committed:
1. integrity from ONE aggregate: declared columns; row count == manifest (== `vault-shard.json` rows_per_table, cross-checked in `staged_units` before anything runs); range-column min/max == manifest; no NULL key; no non-null value that the cast to the target type would turn into NULL (Spark's non-ANSI cast nulls silently).
2. ALIGNMENT (addendum section 1): every column cast to the LIVE target type, in the live order, `ingest_batch_id` set to the unit id; the table dict handed to `load()` also carries the declared `schema_sql`.
3. one row per key (distinct count).
4. link tables: subject (within the range), object and method proven by `left_semi` joins at coverage 1.0; a committed key with different metadata refuses the unit.
5. fill-only: `left_anti` against `spark.table(<write_ns>.<table>)` filtered to `[hash_min, hash_max]` on the range column, on the fill-only key.
6. read layout: `repartitionByRange(ceil(staged_bytes / 128 MiB), range_column).sortWithinPartitions(*key)`.
7. persist + count once, fsynced `started` line, one `load()` append, `_check_postflight` (ingest success + row_count) at the caller as well.
8. rows written = sum of `added-records` over the snapshots the append created; must equal the counted survivors and `deleted-records` must be 0, else FAILED (`ClearinghouseStagedSnapshotError`). Addendum section 4.

NamespaceLock per unit, not per run; `ClearinghouseNamespaceLockedError` retried with 5/10/20/40/60 s backoff, 6 attempts. Ledger, binding, `run_id`, resume, and reconcile by exact `ingest_batch_id` count are kept (addendum section 7); a new execution over a landed delivery writes 0 rows and calls `load()` zero times. Only `s3a://` is accepted (addendum section 8); no `add_files`.

## design decisions (and why)
- ADDITIVE, not a rewrite. The driver-side `ingest_shards` serves pod-local bronze-sharder runs that executors cannot read, so it cannot become `spark.read.parquet`. It is unchanged; `staged_prefix=` routes to the new path, and driver-only options (`unit`, `adopt_source_batch_ids`, `transfer_deadline_seconds`, a coverage floor other than 1.0) are refused on it. Albert's write-path note recommended the same.
- LEDGER UNIT = ONE TABLE OF ONE SHARD. A real shard has 112 files per large table; per-file Spark jobs would spend the wave on job overhead. 8 appends per shard matches what Albert measured. The delivery's own batch ids are kept in the ledger as `source_batch_ids`.
- EVERY READ TARGETS THE WRITE NAMESPACE. `ClearinghouseCapability`'s older reads (`_existing_keys`, `_count_batch_rows`, `_live_columns`, ...) are hard-wired to production `_FQN_PREFIX` (lw-15 caveat 1). The staged path never uses it, so a rehearsal load fill-onlys against the rehearsal tables. Tested: production pre-loaded with the same shard, rehearsal still lands every row, and no production table is read.
- `--dataset` is accepted ONLY with `--staged-prefix`, for the reason above.
- `load()`'s status judgement is deliberately narrow (fail/error/abort prefixes) because the successful per-table shape of `data_lakehouse_ingest` is not documented anywhere in this repo.
- The redundant in-scan rows_per_table check was removed: `staged_units` already refuses a manifest that disagrees with `vault-shard.json`, so the second check could never fire (and a mutation of it could not be caught).

## files_touched
- src/kbutillib/domains/kbase/berdl/clearinghouse_staged_ingest.py (new)
- src/kbutillib/domains/kbase/berdl/clearinghouse_capability.py: `ingest_shards(staged_prefix=)` dispatch; `file_range_layout`; `_staged_lock_*` / `_staged_target_file_bytes` class attributes
- src/kbutillib/domains/kbase/berdl/capability.py: `BerdlIngestFailedError`, `failed_ingest_reasons`, `BerdlCapability.load()` raises on a failed ingest
- src/kbutillib/interfaces/cli/clearinghouse.py: `load --staged-prefix --dataset`; `_build_load` staged envelope (`mode`, `staged_prefix`, `rows_written`); `_load_failures` reads `failures`
- tests/berdl/staged_spark_fake.py (new: Spark + Iceberg stand-in; pre-fix `load()` contract; refuses STRING->TIMESTAMP; shuffles destroy order; spy)
- tests/berdl/test_clearinghouse_staged_ingest.py (new, 36 tests incl. 3 CLI)
- tests/berdl/test_capability.py (new class TestLoadFailsLoudlyOnAFailedIngest, 9 tests)
- agent-io/docs/kbu-clearinghouse-cli.md (new section)
Not touched: lw-17 (`clearinghouse_vault_delivery.py`), the driver-side ingest path, the per-row register verbs, `load_kbdl_genomes`.

## success_criteria_check
- spark.read.parquet over the staged s3a prefix, no Python rows: MET (spy test; M18).
- Range-scoped fill-only left_anti: MET (paired test; M4, M5).
- Link endpoint semi-joins at floor 1.0 + metadata-conflict refusal (NULL-safe): MET (M6a-c, M7, M24).
- Dependency order: MET (`staged_load_rank`; test_units_run_in_dependency_order). A failed unit stops the run so dependents never land (M23).
- Read layout repartitionByRange + sortWithinPartitions, verified by per-file min/max: MET against the fake (two-shard test; M8). NOT proven against Iceberg -- see caveats.
- Append through BerdlCapability.load: MET.
- Lock per unit with bounded backoff: MET (M9).
- Replay writes 0; run_id, ledger, resume, reconcile kept: MET (paired test; M19).
- Per-row register verbs unchanged: MET (route gated on `staged_prefix=`).
- Addendum 1 alignment: MET; the fake refuses STRING->TIMESTAMP and ignores schema_sql, so the explicit cast is what passes (M1).
- Addendum 2 paired tests: MET (first write == rows_per_table per table; replay 0 and first snapshot added-records == n).
- Addendum 3 load() fails loudly: MET at both layers (M2, M3, M22).
- Addendum 4 rows from the snapshot summary: MET (M10).
- Addendum 7/8: MET (s3a only, M17; no add_files).

## tests_run
- Baseline at 551ceec (clean detached worktree), full suite `pytest tests -m "not network"`: 73 failed, 9628 passed, 608 skipped, 53 errors (518.8 s). All pre-existing.
- lw-18 at 7061238, same command: 73 failed, 9673 passed, 608 skipped, 53 errors (579.4 s). The sorted FAILED/ERROR list is IDENTICAL to baseline (126 lines, `diff` empty); +45 passes = 36 staged + 9 capability tests.
- At ba350d1 (review fixes): tests/berdl/test_clearinghouse_staged_ingest.py + tests/berdl/test_capability.py 88 passed; tests/berdl + tests/cli + tests/interfaces 3393 passed, 2 failed (test_council_cli TestSchemaGuard::test_db_init_seeds_the_builtins and TestRegistryAndState::test_query_show_and_retire, both in the baseline failure list).

## mutation checks
25 of 25 caught (M1-M22 before review, M23-M25 on the review fixes) (break, run tests/berdl/test_clearinghouse_staged_ingest.py + tests/berdl/test_capability.py, restore). Runner kept beside this record's session scratchpad; each line names the first failing test:
- CAUGHT    M1 type alignment removed (raw STRING columns appended) :: FAILED test_first_write_lands_every_row_and_a_replay_writes_zero
- CAUGHT    M2 load() no longer raises on success=false :: FAILED test_capability::TestLoadFailsLoudlyOnAFailedIngest::test_success_false_raises_with_the_errors_and_the_report
- CAUGHT    M3 caller's ingest-result check removed :: FAILED test_a_failed_ingest_that_load_returns_normally_fails_loudly
- CAUGHT    M4 fill-only anti-join removed :: FAILED test_first_write_lands_every_row_and_a_replay_writes_zero
- CAUGHT    M5 fill-only reads the production namespace :: FAILED test_first_write_lands_every_row_and_a_replay_writes_zero
- CAUGHT    M6a subject endpoint not enforced :: FAILED test_a_link_with_an_unresolved_endpoint_refuses_the_unit[subject_hash]
- CAUGHT    M6b object endpoint not enforced :: FAILED test_a_link_with_an_unresolved_endpoint_refuses_the_unit[object_hash]
- CAUGHT    M6c method not enforced :: FAILED test_a_link_with_an_unresolved_endpoint_refuses_the_unit[method_name]
- CAUGHT    M7 metadata-conflict refusal removed :: FAILED test_a_committed_link_key_with_different_metadata_refuses
- CAUGHT    M8 repartitionByRange removed :: FAILED test_written_files_are_range_clustered_across_two_shards
- CAUGHT    M9 lock contention not retried :: FAILED test_the_namespace_lock_is_retried_with_backoff_then_taken
- CAUGHT    M10 snapshot added-records not compared :: FAILED test_a_snapshot_whose_added_records_disagree_fails_the_unit
- CAUGHT    M11 lossy-cast guard removed :: FAILED test_a_non_casting_timestamp_is_counted_not_written_as_null
- CAUGHT    M12 manifest row-count guard removed :: FAILED test_staged_rows_that_disagree_with_the_manifest_fail_the_unit
- CAUGHT    M13 one-row-per-key guard removed :: FAILED test_a_duplicate_key_inside_a_unit_is_refused
- CAUGHT    M14 null-key guard removed :: FAILED test_a_null_key_is_refused
- CAUGHT    M15 range guard removed :: FAILED test_a_range_that_disagrees_with_the_manifest_is_refused
- CAUGHT    M16 schema preflight removed :: FAILED test_a_target_table_missing_a_column_refuses_before_any_load
- CAUGHT    M17 s3a-only guard removed :: FAILED test_only_s3a_is_a_staged_source[file:///home/chenry/w3]
- CAUGHT    M18 target keys collected to the driver :: FAILED test_no_python_rows_and_no_driver_collected_keys
- CAUGHT    M19 reconcile never accepts the exact count :: FAILED test_a_unit_left_started_is_reconciled_by_its_exact_count
- CAUGHT    M20 rows not retagged with the unit batch id :: FAILED test_first_write_lands_every_row_and_a_replay_writes_zero
- CAUGHT    M21 rows_per_table cross-check removed :: FAILED test_rows_per_table_must_match_the_manifest_before_anything_runs
- CAUGHT    M22 per-table failed status not judged :: FAILED test_capability::TestLoadFailsLoudlyOnAFailedIngest::test_a_failed_table_status_raises[failed]
- CAUGHT    M23 a failed unit no longer stops the run :: FAILED test_a_failed_unit_stops_the_run_so_dependents_never_land
- CAUGHT    M24 metadata compared with SQL != (NULL-unsafe) :: FAILED test_a_committed_null_metadata_against_a_real_value_is_a_conflict
- CAUGHT    M25 top-level ok hard-wired True :: FAILED test_a_failed_unit_stops_the_run_so_dependents_never_land

## caveats (what is NOT proven here; lw-19 proves it in-pod)
- Nothing here has run against real pyspark, Spark Connect, Iceberg or `data_lakehouse_ingest` (none is installed). Unproven: the cast of lw-17's ISO `...Z` strings to TIMESTAMP (the lossy-cast aggregate would refuse loudly, not write NULL, if it does not parse); `persist()`/`unpersist()` under Spark Connect; the `<table>.snapshots` `summary` map arriving as a dict; `readable_metrics.<col>.lower_bound` existing in the pod's Iceberg version (used only by `file_range_layout`).
- RANGE CLUSTERING MAY BE UNDONE BY ICEBERG. If the tables' `write.distribution-mode` is `hash` (the Iceberg default for partitioned tables) the writer reshuffles by the partition column (`standardizer_version`, one value; `method_name` for links) and the `repartitionByRange` layout can be lost. `file_range_layout` reports `overlapping_pairs`; if it is not 0 after lw-19, the fix is table DDL (`write.distribution-mode=range` / `WRITE ORDERED BY`), which this write path cannot set.
- Row-level link rules (relation vocabulary, canonical metadata JSON, symmetric ordering) are NOT re-checked on this path; lw-17 emits them and `validate_delivery` checks them, but running it loads every row into the driver. Endpoints, methods, null keys, duplicates and metadata conflicts ARE checked.
- Staged file sha256 is not re-verified (the driver cannot hash MinIO objects cheaply); arrival is proven by row counts and ranges per table. Verify sha256 at the staging step against `vault-shard.json` `files`.
- In a dry run, link endpoint checks are skipped (the shard's own entities are not committed yet) and reported as `checked: false`.
- `readable_metrics` bounds for strings are truncated prefixes (Iceberg default 16 chars), so `overlapping_pairs` is an upper bound, not an exact count.
- Fill-only is not atomic against non-ingest writers (same window as ingest_shards); a foreign snapshot during an append would make added-records disagree and the unit is reported FAILED, not silently accepted.
- Continuation [154] (hash-range pruning at 144-file scale) is not addressed; it sizes the anti-join, it does not change correctness.

## review
maestro-reviewer (independent, read-only), verdict PASS, no blocking findings. Should-fix items and their disposition:
1. A failed/refused unit did not stop later units (content/alias could land over absent entities) -> FIXED in ba350d1: the run stops; later units report `not_attempted`; dry runs keep going (M23).
2. Metadata conflict used SQL `!=`, NULL-unsafe -> FIXED: `~eqNullSafe` (M24).
3. No top-level verdict for Python callers -> FIXED: `ok` and `failed_units` in the result (M25).
4. Iceberg write distribution / sort order may undo range clustering -> NOT fixable here; recorded in caveats; lw-19 runs `file_range_layout` before the wave.
5. (nit) readable_metrics truncates string bounds (16 chars default) -> `overlapping_pairs` is an upper bound; recorded.
6. (nit) Spark 4 ANSI mode raises on a bad cast at the aggregate rather than the friendly refusal -> loud either way; left.
7. (nit) A unit failed on snapshot mismatch after rows landed re-runs to rows_ingested 0 (fill-only) -> ledger understates; error message says so; left.
