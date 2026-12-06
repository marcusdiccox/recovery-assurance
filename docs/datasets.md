# Named dataset profiles

Use a private JSON file when the same backup needs repeated drills. A profile pairs its baseline, backup location, time objective, and restic selector so scheduled commands do not need to repeat those arguments.

Copy [the example configuration](../examples/datasets.example.json) to `datasets.local.json`, then edit the paths for your own disposable test dataset. The example is a template; its baseline, backup directories, and Azure repository are not created by the application. The root-level `datasets.local.json` filename is ignored by Git. Keep real configurations and credential-bearing URLs out of the public repository. Restic credentials still come from its environment or password-file configuration; there are no credential fields in a profile.

```sh
recovery-assurance run ./datasets.local.json --dataset documents-directory --db ./data/runs.db
```

The command runs one selected dataset and prints the same JSON evidence as `drill`. Exit codes remain **0** for passed, **1** for failed integrity or time target, and **2** for a configuration or execution error. Unknown dataset names fail without falling back to another profile.

## Validate profile settings

Check every profile before a manual or scheduled drill:

```sh
recovery-assurance validate-config ./datasets.local.json
```

The command reads the configuration once and applies the same profile/path rules and execution-setting validation used by `run`. It rejects unknown settings, duplicate JSON keys, invalid field types/limits, unsupported snapshot selectors and display names outside the existing 1–100-character rule. The existing UTF-8/BOM and 1 MiB limits apply. An empty `datasets` object is an error for preflight.

Success prints `{"schema_version": 1, "valid": true, "datasets": ["documents-directory", "documents-restic"]}` for the example template and returns **0**. Exact labels retain configuration order, case and Unicode. Invalid or unreadable input returns **2** with stderr and no success/partial JSON, even when an earlier profile passed. The result lists labels, without including display names, backup locations, baseline paths or resolved settings. Choose non-sensitive profile keys for logs.

This command has no database option and creates no history, lock file or output file. It does not load baselines, inspect backup directories, invoke restic, contact remote providers or check credentials. The unprovisioned example template therefore passes. Relative path strings are interpreted against the config directory as usual, but resource existence/accessibility is not tested. A passing preflight is not recovery evidence: run a real disposable drill under the intended account before scheduling it. Configurations can change after validation; each later `run` reads its selected profile again.

Ordinary `run --dataset NAME` continues to validate only the selected profile's settings. A broken unused profile does not affect that selection; use `validate-config` when the entire file must be checked together. Neither operation registers dataset identities or installs schedules.

## Monitor all configured profiles

Use the configuration as the explicit expected workload set for saved-evidence monitoring:

```sh
recovery-assurance check-many --config ./datasets.local.json --max-age-hours 25 --db ./data/runs.db
```

Every profile key is required, in the file's order. A never-recorded or sample-only profile returns an unhealthy `no_evidence` assessment even when all observed datasets are passing. Repeated `--dataset` remains available for a selected subset; it is mutually exclusive with `--config`. Labels retain exact case/Unicode and existing history-grouping behavior across configuration files.

The command validates the complete configuration once before history lookup, then reuses the ordinary per-label freshness/outcome checks. Profile keys must be valid UTF-8 text without NUL; malformed escaped surrogate keys fail during settings validation. Invalid/unreadable configurations, empty profile collections or unusable evidence return **2** with stderr and no partial success JSON. All healthy returns **0**; any valid unhealthy assessment returns **1**. The aggregate JSON format is unchanged and does not include config paths, backup URLs or a separate preflight result. Use non-sensitive profile keys in shared logs.

Only labels are taken into the health policy. Backups/baselines stay unopened, no drill is started, and the existing history is read-only. Use `check --manifest` separately for baseline binding. Config settings are not a registered identity or proof that evidence came from that file's current backup location. Configuration can change after selection, and evidence queries remain sequential/live. Use absolute config/database paths when scheduling a monitoring probe.

## Discover recorded datasets

```sh
recovery-assurance datasets --db ./data/runs.db
```

This read-only command lists exact labels from all explicitly non-sample records, with counts and the latest stored run ID, start time and saved outcome. Passed, failed and error runs all count. It does not use the latest-200 display limit, configure profiles or infer whether a dataset is healthy. String labels remain case-sensitive, including distinct empty or Unicode labels; missing/invalid labels and records without explicit JSON `sample: false` are excluded. Profiles that have never produced real evidence are not discoverable from history alone.

