# vault_shard fixtures (lw-17)

`vault-fixture-rows.json` is copied byte-for-byte from
`KBERDL/agent-io/prds/clearinghouse-link-waves-v1/research/vault-fixture-rows.json`
(measured 2026-12-01 on poplar by `vault-parquet-followup.md`, section H): 100 rows,
20 each from the vault's `proteins/`, `rast/`, `kofam_stack/`, `bakta/` and
`protein_sources/` stacks, copied verbatim from the Parquet files. Sequences are
cut to 60 characters; `_sequence_full_length` records the real length.

Consequences the tests handle (see `tests/berdl/vault_shard_fixture.py`):

* only the four fixture proteins whose full length is <= 60 carry their whole
  sequence, so only they pass the sha256 check and can be loaded;
* the annotation rows were sampled independently of the protein rows, so a real
  annotation row is given the hash of a real fixture protein (`rekey`): the
  payload is unchanged, only the key is;
* the vault has no fixture row with a non-hex `kofam_stack` key; the tests give a
  real kofam row the key `gene_9`, the form the vault follow-up reports.

The W1 term -> function map used by the tests is test-authored: its KO and COG
function texts are the KEGG KO list and NCBI COG definitions pinned in the same
`research/` directory; the GO and EC labels are test data.
