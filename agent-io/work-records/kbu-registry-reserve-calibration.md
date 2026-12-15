# GPU reserve calibration

Base `22b7d9f` matched the dispatch description. The 13 default-batch peaks
come from the supplied r2 measurements attributed to report `8cffc9c`.
Verification was offline. No GPU measurements were repeated.

The measured floor raises ProtT5 from 7 to 10 GiB, ESM2 15B from 33 to
34 GiB and ESMC 6B from 28 to 29 GiB. A comparison against the base
evidence confirmed that only these rows' reserves and basis strings changed.
Private smoke estimates and all batch limits remain intact.

## Verification

Used CPython 3.12.3 with NumPy 2.5.4 and pytest 9.2.0, with the worktree
source on PYTHONPATH and separate temporary directories for each phase.

```sh
timeout 540 "$py" -m pytest -q -rA -p no:cacheprovider --basetemp="$TMPDIR/$phase-tmp" tests/embeddings tests/external/test_prott5_utils.py
```

| Phase | Passed | Failed | Skipped | Exit |
| --- | ---: | ---: | ---: | ---: |
| Base | 177 | 1 | 13 | 1 |
| Branch | 181 | 1 | 13 | 1 |

The cached baseline listed no failures in scope. Both runs failed only
`tests/embeddings/test_genslm_esmc.py::test_transformers_5_refused`
because missing Torch triggered the dependency check before the expected
Transformers version error. All 177 passing base node IDs passed again.
The four new tests cover the recorded peaks, basis selection, absent
evidence, and a tie plus an artificially high private peak.
