# Embedding v2 smoke on poplar

All 13 pinned model snapshots and the Horizyn-1 checkpoint were present. The JSON records the pinned identifiers, file names and sizes, and per-row measurements.

The dispatch described native ESM-C as untested. The repository already records a CPU load of ESM-C 300M at revision `e4bac860f0c502cd80f3aeac3d0ce6524c6627cb` with the explicit class in Transformers 5.22.1. This run uses the dispatch pins, AutoModel, and Transformers 5.16.0. See [the earlier smoke](embedding-dependency-smoke.md).

## 8. Crash probe

The venv-450 Python child set both RLIMIT_CORE limits to zero, then aborted with SIGABRT (return code −6). Its parent verified the signal and exited 0. There was no core file in the worktree or in the readable, empty systemd-coredump directory. `coredumpctl` was unavailable. The kernel core pattern was `core`. No readable systemd-coredump Storage setting was found. The inherited soft limit was zero and the hard limit was unlimited. The relative kernel pattern permits a crashing process with a nonzero limit to leave a core in its working directory. The follow-up child observed both core limits at zero, dumpability at zero, and a private local working directory with mode 700 before importing PyTorch or Transformers. The kernel pattern still read `core`. The clarified gate is **crash policy: pass under child rules (D14.3 as clarified 2026-12-03)**.

## Interpreters

| Environment | Python | torch | CUDA build | transformers | safetensors | sentencepiece |
|---|---|---|---|---|---|---|
| venv_450 | 3.11.15 | 2.7.1+cu128 | 12.8 | 4.50.3 | 0.8.0 | 0.2.3 |
| venv_5x | 3.11.15 | 2.7.1+cpu | — | 5.16.0 | 0.8.0 | 0.2.3 |
| science | 3.11.15 | 2.4.0+cu121 | 12.1 | 4.44.2 | 0.8.0 | 0.2.2 |

## Measurements

Each public encoder was evaluated on CPU in inference mode with four PyTorch threads. Public Hugging Face loads used the pinned revisions, local files only, and disabled remote code. Hidden-state equality compares byte views. The Horizyn target-encoder probe used seed 0 for the four input vectors.

1. GenSLM-ESMC 300M in venv-450 (FP32 CPU, offline) recorded **pass**. See the private measurements below.
2. GenSLM-ESMC 300M in venv-5x (FP32 CPU, offline) recorded **pass**. The all-NaN check returned `False` for protein and `False` for codon hidden states.
3. ESM-C 300M in venv-5x instantiated `transformers.models.esmc.modeling_esmc.EsmcModel`. Bitwise equality of the final hidden state was `True`. All three staged configs were checked. Their widths and layer counts appear below.
4. ESM2 and ProtT5 ran in the science interpreter with MKV and M K V, respectively.
5. Horizyn-1 in the science interpreter. Embedding dimension `512`. The four seeded target-encoder output norms were `[1.0, 0.9999999403953552, 1.0, 0.9999999403953552]`.
6. GenSLM-ESMC 6B in venv-450 (FP32) recorded **pass** on the H100 benchmark. The recommended budget is **4096 padded tokens per batch**.
7. SHA-256 digests for the staged private Python files and the Horizyn-1 checkpoint are in the JSON.