The reader decodes each report once, uses stored `(started_at, id)` columns to choose the latest entry, and retains one summary per label. Its JSON interpretation matches the existing report decoder rather than mixing SQL selection with a different decoded label. Missing/unreadable/invalid history returns exit 2 without initialization; a valid history with no eligible labels returns an empty JSON list and exit 0. The inventory is evidence metadata; use the [saved-evidence health check](../README.md#check-saved-evidence-for-monitoring) for a chosen label and age policy.

## Review a dataset's history

Named-profile runs save the profile key in the report's `dataset` field, separately from its display name. This identity stays attached to passed, failed, and error records alongside the baseline fingerprint and resolved restic snapshot ID. The JSON and HTML exports include it.

```sh
recovery-assurance list --dataset documents-directory --db ./data/runs.db
```

This returns up to 200 matching records, ordered by stored start timestamp descending, then ID descending for equal timestamps. Matching happens before the limit, so a quiet dataset's older records remain accessible even when other datasets have newer activity. Labels match exactly, including case. An unknown label returns an empty list and exit code 0.

To continue through older evidence, use the final record's `id` as the next page's cursor:

```sh
recovery-assurance list --dataset documents-directory --before LAST_RUN_ID --db ./data/runs.db
```

Repeat the same dataset filter and replace `LAST_RUN_ID` with the final ID on each returned page. The cursor record is excluded; stop when the list is empty. The read API supports the same traversal with `/api/runs?dataset=documents-directory&before=LAST_RUN_ID`, retaining its JSON list response and 200-record page size. Omitting `before` requests the first page.

The cursor must identify a stored run in the selected database. Unknown or empty cursor IDs return CLI exit code **2** or API **404**, rather than restarting history. Cursor position and dataset membership are independent: a cursor from another dataset still sets the boundary, and every result must match the requested label.

Newer inserts do not shift an existing cursor boundary, including ties with higher IDs. This is a live traversal; records inserted with older timestamps can appear on later pages. Use a stable local history copy when an audit needs a fixed snapshot.

CLI `list --db ARCHIVE` opens an existing history file read-only, so dataset filters, pagination, and rejected cursors preserve a prepared archive's database bytes and journal mode. Write-protected files are supported when SQLite can read them; WAL histories retain the [sidecar requirements described in the README](../README.md#export-saved-evidence-from-the-cli). An existing file without initialized history is rejected rather than given a new runs table.

For a direct drill, add `--dataset documents-directory` to the existing `drill` command to attach the same label. The local read API accepts `/api/runs?dataset=documents-directory` as well. Omitting the filter returns the ordinary combined history; the dashboard's existing sample/real-run controls are unchanged.

Dataset labels are local database groupings, not globally registered IDs. Reusing the same key across config files combines their history, so choose distinct keys when that is not intended. Renaming a profile key starts a new grouping; changing only its `name` keeps the grouping. Older reports and unlabelled direct/sample drills remain visible in combined history and are not retroactively assigned to a profile. Choose non-sensitive labels when exporting public portfolio evidence.

## Path rules

- Relative manifest paths and bare local backup paths resolve against the configuration file's directory, including for local restic repositories. They are independent of the shell's working directory.
- Absolute local paths are accepted. Paths must be valid on the operating system running the command. Windows drive-relative paths such as `C:backup` are rejected; use `C:/backups/finance` or `./backup`.
- Restic repository URIs, such as `azure:recovery:/documents`, are passed unchanged. Use an absolute repository location within the URI when its backend supports relative locations.
- `--db` and optional `--lock-file` resolve relative paths against the working directory. For a scheduler, use absolute paths for the config file and both options. The lock is a CLI option, not a dataset configuration field.
- The loader does not expand shell variables, environment variables, or `~` inside JSON strings.

## Fields

The root object has `schema_version: 1` and a `datasets` object keyed by dataset name. A selected profile accepts only these settings:

| Setting | Required / default | Meaning |
|---|---|---|
| `manifest` | Required | Baseline JSON captured at backup time |
| `backup` | Required | Directory snapshot, local restic repository, or remote restic URI |
| `backend` | `directory` | `directory` or `restic` |
| `name` | Dataset key | Display name in evidence, 1–100 characters |
| `snapshot` | `latest` | Restic ID or `latest`, optionally with `:/subfolder` |
| `rto_seconds` | `60` | Finite nonnegative recovery-time objective; zero deliberately fails any nonzero-duration drill |
| `timeout` | `600` | Finite positive shared restic lookup/restore timeout |

The file must be UTF-8, with or without a BOM, and no larger than 1 MiB. Duplicate JSON keys, unknown settings, and invalid field types are rejected. `run` validates only the selected profile's settings; an unused profile cannot change the selected drill. `validate-config` validates all profiles. Snapshot and display-name rules are shared with the drill engine and checked when a profile is loaded. Profiles never create or update baseline manifests, and they do not create backups.

This command supplies repeatable inputs. It does not install a scheduler, retry work, apply retention policies, or provision cloud resources. Windows Task Scheduler or cron can invoke it using the same exit-code contract as `drill`; see the [host scheduling runbook](scheduling.md) for setup and verification recipes.
