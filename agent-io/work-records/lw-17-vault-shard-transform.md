# lw-17-vault-shard-transform

## task_id
lw-17-vault-shard-transform (PRD clearinghouse-link-waves-v1, wave W3a stage 1)

## branch
maestro/developer/clearinghouse-link-waves-lw-17-vault-shard-transform (base 147ac912341a2ec06d8a1f6603c9ff83238a56c5)

## commit_shas
- dc72476a2850ae9754cabdfcdc4f85003d3c2c26 feat: lw-17 vault shard transform module (W3a stage 1)
- 735edd0c2dde5672e9ac9144e4950cb38b540a5a feat: kbu clearinghouse vault-shard verb and lw-17 tests
- a7d2bdd92b294ad7547f630c3a08ab754e9661a6 fix: hold the shard columnar (Arrow) and build Python rows per slice
- 3bd85b72ce29e9dbf134e4bc728e7ecd85ea8977 perf: sort by permutation, stream the content digest, document measured memory
- cf1c77d1b2c86bc66be21e2af13dab6775a2a3d6 docs: kbu clearinghouse vault-shard
- trailing commit: this work record

## summary
New `clearinghouse_vault_delivery.py` plus the CLI verb `kbu clearinghouse vault-shard`. For one two-hex prefix it reads the FuncFinder vault Parquet (pyarrow; duckdb is import-guarded and unused), selects row groups by footer min/max of `hash`, and writes an lw-1 prehashed delivery: protein_entity/content (sequence inline, seq_length from `size`, sha256 and KBUtilLib `entity_hash` recomputed for every row, one mismatch refuses the shard), protein_alias (uniref90 <- psc, uniref50 <- pscc, uniparc <- ups; no md5), function_entity/content, protein_x_function (RAST verbatim; Bakta product + GO/EC/KO/COG term links with CURIE link_key and metadata.term_id; KofamScan one link per `hits[]` element with link_key and metadata.ko_id), method + parameter_set rows pinned as `funcfinder-vault:<stack>@<digest>`. Every table is sorted by its fill-only key; a `vault-shard.json` report (written last) carries row counts, skip counts by reason, file sha256s and stack digests. Output is a multi-batch delivery (slices of `--batch-proteins` hashes, default 50,000) built by an in-module writer that reuses the delivery module's digest, batch-id and column functions; it validates under `validate_delivery` and, for a one-slice shard, equals `build_delivery`'s manifest on the same rows (tested).

## files_touched
- src/kbutillib/domains/kbase/berdl/clearinghouse_vault_delivery.py (new)
- src/kbutillib/interfaces/cli/clearinghouse.py (vault-shard verb + render branch)
- tests/berdl/test_clearinghouse_vault_delivery.py (new, 43 tests)
- tests/berdl/vault_shard_fixture.py (new: builds a tiny vault in Parquet from the fixture rows)
- tests/berdl/fixtures/vault_shard/vault-fixture-rows.json (copied verbatim), README.md
- agent-io/docs/kbu-clearinghouse-cli.md (vault-shard section)
- agent-io/work-records/lw-17-vault-shard-transform.md
Not touched: clearinghouse_protein_loader.py, ingest_shards, any writer, clearinghouse_delivery.py, clearinghouse_genome_loader.py.

