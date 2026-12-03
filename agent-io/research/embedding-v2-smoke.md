# Embedding v2 smoke on poplar

All 13 pinned model snapshots and the Horizyn-1 checkpoint were present. The JSON records the pinned identifiers, file names and sizes, and per-row measurements.

The dispatch described native ESM-C as untested. The repository already records a CPU load of ESM-C 300M at revision `e4bac860f0c502cd80f3aeac3d0ce6524c6627cb` with the explicit class in Transformers 5.22.1. This run uses the dispatch pins, AutoModel, and Transformers 5.16.0. See [the earlier smoke](embedding-dependency-smoke.md).

## 8. Crash probe

The venv-450 Python child set both RLIMIT_CORE limits to zero, then aborted with SIGABRT (return code −6). Its parent verified the signal and exited 0. There was no core file in the worktree or in the readable, empty systemd-coredump directory. `coredumpctl` was unavailable. The kernel core pattern was `core`. No readable systemd-coredump Storage setting was found. The inherited soft limit was zero and the hard limit was unlimited. The relative kernel pattern permits a crashing process with a nonzero limit to leave a core in its working directory. The private-model gate returned **blocked: crash policy**.

## Interpreters

| Environment | Python | torch | CUDA build | transformers | safetensors | sentencepiece |
|---|---|---|---|---|---|---|
| venv_450 | 3.11.15 | 2.7.1+cu128 | 12.8 | 4.50.3 | 0.8.0 | 0.2.3 |
| venv_5x | 3.11.15 | 2.7.1+cpu | — | 5.16.0 | 0.8.0 | 0.2.3 |
| science | 3.11.15 | 2.4.0+cu121 | 12.1 | 4.44.2 | 0.8.0 | 0.2.2 |

## Measurements

Each public encoder was evaluated on CPU in inference mode with four PyTorch threads. Hugging Face loads used the pinned revisions, local files only, and disabled remote code. Hidden-state equality compares byte views. The Horizyn target-encoder probe used seed 0 for the four input vectors.

1. GenSLM-ESMC 300M in venv-450 was blocked by crash policy. The protein and codon tokenization, forward signature, layer indexing, and three real-gene comparisons are unmeasured.
2. The crash policy also blocked the 300M load and NaN check in venv-5x.
3. ESM-C 300M in venv-5x instantiated `transformers.models.esmc.modeling_esmc.EsmcModel`. Bitwise equality of the final hidden state was `True`. All three staged configs were checked. Their widths and layer counts appear below.
4. ESM2 and ProtT5 ran in the science interpreter with MKV and M K V, respectively.
5. Horizyn-1 in the science interpreter. Embedding dimension `512`. The four seeded target-encoder output norms were `[1.0, 0.9999999403953552, 1.0, 0.9999999403953552]`.
6. The crash policy blocked the GenSLM-ESMC 6B H100 benchmark. There is no measured token-budget recommendation.
7. SHA-256 digests for the staged private Python files and the Horizyn-1 checkpoint are in the JSON.

| CPU row | Environment | Result | Hidden states | Width | Max input | Special tokens (position / ID / token) |
|---|---|---|---:|---:|---:|---|
| genslm_esmc_300m | venv_450 | blocked: crash policy | — | — | — | — |
| genslm_esmc_600m | venv_450 | blocked: crash policy | — | — | — | — |
| genslm_esmc_6b | venv_450 | blocked: crash policy | — | — | — | — |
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


## Verification

`timeout 540 .task-venv/bin/python -m pytest -q -p no:cacheprovider --basetemp "$MAESTRO_TASK_SCRATCH/pytest" tests/external/test_prott5_utils.py tests/models_and_analyses/test_layering.py tests/test_python_floor_syntax.py` exited 0 with 20 passed and 2 skipped. The targeted run produced no failing node IDs to compare with the cached `build-baselines/kbutillib.json`. The full suite was not run.

## Hypothesis checks

- **UNTESTED**. GenSLM-ESMC 300M loads offline in Transformers 4.50.3.
- **UNTESTED**. GenSLM forward accepts mode-specific IDs and masks and rejects output_hidden_states.
- **UNTESTED**. GenSLM codons are uppercase triplets with IDs 33–96.
- **UNTESTED**. GenSLM places `<cls>` first and `<eos>` last in both modes.
- **UNTESTED**. GenSLM has 30 hidden states with block k at index k−1 and no embedding-layer entry.
- **UNTESTED**. GenSLM real-gene vectors are finite and every matched pair is closer than any cross-gene pair.
- **UNTESTED**. GenSLM 300M produces all-NaN output under Transformers 5.16.0.
- **UNTESTED**. GenSLM 6B activation memory scales with layers and tokens.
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