| CPU row | Environment | Result | Hidden states | Width | Max input | Special tokens (position / ID / token) |
|---|---|---|---:|---:|---:|---|
| genslm_esmc_300m | venv_450 | pass | 30 | 960 | 2046 (tokenizer) | Protein 0 / 0 / `<cls>`, 4 / 2 / `<eos>`. Codon 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| genslm_esmc_600m | venv_450 | pass | 36 | 1152 | 2046 (tokenizer) | Protein 0 / 0 / `<cls>`, 4 / 2 / `<eos>`. Codon 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| genslm_esmc_6b | venv_450 | pass | 80 | 2560 | 2046 (tokenizer) | Protein 0 / 0 / `<cls>`, 4 / 2 / `<eos>`. Codon 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esmc_300m | venv_5x | pass | 31 | 960 | 2046 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esmc_600m | venv_5x | pass | 37 | 1152 | 2046 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esmc_6b | venv_5x | pass | 81 | 2560 | 2046 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esm2_8m | science | pass | 7 | 320 | 1024 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esm2_35m | science | pass | 13 | 480 | 1024 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esm2_150m | science | pass | 31 | 640 | 1024 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esm2_650m | science | pass | 34 | 1280 | 1024 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esm2_3b | science | pass | 37 | 2560 | 1024 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| esm2_15b | science | pass | 49 | 5120 | 1024 | 0 / 0 / `<cls>`, 4 / 2 / `<eos>` |
| prott5 | science | pass | 25 | 1024 | — | 3 / 1 / `</s>` |
| horizyn1 | science | pass | — | 512 | — | — |

Max input is the configured `max_position_embeddings` minus measured special tokens where both values exist. The forward probes used short inputs. The staged ProtT5 config supplies no such limit. Horizyn takes a 1024-dimensional vector. ESM2 initialized an unused pooler because the checkpoints supply masked-language-model weights. Measurements use the sequence hidden states. ESM2 15B reached the 540-second timeout on the first attempt (exit 124) and completed on a retry of the same pinned CPU probe (exit 0).


## Private measurements

The private rows used the pinned entries in the JSON, local files only, and trusted cached remote code. CPU probes used four PyTorch threads. Environment names refer to the interpreter and package versions in the table above. Both smoke venvs required einops 0.8.2 for the private model imports.

Both 300M modes returned 30 hidden states. Python index 24 had width 960. The mode-specific IDs and masks drove the forward calls. Passing `output_hidden_states=True` was rejected with TypeError. Forward hooks matched all returned protein states to block outputs in order, starting at index 0. All three GenSLM configs omit `max_position_embeddings`, so the model-config calculation is unavailable. Each tokenizer advertises 2,048 tokens, which leaves 2,046 input residues or codons after the two specials.

| Mode | Text | IDs | Decoded tokens |
|---|---|---|---|
| Protein | `MKV` | `[0, 20, 15, 7, 2]` | `<cls>` `M` `K` `V` `<eos>` |
| Codon | `ATG AAA GTG` | `[0, 38, 44, 39, 2]` | `<cls>` `ATG` `AAA` `GTG` `<eos>` |

Both spaced and contiguous text produced the same tokens in all three codon examples. The tokenizer matched the expected 64 IDs in 33–96.

| Input form | Text | IDs | Decoded tokens |
|---|---|---|---|
| Unspaced | `ATGAAAGTG` | `[0, 38, 44, 39, 2]` | `<cls>` `ATG` `AAA` `GTG` `<eos>` |
| Spaced | `ATG AAA GTG` | `[0, 38, 44, 39, 2]` | `<cls>` `ATG` `AAA` `GTG` `<eos>` |
| Unspaced | `TTTGCTTGG` | `[0, 79, 55, 83, 2]` | `<cls>` `TTT` `GCT` `TGG` `<eos>` |
| Spaced | `TTT GCT TGG` | `[0, 79, 55, 83, 2]` | `<cls>` `TTT` `GCT` `TGG` `<eos>` |
| Unspaced | `GACCCTTAC` | `[0, 36, 81, 63, 2]` | `<cls>` `GAC` `CCT` `TAC` `<eos>` |
| Spaced | `GAC CCT TAC` | `[0, 36, 81, 63, 2]` | `<cls>` `GAC` `CCT` `TAC` `<eos>` |

The gene probes used annotated CDS/protein pairs from the E. coli K-12 MG1655 RefSeq chromosome NC_000913.3 (assembly GCF_000005845.2). Each vector is the mean across non-special residues or codons at hidden-state index 24, omitting the terminal stop codon. Best other is the maximum over both modes and both other genes.

