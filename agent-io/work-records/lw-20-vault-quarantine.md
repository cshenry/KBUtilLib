# lw-20-vault-quarantine

PRD clearinghouse-link-waves-v1, wave W3 stage 1. Chris's decision, 2026-12-26: quarantine bad rows (Miles continuation 422, option b).

- Branch `maestro/developer/clearinghouse-link-waves-lw-20-vault-quarantine`, base main 230f781. Commits: a176243 (feature), a954fd0 (review fixes), this record.
- `transform_vault_shard(max_quarantined=10)` / `kbu clearinghouse vault-shard --max-quarantined`: a protein whose sequence does not hash to its key (or whose KBUtilLib entity_hash differs) is left out with its aliases and links and listed in `vault-shard.json` `quarantined_proteins`. One over the limit refuses the shard, after the whole proteins/ shard is read, so the error gives the full count.
- Still fatal: empty or null sequence, null size, non-hex key, two different good sequences under one hash.
- A clean shard's parquet files and delivery.json are byte-identical to base (reviewer, five fixture variants). Only vault-shard.json gains `quarantined_proteins`; the 162 shards built before this change do not have the key.
- Tests: 88 passed in the vault and staged-ingest files. tests/berdl, cli, interfaces and clearinghouse_explorer were run before the review fixes; their 11 failures (9 test_ontomap_cli without sqlalchemy, 2 test_council_cli) also fail on 230f781. 10/10 mutations caught before the review fixes.
- Review: maestro-reviewer PASS, no must-fix. 1 should-fix and 3 nits, all fixed.
- Not verified: no run on the real vault. The default limit of 10 is a guess until Miles reports counts (trigger e2b774e2).
