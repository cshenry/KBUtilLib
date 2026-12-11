# Clearinghouse Explorer ce-2 read path

The supplied worktree started at KBUtilLib main `d3ae1ed`. It contained the join schema and the ce-1 raw and clean fixture. The task used the supplied branch throughout.

## Implementation

- `clearinghouse_reader.py` uses bounded Trino and REST reads, typed predicates, section budgets, and snapshot-checked keyset cursors. The reader exposes per-file selectivity measurements and estimates typed reads from candidate file bytes. It uses partition totals as a conservative upper bound when per-file partition identities are unavailable.
- `ClearinghouseCapability` exposes fill-only join key paging and method enumeration. Its inventory verbs now report all 29 tables and preserve the existing count and partition fields. Missing and failed reads have a nullable count and an explicit state.
- `FakeCapability` loads the ce-1 tables into SQLite, including the full gene occurrence capture. Engine contract tests inspect the original SQL and transport arguments alongside the fixture results.

## Reconciliation and decisions

- The task's introductory schema described 29 tables, but the existing stats and tables docstrings said fifteen and their code enumerated twenty. The implementation derives inventory from the schema config and includes the registry and join tables with a nullable entity type.
- The notes' empty-result table subtotal was off by one. The committed fixture records four empty result tables, four empty alias tables and one empty join table. A 503 from the file aggregate yields `metadata-unavailable`, including for a table that the inventory reports as present. A successful aggregate with zero files is a zero-byte table.
- S4's observation columns extend the browse keys beyond the introductory keys. The capability verb retains its separate five-column fill-only key. Raw pages show physical multiplicity and NULL-key findings. Different records with the exact same coalesced key at a page boundary produce an explicit `CursorNotAdvancing` rather than silently omit records.
- S5 makes symmetry relation-specific, including directional broad and narrow matches. The caller specifies stored orientation or requests both endpoints.
- S6 requires conservative value-specific bytes before admitting a read. A layout-only diagnostic retains the requested measured selectivity and bucket-fraction estimates. Typed plans do not assume a new bucket layout covers older files. An ordinary SQL COUNT is budgeted as a data scan unless it queries metadata.
- The snapshot timeline still uses `$snapshots`. Paging uses the Iceberg main reference via `$refs` to detect rollbacks as well as appends. The ce-1 capture has no refs recordings. The fake projects the main reference from the recorded append-only snapshots and supports an explicit rollback override for testing. REST support for this projection and per-file partition metadata was not live-tested. The per-file partition projection falls back to the ce-1 recorded file columns when a connector does not expose it. [Trino Iceberg metadata tables](https://trino.io/docs/current/connector/iceberg.html#metadata-tables)
- SQLite has no Trino TIMESTAMP literal grammar and gives the Iceberg STRING type numeric affinity. The fake uses TEXT for Iceberg strings and has one explicit timestamp literal adapter. Separate assertions check the unchanged Trino timestamp syntax, parameter types and cursor SQL.
- Spark is available only for an explicitly planned integrity count job or the existing capability's Spark file-statistics option. The integrity fallback uses one fresh session under the job deadline. The pod-side Spark session was exercised with an offline routing double.

## Verification

- `PYTHONPATH=src /home/chenry/venvs/kbdl/bin/python -m pytest tests/clearinghouse_explorer tests/berdl/test_clearinghouse_capability.py tests/berdl/test_capability.py -q -p no:cacheprovider --no-header -m 'not network'` exited 0 with 275 passing tests on the final code.
- The dispatch regression command exited 1 in the default h100 environment. It reported 2,656 passed, 7 skipped and 18 failures. Seventeen failed KIND nodeids are listed in `build-baselines/kbutillib.json`. The remaining nodeid, `tests/cli/test_kind_install_containment.py::test_install_records_source_root_in_the_registry`, reproduced on a clean archive of the supplied base with the same error and exit 1. All 18 reported `FileNotFoundError: KING launcher not found at /home/chenry/king-stack/king/scripts/serve.sh`.
- `git diff --cached --check` exited 0.
- The dispatch selection rerun with `KING_STACK_DIR="$MAESTRO_TASK_SCRATCH/test-king-stack"` and `--tb=short` exited 0 with 2,675 passed and 7 skipped. The scratch launcher is a two-line shell stub used only for the tests' file existence checks. This broad run began before the final main-reference change, which the 275-test focused run covered.