| Gene | RefSeq protein | Matched cosine | Best other cosine | Both vectors finite |
|---|---|---:|---:|---|
| thrA | NP_414543.1 | 0.994795 | 0.842507 | True |
| thrB | NP_414544.1 | 0.999398 | 0.842507 | True |
| thrC | NP_414545.1 | 0.996630 | 0.839584 | True |

Free bytes at GPU selection were device 0 = 80,779,018,240, device 1 = 76,727,386,112.

The benchmark used device 0 (NVIDIA H100 NVL). For each budget, it processed 1,000 seeded synthetic proteins (median 299 residues) in length-sorted batches, with one warm-up batch. The budget counts padded input tokens including specials. Throughput includes tokenization, device transfer and forward inference. Peak allocated bytes include the resident model.

| Padded token budget | Peak allocated bytes | Sequences/s |
|---:|---:|---:|
| 1024 | 27,547,491,328 | 7.792 |
| 2048 | 29,236,626,432 | 8.270 |
| 4096 | 32,613,073,920 | 8.403 |

## Verification

`timeout 540 .task-venv/bin/python -m pytest -q -p no:cacheprovider --basetemp "$MAESTRO_TASK_SCRATCH/pytest" tests/external/test_prott5_utils.py tests/models_and_analyses/test_layering.py tests/test_python_floor_syntax.py` exited 0 with 20 passed and 2 skipped. The targeted run produced no failing node IDs to compare with the cached `build-baselines/kbutillib.json`. The full suite was not run.

The private follow-up reran the same command with `PYTHONPATH="$PWD/src"` in the task venv. It exited 0 with 20 passed and 2 skipped, with no failing node IDs against the cached baseline.

## Hypothesis checks

The 6B verdict uses the measured token-budget trend at a fixed depth of 80 blocks. The benchmark did not vary layer count.

- **AGREES**. GenSLM-ESMC 300M loads offline in Transformers 4.50.3.
- **AGREES**. GenSLM forward accepts mode-specific IDs and masks and rejects output_hidden_states.
- **AGREES**. GenSLM codons are uppercase triplets with IDs 33–96.
- **AGREES**. GenSLM places `<cls>` first and `<eos>` last in both modes.
- **AGREES**. GenSLM has 30 hidden states with block k at index k−1 and no embedding-layer entry.
- **AGREES**. GenSLM real-gene vectors are finite and every matched pair is closer than any cross-gene pair.
- **DISAGREES**. GenSLM 300M fails to load or produces all-NaN output under Transformers 5.16.0.
- **AGREES**. GenSLM 6B activation memory scales with layers and tokens.
- **AGREES**. ESM-C 300m config width and layer count equal (960, 30).
- **AGREES**. ESM-C 600m config width and layer count equal (1152, 36).
- **AGREES**. ESM-C 6b config width and layer count equal (2560, 80).
- **AGREES**. ESM-C 300M uses native transformers EsmcModel.
- **AGREES**. ESM-C 300M final hidden state is bitwise equal to last_hidden_state.
- **AGREES**. ESM-C 300M has cls ID 0 at position 0 and eos ID 2 at position 4.
- **AGREES**. ESM2 8M wraps MKV in `<cls>` and `<eos>`.
- **AGREES**. ESM2 8M has width 320.
- **AGREES**. ESM2 8M has 7 hidden states.
- **AGREES**. ProtT5 has only a trailing `</s>` for M K V.
- **AGREES**. ProtT5 has width 1024.
- **AGREES**. Horizyn-1 has embedding_dim 512.
- **AGREES**. Horizyn-1 row norms equal 1.0 within 1e-6.
- **AGREES**. Horizyn-1 checkpoint matches the staged SHA-256.
- **AGREES**. GenSLM modeling.py matches the quoted SHA-256 at all three sizes.
- **AGREES**. GenSLM configuration.py matches the quoted SHA-256 at all three sizes.
- **AGREES**. RLIMIT_CORE=0 prevents a core file in the abort probe.