## success_criteria_check
- Valid lw-1 delivery that passes the validator: pass (`validate_delivery` + `write_run_inventory` in the tests; manifest equals `build_delivery`'s on the same rows).
- Tables sorted by fill-only key, no duplicate keys: pass (`test_every_table_is_sorted_by_its_fill_only_key`).
- sha256 of every sequence recomputed, shard fails on mismatch: pass (corrupted sequence, corrupted key, a truncated real fixture row, and a lower-cased sequence whose raw sha matches but whose standardized hash does not).
- Aliases uniref90/uniref50/uniparc only when present, no md5, unknown source stops the run: pass.
- RAST verbatim and unsplit, null writes nothing, stop-listed skipped: pass.
- Bakta product unless stop-listed (case-insensitive, incl. the capital-H real row), term links with CURIE link_key and metadata.term_id, absent terms counted, other Bakta versions write nothing: pass.
- KofamScan one row per `hits[]` element, never best_ko, KO CURIE in link_key and metadata.ko_id, quarantined/absent counted: pass.
- Drops counted: rast not in proteins, non-hex kofam key (gene_9): pass.
- Footer-based file selection (proteins_00030 / rast 00000-00029 always read): pass at the row-group level (`_row_groups_for_prefix` tests); not exercised on the real vault.
- Determinism (byte-identical twice): pass.
- Memory under 16 GB on a real shard: uncertain. Extrapolated, not measured at scale (see caveats).
- Mutation checks: pass (below).

## tests_run
- `env PYTHONPATH=src .../KBUtilLib-py3.13/bin/python -m pytest tests/domains/test_identity_standardizers.py tests/domains/test_identity_parameter_sets.py tests/berdl/ tests/cli/test_clearinghouse.py tests/cli/test_clearinghouse_aliases.py tests/cli/test_clearinghouse_backfill_cli.py tests/cli/test_clearinghouse_load_kbdl_genomes_cli.py -q -p no:cacheprovider --no-header -m "not network"` from the worktree root: 2508 passed, 6 skipped, 0 failed, 24.5 s. Baseline 2465 passed / 6 skipped; +43 new, 0 new failures. pyarrow 24.0 is in that venv (poplar has 25.0.1).
- Mutation checks (break, see a test fail, restore; 11 of 11 caught): hash check removed (test_a_corrupted_sequence_fails_the_shard); `entity_hash` half of the check removed (the lower-cased-sequence test; this mutation first SURVIVED, which is why that test was added); best_ko added to the KO set (test_kofam_writes_one_link_per_hits_element_and_never_best_ko); only the first hit linked (same test); stop-list removed; stop-list made case-sensitive (capital-H Bakta row); Bakta version check disabled; uniref50 read from psc instead of pscc; non-hex key not counted; RAST split on ' / '; RAST rows not in proteins kept.
- Scale probe (ad hoc, not a test, not committed): a synthetic vault in a scratch dir, 200,000 proteins in prefix 00, every protein annotated by all three tools with ~9 links each (denser than the real vault): 34 s wall, peak RSS 1.16 GB at batch 25,000 and 1.54 GB at batch 50,000; +485 MB resident after the reads (about 2.4 KB per protein, 1.1 KB of it live Arrow data).

## caveats
- MEMORY BOUND IS AN EXTRAPOLATION. Linear scaling of the probe to ~5.6M proteins gives about 12 GB peak (10-11 GB resident after reads at ~0.8 KB live Arrow per protein x ~2.4x resident overhead, plus ~1 GB for a slice). That is inside 16 GB with a thin margin and rests on allocator behaviour I could not see at scale. Miles should watch the first real shard's peak RSS; `--batch-proteins` lowers slice memory. The shard is held in memory (Arrow, sorted by permutation), not spilled to disk.
- FIXTURES. The vault fixture's sequences are cut to 60 characters, so only 4 of its 20 proteins carry their whole sequence and verify; the tests load those 4. The annotation rows were sampled independently of the protein rows, so each used row keeps its payload verbatim and is given the hash of one of those 4 proteins (`rekey`); one kofam row is given the key `gene_9` (no fixture row has a non-hex key). The W1 term map used by the tests is test-authored (KO/COG texts from the pinned KEGG/COG files; GO/EC labels are test data). Two derived rows exist for guard tests (a lower-cased sequence with its raw sha256; Bakta rows with a changed version). No row is invented otherwise.
- KofamScan metadata now carries BOTH `term_id` and `ko_id` (= the KO CURIE), matching W-seed (follow-up commit after review).
- Bakta rows of another version write nothing at all, aliases included: confirmed by the coordinator after review; unchanged.
- Term-linked function entities are re-emitted from the map's standardized (lower-cased) text so the delivery has no orphan objects; fill-only means W1's display text wins if W1 is already loaded.
- Counts are additive over the 256 shards: every row is owned by one shard (hex key by its first two characters; a non-hex key by its first two characters if they are hex, else shard ff). The `gene_N` accounting is exact for keys that sort after the hash range; a stray non-hex key inside another row group would be seen only by a shard that reads that group. No kofam fixture reproduces the vault's footer for the gene_N group.
- Duplicate hashes inside a stack: identical repeats are dropped and counted; RAST repeats with different functions are all linked (counted); differing Bakta/Kofam repeats or differing protein sequences fail the shard. The vault follow-up measured no duplicates in two partitions only.
- `rast/` non-hex or null keys are counted and dropped (`rast_non_hex_key_dropped`); `size != len(sequence)` is counted, not fatal (`proteins_size_differs_from_sequence_length`).
- `run.json` (the shard-run inventory) is NOT written by the verb: `write_run_inventory` runs `validate_delivery`, which loads the whole delivery, so it is not run on a production shard. A cheap run.json derivation from `delivery.json` is for lw-18/lw-16 to take or ask for.
- Time on a real shard is unmeasured: reading `proteins_00030` and `rast/` 00000-00029 end to end for every shard is the dominant cost (the follow-up measured 31.8 s per proteins file and 3.0 s per rast file read whole).
- `observed_at` defaults to now; for a 256-shard run pass one fixed `--observed-at`.
- The Dropbox repo's `.git/worktrees/lw-17-vault-shard-transform` metadata vanished once during the task (Dropbox sync); the worktree was re-added on the same branch with no work lost (nothing had been committed yet).

## follow-up (post-review)
- (a) Kofam metadata `{"term_id": curie, "ko_id": curie}`; test updated.
- (b) function_content display text is stripped (Bakta product, RAST function) as W-seed does; hashes unchanged (the standardizer already strips); new test `test_padded_text_is_stripped_for_display_and_the_hash_is_unchanged`.
- Baseline command rerun: 2509 passed, 6 skipped, 0 failed (24.1 s).
