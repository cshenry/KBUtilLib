# Embedding v2 live acceptance on poplar

**Release gate passed in r3** at `3516d40`. The single Horizyn-1 call
returned at exact parity, and all 13 GPU reserves cover the measured peaks
plus 1 GiB. **end-to-end through KBDL: first deploy acceptance step**

## R3 evidence and scope

R3 carries forward the following sections from `8cffc9c` without repeating
the live probes. “Model rows” covers all 14 runner results on NFS4.
“DNA input and paired genes” covers the CDS paths and the D14.19 pairing
gate. “GenSLM-ESMC 300M saturation” supports concurrency 6. “Verification
and cleanup” records the r2 targeted suite. The historical results below
retain the reserves and verdict in effect at the time.

### Horizyn-1 CPU FP32 parity

One foreground `run_compute_embeddings` call for `horizyn1` **returned**
in **3,452.037 s** under a 10,800 s limit (exit 0). The NFS4 EmbeddingSet
contained **175 × 512** finite FP32 values in pinned harness order, with
all 175 proteins embedded. Wall time covers the runner call only.

The science interpreter used four Torch threads, a 1,000-residue cap,
the default 4,096-unit batch budget, and the registry-pinned checkpoint
and ProtT5 revision. KBDLHorizyn’s own `encode_targets` received the same
175 × 1,024 pooled ProtT5 matrix captured at the library encoder input.
Across all 175 CPU FP32 outputs, **max |Δ| = 0.0** (PASS, exit 0).

### GPU reserves after amendment E

Each row passes when the r2 peak plus 1 GiB is at most the registry
reserve at `3516d40`. R3 used no GPU. All values are in GiB.

| Model | R2 peak | Peak + 1 | Reserve | Gate |
| --- | ---: | ---: | ---: | --- |
| `esm2_8m` | 0.750 | 1.750 | 5 | PASS |
| `esm2_35m` | 0.925 | 1.925 | 5 | PASS |
| `esm2_150m` | 1.580 | 2.580 | 6 | PASS |
| `esm2_650m` | 3.948 | 4.948 | 12 | PASS |
| `esm2_3b` | 13.706 | 14.706 | 26 | PASS |
| `esm2_15b` | 32.057 | 33.057 | 34 | PASS |
| `esmc_300m` | 1.880 | 2.880 | 6 | PASS |
| `esmc_600m` | 3.031 | 4.031 | 7 | PASS |
| `esmc_6b` | 27.659 | 28.659 | 29 | PASS |
| `prott5` | 8.571 | 9.571 | 10 | PASS |
| `genslm_esmc_300m` | 1.131 | 2.131 | 4 | PASS |
| `genslm_esmc_600m` | 1.793 | 2.793 | 5 | PASS |
| `genslm_esmc_6b` | 15.177 | 16.177 | 32 | PASS |

### R3 verification and cleanup

The targeted embedding and ProtT5 utility suite on the unchanged source
had 208 passes, 9 skips and 1 failure (exit 1). The failing case,
`test_private_permissions_and_resolved_blobs[488]`, was absent from the
cached failure list. The run’s umask of 077 stripped group permissions
from its 0750 fixture. That case passed alone with umask 022 (exit 0).
No test or source changed. R3 deleted every EmbeddingSet it created,
verified the NFS4 output directory was absent, and removed both temporary
matrices. Only this report changed.

## Historical r1 and r2 results

**Release gate failed in r2.**

Source measured at `b63f35d`. The first commit, `b3368a2`, copied the
ordered eight public E. coli K-12 MG1655 genes byte-for-byte from r1.
All eight CDSs translated to the recorded proteins under genetic code 11.
The real-protein runs used the first eight accessions in the pinned Horizyn
harness. The registry advertised 14 keys and `BLOCKED_MODELS` was empty.

## Model rows

All attempts used the normal runner and NFS4 destinations. Shape indicates
that the runner returned and the harness validated order, FP32 shape,
finiteness, and the embedded count. Wall seconds include the runner call
and validation. The numeral after `cuda:0` is the physical H100 NVL index.
Free MiB was read before each attempt with `nvidia-smi`. The peak probe called
`torch.cuda.reset_peak_memory_stats` before model load and sampled
`torch.cuda.max_memory_allocated` after a single synthetic
4,096-unit batch, including specials. The batch divided units evenly among
the fewest sequences permitted by each model’s per-sequence limit.
The ProtT5 probe used one 4,095-residue sequence plus one special token.
The reserve gate is peak + 1 GiB ≤ reserve.
A launcher in task scratch supplied the checkout and measured CUDA peaks
inside the runner child. The science interpreter remained read-only.

