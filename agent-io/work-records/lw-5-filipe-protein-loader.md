# Work record: lw-5-filipe-protein-loader

## task_id
lw-5-filipe-protein-loader (PRD clearinghouse-link-waves-v1)

## branch
maestro/developer/clearinghouse-link-waves-lw-5-filipe-protein-loader (base 34135ad89dfdb844ae6e9073b2375cc6ba63ad44)

## commit_shas
- a8765cd (feature + tests + fixture; full SHA in `git log`)
- the work-record commit follows it on the branch

## summary
Adds `clearinghouse_protein_loader.py`, the W3 loader. Over injected readers (a `MongoReader` with `document_count`/`find`, and a BERDL `query_fn`) it freezes a checksummed, count-reconciled export of every `seq_protein` `_id` (one covered, hinted, sorted `{_id:1}` enumeration), then point-reads by `_id` shard by shard across the five Mongo collections and, per shard, the CDM RAST/protein tables. It produces protein entity/content, protein aliases (cdm_protein, protein_md5, uniref90, uniref50, uniparc), function entity/content, four `method` rows and `protein_x_function` links, all validated by lw-1's `validate_link_rows`/`validate_method_rows`. KO links take the function hash from W1's persisted `term_function_map.tsv` (link_key and metadata.ko_id = KO CURIE). A per-shard JSON ledger checkpoints a shard only after the sink returned; `CapabilitySink` writes methods -> entities -> aliases -> links through the existing `register*` verbs (dropping entity/content rows already in the lake, because `register` of entities is a plain append). Nothing is written to the lake by the loader itself.

## files_touched
- src/kbutillib/domains/kbase/berdl/clearinghouse_protein_loader.py (new)
- tests/berdl/test_clearinghouse_protein_loader.py (new, 32 tests)
- tests/berdl/fixtures/protein_loader/poplar_docs.json (new)
- agent-io/work-records/lw-5-filipe-protein-loader.md (new)
No shared module (schema, capability, ingest, delivery, links, ontology_wave) was edited. lw-7 files untouched.

## success_criteria_check
- Hand-written expected protein, alias, function, method, protein_x_function rows for all five sources: pass (`test_all_five_sources_emit_the_hand_written_rows`, `test_methods_are_the_four_...`).
- Stop-listed and null entries skipped and counted: pass (`test_stop_listed_and_null_entries_are_skipped_and_counted`; bakta stop-listed, rast2 no function, kos null, KO quarantined, KO missing from map, CDM stop-listed and null).
- KO text read from W1's persisted map; CURIE in link_key and metadata.ko_id: pass (tests compare to `build_ontology_wave` output; a patched map hash proves the hash is read, not recomputed; module has no KO parser).
- Frozen checksummed _id export reconciled to document count: pass (export tests incl. mismatch, unsorted, tamper).
- Hash-verified CDM protein entities before CDM-RAST links: pass (mismatch excluded and reported, missing CDM row reported, no orphan link).
- Resume of an interrupted shard without duplicates: pass (crash before sink, crash after sink before checkpoint, against the real capability on an in-memory lake).
- Documents read only by _id; membership only from the export: pass (strict fake refuses any other filter; test asserts the point-read id set equals the export for every collection with stray out-of-export docs present).
- Regression-framed: pass (see tests_run).

## tests_run
- `env PYTHONPATH=src .../KBUtilLib-py3.13/bin/python -m pytest tests/domains/test_identity_standardizers.py tests/domains/test_identity_parameter_sets.py tests/berdl/ tests/cli/test_clearinghouse.py tests/cli/test_clearinghouse_aliases.py tests/cli/test_clearinghouse_backfill_cli.py tests/cli/test_clearinghouse_load_kbdl_genomes_cli.py -q -p no:cacheprovider --no-header -m "not network"`: 2359 passed, 6 skipped, 0 failed, 22.6 s. Baseline 2327 passed / 6 skipped; +32 new tests.
- Mutation checks (break, see a test fail, restore; 16 of 16 caught): stop-list skip; missing-seq_protein accounting; seq_protein hash verification; KO quarantined skip; KO missing-from-map skip; null kos skip; checkpoint-after-sink order; export total reconciliation; unrequested-document refusal; CDM sequence hash verification; resume skip of checkpointed shard; sink entity/content dedupe; export sorted/unique check; export_id/manifest verification; ledger-to-export binding; excluded-id drops all its rows. (First attempt of the harness lacked HOME and reported false catches; it was fixed and rerun.)

## caveats
- SMOKE RECORD LACKS the BERDL shapes. `kbase.genomes.functional_annotation_rast` and `kbase.genomes.protein` are not in the poplar record. The strict BERDL fake uses the columns from the 2026-11-21 measurement note (KBUtilLib agent-io/prds/clearinghouse-relationship-layer-v1/research/albert-measurements-20261121.md, M6): `protein(protein_id, hash, description, evidence_for_existence, length, sequence)` and `functional_annotation_rast(protein_hash, functional_annotation)`. Unverified against the live tables. The record also has no `seq_protein` sequences beyond 60 characters.
- Fixture `_id`s: the record shows only the first 60 residues of sequences, so for the two long proteins the fixture `_id` (and bakta `locus`) is the sha256 of the preview sequence, not the record's `_id`. The third seq_protein example (42 residues, complete) keeps the record's real `_id` 7d63c3e9...; a test asserts it. All other fields are copied verbatim. Documents marked SYNTHETIC (stop-listed bakta product, KO K00243, a protein with no rast2 function) are built to reach branches the sample did not.
- alias_id is stored VERBATIM as the source mints it (`CDM:prot-...`, `UniRef90_...`, `UPI...`). `ALIAS_DISPLAY_PREFIXES` would then display `CDM:CDM:prot-...`; if the intent is the bare id, one line in `_Collector.add_alias` callers changes.
- Alias sources used: uniref90 from psc.uniref90_id; uniref50 from psc.uniref50_id and pscc.uniref50_id (both kept if they differ); uniparc from ups.uniparc_id. `ips.uniref90_id` is not read (the task named psc/pscc/ups). protein_md5 from `aa_hexdigest` is accepted as a non-empty string (the schema declares no pattern for it).
- The stop-list is applied to all four function sources (the prompt states it for any function text).
- KO function entities are not re-emitted: W1's map carries only standardized text, and W1's own batch creates those entities. If W1 is not loaded, `register_links` refuses the orphan.
- CDM-RAST proteins absent from the export: the loader loads them only for hashes the caller passes (`extra_cdm_hashes`); enumerating CDM proteins outside the export is out of scope, since membership comes only from the frozen export. Within a shard the CDM query is by that shard's hashes (`IN` lists), which relies on the BERDL table being usable for batched hash lookups; no live check was possible.
- `PymongoReader` is an untested-against-live thin adapter (`estimated_document_count` for the reconcile, so the count is collection metadata, not a scan).
- Method identity pins `source_dataset` to the export id: a new export means new method names under the lw-1 contract. The run counts live in the local ledger (`ProteinLoadLedger`) and the run report, not in the lw-1 delivery execution ledger (this loader writes through `register*`, not shard delivery).
- A failed export leaves its partial shard files but no manifest (never read); a later export needs an empty directory.
