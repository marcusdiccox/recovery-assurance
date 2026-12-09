# Triage a recovery failure

Use this guide when a drill fails or a saved-evidence probe becomes unhealthy. Start with the command, exact database path, dataset label and run ID. A successful export, a scheduler launch and a passing recovery drill are different observations.

## Identify the signal

| Observation | Inspect | Next action |
|---|---|---|
| `check` / `check-many` exits 1: `no_evidence` | Exact label, selected database and `sample` marker | Confirm the expected profile key and history location. Demo samples and records without explicit `sample: false` do not count. A configured profile can exist without any completed real drill. |
| Probe exits 1: `stale` | `finished_at`, `age_hours`, `max_age_hours` | Check scheduler/account logs and whether a drill completed. Verify synchronized clocks. This age measures saved evidence, not backup freshness or RPO. |
| Probe exits 1: `latest_run_failed` | Selected `run_id`, `integrity_ok`, `rto_met`, `comparison` and timing fields | Export that run. Separate changed/missing/unexpected files from an RTO miss; both can occur together. |
| Probe exits 1: `latest_run_error` | Selected run's sanitized `error`, backend and snapshot fields | Investigate execution/verification failure using private backend diagnostics. False integrity/RTO flags on an error do not establish completed measurements. |
| `check --manifest` exits 1: `baseline_mismatch` | Expected and recorded baseline fingerprints | Confirm the intended saved baseline revision and backup snapshot pairing. Creation time and annotations affect the fingerprint. A new capture of unchanged files is a new baseline revision. |
| Probe exits 2 with stderr and no JSON | Config, database access, manifest and evidence metadata | Repair the assessment input or access problem. No healthy/unhealthy assessment was produced. |
| `drill` / `run` exits 2 | Whether stdout contains a run report | A persisted `status: error` is execution evidence. An early input error can produce only stderr and no run. Writable history setup may still have occurred. |
| `drill` / `run` exits 75 | Requested lock path and current holder | The invocation skipped without a drill record. Confirm the holder before retrying; keep the persistent lock file in place. |

The probe selects the latest real run by stored start time, then run ID for ties. A newer failed/error run is not replaced by an older success. With `check-many --config`, every profile in the file is required; an unused alternative profile also needs evidence unless you choose an explicit subset with `--dataset`.

## Preserve the evidence before changing inputs

Choose a new archive filename and an existing output directory. Replace the uppercase placeholders below; keep real evidence private.

```sh
python -m recovery_assurance backup-history --db HISTORY_DB --output NEW_ARCHIVE_DB
python -m recovery_assurance list --dataset DATASET_LABEL --db NEW_ARCHIVE_DB
python -m recovery_assurance export RUN_ID --db NEW_ARCHIVE_DB --output NEW_REPORT_JSON
python -m recovery_assurance export RUN_ID --format html --db NEW_ARCHIVE_DB --output NEW_REPORT_HTML
```

Use the ID printed by the failed drill or selected probe. If there was no report, inspect the same dataset in the archive and record the absence. History lists contain up to 200 rows per page; use `--before` when older evidence is needed. A consistent archive stabilizes the history view while new drills may append to live history. It does not archive baseline manifests or backup data.

To discover older incidents, add `--status failed` or `--status error` to `list`, optionally with the dataset label. Both filters apply before the page limit; retain the same selection when continuing with `--before`. This view also includes matching demo/legacy evidence and is not a health assessment. Listing failed/error records successfully returns 0.