| Key | r1 protein result and wall s | r2 protein result | Shape / expected width | Device / physical card | Wall s | Free MiB | Reserve GiB | Peak GiB / result | Peak free MiB / card |
| --- | --- | --- | --- | --- | ---: | ---: | ---: | --- | --- |
| `esm2_8m` | FAIL (NFS cleanup), 10.488 s | PASS | 8 × 320 / 320 | cuda:0 / 1 | 8.989 | 47638 | 5 | 0.750 / PASS | 47966 / 1 |
| `esm2_35m` | FAIL (NFS cleanup), 24.121 s | PASS | 8 × 480 / 480 | cuda:0 / 0 | 14.588 | 55180 | 5 | 0.925 / PASS | 48194 / 1 |
| `esm2_150m` | FAIL (NFS cleanup), 94.557 s | PASS | 8 × 640 / 640 | cuda:0 / 0 | 22.381 | 48118 | 6 | 1.580 / PASS | 47638 / 1 |
| `esm2_650m` | FAIL (NFS cleanup), 242.199 s | PASS | 8 × 1280 / 1280 | cuda:0 / 0 | 49.406 | 48118 | 12 | 3.948 / PASS | 48118 / 0 |
| `esm2_3b` | FAIL (540 s timeout), 540.000 s | PASS | 8 × 2560 / 2560 | cuda:0 / 0 | 112.484 | 48118 | 26 | 13.706 / PASS | 61484 / 0 |
| `esm2_15b` | FAIL (540 s timeout), 540.000 s | PASS | 8 × 5120 / 5120 | cuda:0 / 0 | 271.088 | 50982 | 33 | 32.057 / FAIL | 49702 / 0 |
| `esmc_300m` | FAIL (NFS cleanup), 232.570 s | PASS | 8 × 960 / 960 | cuda:0 / 0 | 74.690 | 49702 | 6 | 1.880 / PASS | 49702 / 0 |
| `esmc_600m` | FAIL (NFS cleanup), 130.823 s | PASS | 8 × 1152 / 1152 | cuda:0 / 1 | 79.110 | 48356 | 7 | 3.031 / PASS | 47402 / 1 |
| `esmc_6b` | FAIL (540 s timeout), 540.000 s | PASS | 8 × 2560 / 2560 | cuda:0 / 0 | 311.242 | 51702 | 28 | 27.659 / FAIL | 55494 / 1 |
| `prott5` | FAIL (NFS cleanup), 10.987 s | PASS | 8 × 1024 / 1024 | cuda:0 / 1 | 10.574 | 55494 | 7 | 8.571 / FAIL | 55494 / 1 |
| `horizyn1` | FAIL (NFS cleanup), 179.417 s | PASS | 8 × 512 / 512 | cpu | 136.421 | — | 5 | — (CPU) | — |
| `genslm_esmc_300m` | BLOCKED (private preflight), 0.027 s | PASS | 8 × 960 / 960 | cuda:0 / 0 | 219.333 | 53988 | 4 | 1.131 / PASS | 55494 / 1 |
| `genslm_esmc_600m` | BLOCKED (private preflight), 0.013 s | PASS | 8 × 1152 / 1152 | cuda:0 / 0 | 23.435 | 49330 | 5 | 1.793 / PASS | 55494 / 1 |
| `genslm_esmc_6b` | BLOCKED (private preflight), 0.015 s | PASS | 8 × 2560 / 2560 | cuda:0 / 1 | 42.273 | 47012 | 32 | 15.177 / PASS | 50266 / 1 |

GPU peak plus the required headroom exceeded the reserve for `esm2_15b` (33.057 GiB required, 33 GiB reserved), `esmc_6b` (28.659 GiB required, 28 GiB reserved), `prott5` (9.571 GiB required, 7 GiB reserved).

The science interpreter used Torch 2.4.0+cu121 and Transformers
4.44.2. ESM-C used Torch 2.7.1+cu128 and Transformers 5.16.0.
GenSLM-ESMC used Torch 2.7.1+cu128 and Transformers 4.50.3.
Each private model attempt used the runner subprocess and retained only
its structured category on failure. The run was offline with no token.

## DNA input and paired genes

| Key and modality | r1 result | r2 result | Shape | Device / physical card | Wall s | Free MiB |
| --- | --- | --- | --- | --- | ---: | ---: |
| `esm2_8m` translated | FAIL (NFS cleanup) | PASS | 8 × 320 | cpu | 12.573 | — |
| `genslm_esmc_300m` cds | BLOCKED (private preflight) | PASS | 8 × 960 | cuda:0 / 1 | 24.511 | 56792 |
| `genslm_esmc_600m` cds | BLOCKED (private preflight) | PASS | 8 × 1152 | cuda:0 / 0 | 144.636 | 49540 |
| `genslm_esmc_6b` cds | BLOCKED (private preflight) | PASS | 8 × 2560 | cuda:0 / 0 | 34.787 | 48700 |
| `genslm_esmc_600m` aa | BLOCKED (private preflight) | PASS | 8 × 1152 | cuda:0 / 0 | 27.501 | 48628 |

D14.19 pairing gate **PASS**. Mean diagonal was
0.99312134 and mean off-diagonal was 0.78917086.
Rows compare each CDS vector against the eight amino-acid vectors.
Rank is one plus the number of amino-acid vectors with a strictly higher cosine.

