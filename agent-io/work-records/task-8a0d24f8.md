# Horizyn-1 embedding backend

Task `task-8a0d24f8` on `maestro/developer/kbu-backend-horizyn`, based on `3685591`.

The shared driver runs the attested ProtT5 revision, releases its resident model, then sends finite CPU-pooled rows to Horizyn's target encoder in batches of up to 4,096. The result preserves skipped positions and reasons and records each stage's revision and compute dtype. The driver verifies the Horizyn artifact digest before loading.

## Verification

- The science interpreter ran `timeout 540 .../bin/python -m pytest -q -rs -p no:cacheprovider --basetemp "$TMPDIR/embedding-tests" tests/embeddings` with exit code 0. The targeted suite had 155 passed and 5 skipped, with no failing node IDs against `build-baselines/kbutillib.json`.
- With live tests enabled, the same interpreter ran `tests/embeddings/test_live_models.py::test_horizyn_matches_kbdl_cpu_fp32` with exit code 0 and one skip because `kbdl_service` is not importable in that interpreter. The eight-protein parity result remains unverified.
- A direct CPU fp32 smoke check verified the staged checkpoint with `verify_staging` and encoded a synthetic 1,024-wide input. The result was finite, 512-wide and unit norm within `1e-6`. The command exited 0.
- The initial attempt with the smoke interpreter exited 2 during collection because it lacked `pydantic`. Verification used the science interpreter with pytest and jsonschema available from task scratch.

## Reconciliation

- The base registry already supplied the identity gate, checkpoint verification, runtime requirement and layer refusal. The backend reuses those contracts.
- The base has no `check-runtime` command. The signed taskplan assigns that command to `kbu-runner-cli`; the existing `horizyn` package declaration remains available to that task.
