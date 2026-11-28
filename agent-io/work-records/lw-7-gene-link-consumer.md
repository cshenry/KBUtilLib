# lw-7-gene-link-consumer

## task_id
lw-7-gene-link-consumer (PRD clearinghouse-link-waves-v1)

## branch
maestro/developer/clearinghouse-link-waves-lw-7-gene-link-consumer (base 34135ad)

## commit_shas
- 89781571 feat: W4 delivery consumer and skani genome_x_genome adapter (full SHA: `git rev-parse` of the first commit on the branch)
- trailing commit: tests (delivery_id re-derivation test) + this record

## summary
Adds `clearinghouse_delivery_consumer.consume_delivery(cap, root)`: validates every file of a delivery, takes the namespace writer lock, prevalidates methods, entities, aliases and links against the UNION of delivery and committed rows (endpoints, methods, alias claims, committed key/metadata conflicts), then writes in order methods(+parameter_set) -> entities -> aliases -> links through `_register_methods`, `register`, `register_aliases`, `_register_links` (the in-lock bodies of the public verbs). The ledger is bound to namespace + manifest digest; a restart asks the lake (full key + semantic equality) what is missing and appends only that. `validate_delivery` gained `union_with_target` (skips only the two target-dependent checks). Adds `clearinghouse_skani_adapter.adapt_skani_rows` for `kbaseincubator.genome_clearhouse.skani_distances`.

## files_touched
- src/kbutillib/domains/kbase/berdl/clearinghouse_delivery_consumer.py (new)
- src/kbutillib/domains/kbase/berdl/clearinghouse_skani_adapter.py (new)
- src/kbutillib/domains/kbase/berdl/clearinghouse_delivery.py (union_with_target kwarg)
- tests/berdl/test_clearinghouse_delivery_consumer.py (new, 32 tests)
- tests/berdl/fixtures/skani_distances_live.json (new, LIVE)

## success_criteria_check
- Loads in order methods, entities, aliases, links: pass (load-order test on golden fixture).
- Refuses whole delivery before any write on each listed violation: pass (orphan, NULL link_key, bad coordinate, unknown method, result batch, committed conflicts, alias claims, tamper; asserts zero load calls and no ledger state).
- Resumes after mid-delivery failure without duplicates: pass (0 and 1 rows landed before failure; row counts equal the delivery).
- Passes lw-1 golden fixture: pass.
- Skani adapter from recorded live fixture, byte-ordered, AF swapped with endpoints, only unambiguously resolved existing genome entities: PARTIAL. See caveat 1: the live table has no alignment fractions.

## tests_run
- New file: 32 passed.
- Baseline command (exact): 2359 passed, 6 skipped, 0 failed (baseline 2327 passed; +32).
- Mutations (break guard, see test fail, restore): orphan endpoint, unknown method, result batch, link conflict vs committed, resume-from-ledger-not-lake, delivery_id re-derivation, both manifest-binding guards together, skani byte order, skani AF swap, self-hit, alias ambiguity: all FAILED a test as required. The bind-time manifest check alone is redundant with the pre-check (mutating it alone survives; both together fail).

## skani live fixture
Live, recorded 2026-11-28 off-pod via BerdlCapability.query, SELECT/DESCRIBE only. Query and the 9 picked (genome_id, source_catalog, db_name) triples are in the fixture's `query`; total_count 9 == rows pulled 9, has_more false; table had 12,038,333 rows. Schema: genome_id, source_catalog, kbdl_object_id, db_name, db_object_id varchar; n_hits integer; top_hit varchar; top_ani double; distances varchar (serialized JSON); run_at timestamp(6) tz.
Findings: `kbdl_object_id` is the CATALOG object (same for all genomes of a catalog+db), not a genome id. `distances` has three shapes: flat `{hit: distance}`, nested `{db_ref: {genome_id, distance, database}}` (n_hits is 0 on these rows), and `{}`. distance = 1 - ANI/100. Self-hits (distance 0.0) occur. Hit names like `GCF_x_genomic.fna` map to ncbi_assembly; `SAMD...` accessions and `spire_mag_*` have no alias source and stay unresolved.

## caveats
1. NO ALIGNMENT FRACTIONS in skani_distances. The genome_x_genome contract requires af_query/af_reference. The adapter does not invent them: it uses fractions carried on a hit object or from a caller `alignment_fractions` callable, else counts `missing_alignment_fraction` and emits nothing. Against the live table alone it emits zero rows. Needs a decision: an AF source (raw skani output) or relaxing the contract. AF swap is tested with injected fractions.
2. Skani version is not in the table; method is `skani@unknown/<db_name label>`, parameters `{"parameter_status":"unknown"}`, source pinned by sha256 of input rows unless run_metadata gives snapshot_id.
3. The consumer uses the underscore in-lock bodies of register_methods/register_links; the public verbs would self-deadlock on the held lock. Methods/aliases/links rows are stamped by those verbs (fresh batch id); entities keep the delivery's batch id.
4. An entity committed with a different standardizer_version for the same hash is refused (conservative semantic equality).
5. No CLI command added.
6. Fake lake (StrictLake) rejects undeclared tables/columns, wrong row columns, NULL link keys and non-SELECT statements.