| Gene | Paired cosine | Best other-gene cosine | Paired rank |
| --- | ---: | ---: | ---: |
| `511145.183_0` | 0.99922440 | 0.86843240 | 1 |
| `511145.183_1` | 0.99658231 | 0.85483557 | 1 |
| `511145.183_2` | 0.99603717 | 0.82801365 | 1 |
| `511145.183_3` | 0.99334907 | 0.81983248 | 1 |
| `511145.183_4` | 0.99325842 | 0.80256408 | 1 |
| `511145.183_5` | 0.98679612 | 0.82046461 | 1 |
| `511145.183_6` | 0.99260871 | 0.84530298 | 1 |
| `511145.183_7` | 0.98711456 | 0.86031222 | 1 |

Full cosine matrix in fixture order, with CDS rows and amino-acid columns.

```text
0.99922440 0.86358166 0.78179177 0.81525690 0.80107702 0.79588199 0.74146604 0.86843240
0.85483557 0.99658231 0.77380909 0.79862017 0.76347890 0.80765898 0.71620027 0.84070320
0.78011082 0.78773147 0.99603717 0.76672744 0.82801365 0.81408668 0.81986982 0.82208987
0.78763203 0.77950072 0.73127056 0.99334907 0.72701093 0.76248502 0.68292679 0.81983248
0.78707392 0.76625332 0.80256408 0.74106261 0.99325842 0.76390317 0.70571058 0.78086822
0.78009113 0.81064962 0.78843797 0.78526847 0.76538220 0.98679612 0.77651169 0.82046461
0.75984760 0.75821173 0.84530298 0.74247358 0.76353508 0.83809296 0.99260871 0.82310845
0.86031222 0.83858468 0.78635487 0.83548987 0.77914505 0.80438586 0.75239918 0.98711456
```

## Horizyn-1 CPU FP32 parity

R1 reached zero max absolute difference through reopened shards. Its single
runner call timed out. R2 made one runner call on the pinned 175 accessions.
The runner used four Torch threads and a 1,000-residue cap. The parity
probe was configured to give the KBDL target encoder the same pooled
ProtT5 input as the library target encoder.

The single R2 runner call hit the 3,600-second foreground timeout (exit 124)
before returning an EmbeddingSet. The R2 shape and max |Δ| are unavailable.

## GenSLM-ESMC 300M saturation

R1 was blocked before admission at all four concurrency levels. R2 used
one physical card and an 80 GiB ledger budget. Each call used 1,000
seeded synthetic proteins with lengths from 250 to 350 residues.
Throughput divides the total number of completed sequences by elapsed
wall time. Peak reservations were observed under the ledger lock.

| Concurrent calls | Card | Free MiB | R2 result | Wall s | Completed sequences | Aggregate seq/s | Peak reserved GiB |
| ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: |
| 1 | 0 | 54468 | PASS | 25.260 | 1000 | 39.589 | 4 |
| 2 | 0 | 50020 | PASS | 26.578 | 2000 | 75.251 | 8 |
| 4 | 0 | 50020 | PASS | 35.390 | 4000 | 113.026 | 16 |
| 6 | 0 | 50020 | PASS | 40.244 | 6000 | 149.090 | 24 |

Free memory was below 60 GiB at each tested concurrency.

Recommended `KBDL_JOB_CONCURRENCY_KBDLComputeEmbeddings` is **6**
using the smallest measured concurrency within 10% of best throughput.

## KBDL client

**end-to-end through KBDL: first deploy acceptance step**

The granted runtimes lacked FastAPI and Uvicorn. Inline input, automatic
upload, member download, and the cross-owner ACL check remain unverified.

## Verification and cleanup

- The r2 targeted embedding and ProtT5 utility suite exited 0 in the science interpreter with 205 passed and 9 skipped.
  The targeted run introduced no failing node IDs against the cached
  KBUtilLib baseline. The full suite was outside this targeted comparison.
- The fixture identity, table-11 translation, and paired cosine checks exited 0.
- The report and ordered input fixture are the only tracked changes.
- I removed all task-created EmbeddingSets, including all serve-only
  publications and staging remnants, and verified the task output directory was absent.
  I also removed the temporary paired embedding matrices after computing the cosines.

## Reconciliation with the dispatch

- The dispatch describes the full eight-by-eight pairing and also repeats
  earlier per-gene pass wording. D14.19 governs the release gate. The
  table retains the per-gene cosines and ranks when vectors are available.
- The supplied baseline cache governs regression comparison. The
  fixture and report introduce no executable changes.
- The science interpreter lacked pytest and jsonschema. I supplied them
  from task scratch. The runner clears inherited Python search paths, so
  the scratch launcher supplied the checkout to child processes.
- The two throwaway runtimes already satisfied the model package pins.
  I installed the checkout editable with uv and kept those pins.
- The first three CUDA peak probes stopped before model load because the
  scratch launcher reset counters before initializing CUDA. I corrected
  the launcher and measured those three batches on the next attempt.