Keep the matching baseline separately, along with the requested and resolved restic snapshot IDs where present, the objective, measured findings and conditions. Exporting a stored failed/error run returns 0 when the export succeeds; its recorded outcome remains failed/error. Archives and exports require new destination files and do not sign or authenticate evidence. See [archive and export rules](../README.md#export-saved-evidence-from-the-cli) for WAL access and output requirements.

## Investigate, correct and verify

For integrity findings, first confirm the intended baseline, dataset and immutable snapshot/subfolder. Use the [drill runbook](restic-runbook.md#interpret-outcomes) for changed/missing/unexpected paths and backend error categories. Keep the failed evidence; avoid replacing the baseline simply to make the same damaged snapshot pass.

For an RTO miss, inspect `integrity_ok` separately from `rto_met`. Compare the actual objective and total measured duration under documented test conditions. Increasing `--timeout` changes the shared restic lookup/restore budget, not the RTO target. The directory backend has no hard restore timeout. Keep measurements from error runs separate from completed-drill timing conclusions.

After correcting the cause, run a new drill with the intended profile and database, then repeat the saved-evidence probe. Confirm its selected run ID and reasons; retain both the failed and corrected runs. A later passing drill does not change the earlier record. File-level integrity and an RTO result do not establish application startup, database consistency, permissions, RPO or business readiness.

Record the investigation time, command/exit code, dataset and run IDs, baseline/snapshot references, evidence filenames, observed findings, corrective action and new probe result. Record only what was observed; exact timings vary with the workload and host. Use private notes for backend output that may include paths or credentials.

## Rehearse with disposable synthetic data

Requires Python 3.12+ with Recovery Assurance installed in the selected environment. These commands work in PowerShell and a POSIX shell. Run commands individually: several deliberately exit 1 or 2. Check `$LASTEXITCODE` in PowerShell or `$?` in a POSIX shell before continuing; handle expected codes explicitly in a script that stops on errors.

Use a fresh working directory. Setup fails if its source directory already exists; stop on a setup error and choose a new lab directory rather than overwriting it. Only the disposable snapshot below is deliberately damaged. All data is synthetic and belongs under Git-ignored `data/` when working in this repository.

Normal direct CLI drills have `sample: false`, including this synthetic lab. The `triage-lab` label and separate database identify the exercise; keep it separate from operational monitoring evidence. The dashboard demo uses `sample: true` and is excluded from health probes.

### 1. Prepare and verify a known baseline

```sh
python -c "from pathlib import Path; p=Path('data/triage-lab/source'); p.mkdir(parents=True); p.joinpath('record.txt').write_bytes(b'synthetic baseline')"
python -m recovery_assurance capture ./data/triage-lab/source --manifest ./data/triage-lab/baseline.json
python -c "import shutil; shutil.copytree('data/triage-lab/source', 'data/triage-lab/snapshot')"
python -m recovery_assurance drill --manifest ./data/triage-lab/baseline.json --backup ./data/triage-lab/snapshot --dataset triage-lab --name "Synthetic known baseline" --rto-seconds 60 --db ./data/triage-lab/runs.db
```

Expected: setup/capture succeed and the drill returns 0 with `status: passed`, `integrity_ok: true` and one matched file. The illustrative 60-second objective should be chosen for the host; treat any observed RTO miss as a measurement rather than inventing a passing duration.

### 2. Observe an integrity incident and its probe

```sh
python -c "from pathlib import Path; Path('data/triage-lab/snapshot/record.txt').write_bytes(b'damaged fixture')"
python -m recovery_assurance drill --manifest ./data/triage-lab/baseline.json --backup ./data/triage-lab/snapshot --dataset triage-lab --name "Synthetic integrity incident" --rto-seconds 60 --db ./data/triage-lab/runs.db
python -m recovery_assurance check --dataset triage-lab --max-age-hours 24 --db ./data/triage-lab/runs.db
```

Expected: drill exit 1, `status: failed`, `integrity_ok: false` and `comparison.changed: ["record.txt"]`. The probe exits 1 with `latest_run_failed` and selects that run's ID. The original source and baseline stay unchanged.

### 3. Distinguish an execution error from an unhealthy assessment

```sh
python -m recovery_assurance drill --manifest ./data/triage-lab/baseline.json --backup ./data/triage-lab/absent --dataset triage-lab --name "Synthetic backend incident" --rto-seconds 60 --db ./data/triage-lab/runs.db
python -m recovery_assurance check --dataset triage-lab --max-age-hours 24 --db ./data/triage-lab/runs.db
```

Leave `absent` nonexistent. Expected: drill exit 2 with a persisted JSON `status: error` and null comparison. The subsequent probe exits **1**, with `latest_run_error`: it successfully assessed unhealthy evidence. This differs from a probe's own exit 2/no-JSON assessment error.

### 4. Isolate the recovery-time target

```sh
python -m recovery_assurance drill --manifest ./data/triage-lab/baseline.json --backup ./data/triage-lab/source --dataset triage-lab --name "Synthetic RTO incident" --rto-seconds 0 --db ./data/triage-lab/runs.db
```

Expected: exit 1, `status: failed`, `integrity_ok: true`, `rto_met: false` and empty integrity finding lists. The zero-second objective deliberately fails a nonzero-duration drill against intact data.

### 5. Collect the incident records

```sh
python -m recovery_assurance backup-history --db ./data/triage-lab/runs.db --output ./data/triage-lab/history-archive.db
python -m recovery_assurance list --dataset triage-lab --db ./data/triage-lab/history-archive.db
```

Expected: archive exit 0 and four saved runs in the list. Select the actual ID of the integrity, backend or RTO incident, then replace `RUN_ID` below. Choose a different new output filename for each additional export.

```sh
python -m recovery_assurance export RUN_ID --db ./data/triage-lab/history-archive.db --output ./data/triage-lab/report.json
python -m recovery_assurance export RUN_ID --format html --db ./data/triage-lab/history-archive.db --output ./data/triage-lab/report.html
```

Both exports return 0 while preserving the selected incident's recorded outcome. Keep the fresh lab directory if you want to inspect it; reusing output filenames intentionally fails instead of overwriting evidence. No scheduler, cloud account, restic repository or paid resource is needed for this exercise.
