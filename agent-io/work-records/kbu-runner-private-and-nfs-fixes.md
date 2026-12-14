# Embedding runner staging and private child home

Base source was `fe96772`. The embeddings history points to `091d85fe`, as expected from the dispatch correction to the original `147ac91` reference. The intervening change adds the `cds` argument to translation. The runner and set reader still had the mapping and shared-home behavior described in the task. The implementation follows D14.16's one-child-per-model rule and uses the amendment's per-child home in place of D6's shared directory.

The runner now owns its part sets until merge ends and closes them before removing staging. The reader closes mappings on partial validation failure and before removing an owned download directory. The writer validates and closes staged mappings before renaming the set, then maps the published files without repeating row validation. A retained vector view is valid only until its set is closed.

The private runtime uses a verified owner-only home for each child. The runner removes that home after the child exits or setup stops. Private cache verification failures use a path-free `PrivateModelError` with category `private_cache`.

## Verification

The cached `build-baselines/kbutillib.json` contains no known failing node IDs in the target files. I also ran the requested targeted comparison against base source, using the regression tests and revised private home assertion on both sides. The designated 5.x interpreter lacked pytest when invoked directly (exit 1). For both comparisons I ran that interpreter with an existing Python 3.11 pytest installation on `PYTHONPATH`. The initial Python 3.12 fallback comparison reported the pre-existing `tests/embeddings/test_genslm_esmc.py::test_transformers_5_refused` failure in that environment (exit 1). That fallback environment lacked Torch. The designated interpreter passed that test.

Commands below use `$PYTHON` for the designated interpreter and `$TMPDIR` for task scratch. The NFS opt-in used `KBU_EMBEDDINGS_NFS_CHECK_DIR` to select the NFS check directory on poplar (NFS4).

```sh
timeout 540 "$PYTHON" -m pytest -q -r fE --tb=short -p no:cacheprovider \
  --basetemp="$TMPDIR/base-suite" tests/embeddings tests/external/test_prott5_utils.py
timeout 540 "$PYTHON" -m pytest -q -r fE --tb=short -p no:cacheprovider \
  --basetemp="$TMPDIR/branch-suite" tests/embeddings tests/external/test_prott5_utils.py
timeout 540 "$PYTHON" -m pytest -v --tb=short -p no:cacheprovider \
  --basetemp="$TMPDIR/branch-runner" tests/embeddings/test_runner.py
timeout 540 "$PYTHON" -m pytest -q --tb=short -p no:cacheprovider \
  --basetemp="$TMPDIR/base-nfs" tests/embeddings/test_runner.py::test_merge_on_nfs
timeout 540 "$PYTHON" -m pytest -q --tb=short -p no:cacheprovider \
  --basetemp="$TMPDIR/branch-nfs" tests/embeddings/test_runner.py::test_merge_on_nfs
```

### Base targeted suite

Exit 1, with 195 passed and 9 skipped. The failing node IDs all come from the new regression coverage or the revised private home assertion.

```text
FAILED tests/embeddings/test_runner.py::test_private_cache_and_crash_controls
FAILED tests/embeddings/test_runner.py::test_merge_releases_staging_mappings
FAILED tests/embeddings/test_runner.py::test_misaligned_part_releases_mapping
FAILED tests/embeddings/test_runner.py::test_close_releases_mapping_before_owned_cleanup
FAILED tests/embeddings/test_runner.py::test_write_releases_partially_validated_mappings
FAILED tests/embeddings/test_runner.py::test_consecutive_private_runs
FAILED tests/embeddings/test_runner.py::test_private_run_leaves_other_homes_alone
FAILED tests/embeddings/test_runner.py::test_private_home_removed_after_child_failure
FAILED tests/embeddings/test_runner.py::test_private_home_removed_after_parent_refusal
FAILED tests/embeddings/test_runner.py::test_private_home_verification_is_structured
```

The Linux stand-in produced `OSError: [Errno 39] directory contains a live mapping: 'part'` for the two-model merge. The same error masked `ValueError: runtime science returned a mismatched part for esm2_8m` in the misaligned case. The consecutive private run failed with `PermissionError: private child HF_HOME must be empty`.

The isolated set tests were also run against base source after decoupling them from the runner. Using the same test flags with `--basetemp="$TMPDIR/base-direct" tests/embeddings/test_runner.py -k 'test_close_releases or test_write_releases'` exited 1. Both failed with `OSError: [Errno 39] directory contains a live mapping: 'set'`.

### Poplar NFS check

The base run failed once (exit 1). Removing the mapped part raised `OSError: [Errno 39] Directory not empty: 'part'`. The check's enclosing cleanup then hit `OSError: [Errno 16] Device or resource busy` on a file held open by NFS.

The branch run passed once (exit 0, `1 passed in 7.62s`). The check validated both returned matrices and found only the published set inside its run directory. The NFS check directory was removed and its absence verified.

### Branch targeted suite

Exit 0, with 205 passed and 9 skipped. Comparing failure node IDs with both the measured base and cached baseline found no new failures. The first branch run caught a fixture that created an implicit parent with default permissions. The final fixture explicitly creates that parent at `0700`.

The verbose runner check exited 0, with 27 passed and 1 skipped. Selected output follows.

```text
tests/embeddings/test_runner.py::test_private_cache_and_crash_controls PASSED
tests/embeddings/test_runner.py::test_piped_core_pattern_refuses_before_spawn PASSED
tests/embeddings/test_runner.py::test_child_independently_refuses_piped_core_pattern PASSED
tests/embeddings/test_runner.py::test_private_child_only_forwards_structured_error PASSED
tests/embeddings/test_runner.py::test_merge_releases_staging_mappings PASSED
tests/embeddings/test_runner.py::test_misaligned_part_releases_mapping PASSED
tests/embeddings/test_runner.py::test_close_releases_mapping_before_owned_cleanup PASSED
tests/embeddings/test_runner.py::test_write_releases_partially_validated_mappings PASSED
tests/embeddings/test_runner.py::test_consecutive_private_runs PASSED
tests/embeddings/test_runner.py::test_private_run_leaves_other_homes_alone PASSED
tests/embeddings/test_runner.py::test_private_home_removed_after_child_failure PASSED
tests/embeddings/test_runner.py::test_private_home_removed_after_parent_refusal PASSED
tests/embeddings/test_runner.py::test_private_home_verification_is_structured PASSED
```

Source comparison confirmed the three crash-policy and structured-error tests are unchanged, and the private cache and crash controls test changed only its `HF_HOME` assertion. `git diff --check` exited 0.
