# lw-13-optional-af

branch: maestro/developer/clearinghouse-link-waves-lw-13-optional-af (base 5d4f929)

## Decision (Chris, 2026-11-28 23:22 CST, verbatim)
"Let's make the fractions optional... We will eventually rerun the SKANIs, in which case we may just wipe and rebuild the genome-genome table."

## Summary
genome_x_genome metadata: `ani` and `original_orientation` required; `af_query`/`af_reference` optional, both or neither (exactly one is refused, naming the row and the rule). "Present" means the key exists: null or "" is present and fails the decimal-string check (agreed with the KBDL producer validator). Present fractions stay decimal strings, relative to the canonical endpoints and swapped with them. delivery_schema_version stays 1; golden fixture delivery_v1 untouched. The skani adapter now emits rows without fraction keys when no source supplies fractions and counts them as `rows_without_alignment_fraction` (renamed from `missing_alignment_fraction`); supplied fractions behave as before.

## Files
- src/kbutillib/domains/kbase/berdl/clearinghouse_links.py
- src/kbutillib/domains/kbase/berdl/clearinghouse_skani_adapter.py
- tests/berdl/test_clearinghouse_links.py
- tests/berdl/test_clearinghouse_delivery_consumer.py

## Tests
Baseline command from the task: 2400 passed, 6 skipped, 1 failed (the known test_dataset_publish skani_distances.md README, not touched). Mutation: changing the one-of guard to never fire made 2 tests fail; restored.

## Caveats
No existing row/test relied on the old counter name beyond the one rewritten.
