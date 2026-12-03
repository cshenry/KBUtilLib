DRAFT -- not approved for publication

# genome_clearhouse.genome_quality

One row per genome in the KBase genome clearinghouse, with its genome quality metrics.
This file set is a full snapshot of the lakehouse table `kbaseincubator.genome_clearhouse.genome_quality`,
pinned to the Iceberg snapshot id recorded in `MANIFEST.json` (`source.snapshot_id`).

## Columns to read first

- `released` (boolean). `true` means the genome is part of the released genome inventory.
  1,634,825 SPIRE metagenome bins that SPIRE itself did not release are kept in the table with `released = false`;
  they were flagged, not deleted, so nothing is lost. Count genomes with `released = true`.
- `source_catalog` (string). The collection the genome comes from.
- `gtdb_release` (string). For a genome drawn from GTDB, the GTDB release it came from (`r214`, `r220` or `r232`).
  It is not set for genomes from other sources.
- `model` (string). The method behind a genome's completeness and contamination values.
  GTDB genomes from `r220` and `r232` carry CheckM2 values (`gtdb_metadata_checkm2`).
  GTDB genomes from `r214` carry CheckM1 values (`gtdb_metadata_checkm1`), because GTDB published no CheckM2 values for that release.

## Units and known gaps

- `gc_content` is a fraction between 0 and 1, not a percent.
- SPIRE genomes have no `gc_content`: the column is null for every SPIRE row.
- `quality_score` can be negative for a heavily contaminated genome.

## Provenance and verification

The manifest lists every file with its SHA-256 (equal to its KBDL object id), size and row count,
and records the row count checked three ways at export time.
