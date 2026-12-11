# Work record: ce-6-live-acceptance

- task_id: ce-6-live-acceptance
- branch: maestro/developer/live-acceptance-ce-6-live-acceptance
- commit_shas: see `git log main..HEAD` (the acceptance record commit, then this work-record commit)

## summary
Ran the Clearinghouse Explorer from main 227f084 against production (read-only, off-pod, `--no-king`, state in scratch) and recorded observations 1-8 in `agent-io/prds/clearinghouse-explorer-v1/research/live-acceptance.md`. No source change.

## files_touched
- agent-io/prds/clearinghouse-explorer-v1/research/live-acceptance.md
- agent-io/work-records/ce-6-live-acceptance.md

## success_criteria_check
- Acceptance record with observed values for observations 1-8, wall times: pass.
- No write to a lakehouse namespace: pass (only SELECT/REST reads; no POST in server log).
- No previously passing test fails: pass trivially (no source or test change).
- Findings: the genome genes grid exceeds the default 30 s deadline in production (obs 3); 15 scan checks skipped off-pod so the ontology_term_content NULL advisory was confirmed by an independent query only (obs 7); KBDL gene-id search also returns a genome row (obs 6).

## tests_run
None run: no source change. The baseline suites were not re-executed.

## caveats
- Ports 8765 and 8766 were occupied by unrelated services; used 18765 (and 18766 for the long-deadline instance via a scratch script, outside the repo).
- Only 4 of 37 genes-grid pages were fetched.
- Both servers started were stopped by PID (35616, 37654) and confirmed gone.
