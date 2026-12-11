# Architecture

## Data flow

```mermaid
flowchart LR
  Source[Stable source files] --> Capture[Capture manifest]
  Capture --> Baseline[Saved paths + sizes + SHA-256]
  Backup[Directory snapshot or restic repository] --> Restore[Isolated temporary restore]
  Restore --> Compare[Verify content and paths]
  Baseline --> Compare
  Compare --> Evidence[Measured run report]
  Evidence --> SQLite[(Local SQLite)]
  SQLite --> Dashboard[Dashboard + JSON / HTML exports]
```

## Modules

| Module | Responsibility |
|---|---|
| `core.py` | Baseline validation, streaming hashes, backend invocation, comparison, timings |
| `storage.py` | Parameterized SQLite inserts, bounded history reads, recorded dataset inventory, optional read-only connections, and consistent history copies |
| `demo.py` | Synthetic fixtures and genuine successful / failed recovery drills |
| `cli.py` | Capture, direct/profile drills, saved-evidence health checks, list, export, history backup, demo, and loopback server commands |
| `config.py` | Versioned named profiles, all-profile preflight, strict field validation, and config-relative local paths |
| `locking.py` | Optional nonblocking local drill coordination with a persistent empty lock file |
| `health.py` | Freshness and outcome assessment for one or several explicitly required datasets |
| `web.py` | Read APIs, local sample drill action, report downloads, static assets |
| `reports.py` | Escaped, self-contained HTML evidence |
| `static/` | Dependency-free dashboard, accessible controls, native dialogs, SVG chart |

## Design decisions

**Saved baselines rather than the current source.** The expected state must represent the backed-up data. Hashing today's live source after restoring last week's backup would confuse ordinary changes with corruption. Each report records the baseline's canonical-JSON SHA-256.

**Unambiguous baseline input.** The manifest loader rejects duplicate JSON keys in every object before they can replace file paths, sizes, or checksums. This also covers keys that decode to the same string through JSON escapes. Schema version must be the integer `1`; boolean and floating-point lookalikes are invalid. UTF-8 input may include a BOM, and the parsed manifest supplies the existing canonical fingerprint. Direct and named-profile CLI drills validate the baseline before starting a restore or appending run evidence.

`load_manifest` opens one unbuffered binary stream and fills only the remaining 32-MiB-plus-one-byte budget until EOF or the cap. This handles short reads without accepting a partial JSON prefix and avoids buffered prefetch beyond the budget. Excess is rejected before UTF-8/BOM decoding, so the limit applies to bytes actually read rather than an earlier stat. JSON-decoder recursion failures and unsupported nesting during canonical fingerprint encoding become `ValueError`; existing CLI input-error handling returns 2 without a report or partial success JSON. Ordinary canonical bytes and fingerprints remain unchanged. The read limit is not a parsed-object memory quota, an atomic snapshot of a concurrently edited manifest, or an authenticity check.

**All checks must pass.** A fast restore with changed files fails. A correct restore outside its objective fails. A failed backend is an error record, never a successful empty comparison. Empty manifests cannot establish recovery success.

**Bind hashing to the observed file.** `_fingerprint` compares device/file ID, size and nanosecond modification time across the initial path stat, the opened descriptor before and after reading, and the path after closing. A disagreement raises a validation error before returning a fingerprint. Descriptor checks also reject hashing a replacement even when the original path is restored before the final stat. Capture then saves no baseline; the drill's existing error path records sanitized failure evidence. Access time is excluded so reads do not invalidate themselves. IDs remain transient and content comparison still uses size/SHA-256 only. This depends on filesystem identity/timestamp reporting, acquires no snapshot or lock, and does not guarantee detection of all concurrent changes or malicious swaps.

**Content fields and annotations.** For a common path, `compare` checks the validated `size` and `sha256` fields against the restored fingerprint. Optional entry annotations remain in the manifest and its canonical fingerprint, but are not compared as filesystem metadata. They cannot override a mismatching required size or checksum. Missing and unexpected path detection is unchanged.

**Failed baseline writes.** `save_manifest` validates before opening and creates the destination exclusively before entering failure cleanup. It records the new file's device/inode, closes the stream on serialization/write failure, and also handles errors raised while closing. Cleanup removes the path only when `lstat` still matches the created nonzero file identity; a missing, replaced or unidentified path is not removed. Original failures propagate after successful cleanup, and cleanup errors are not hidden. This assumes trusted output directories and does not provide atomic publication, hostile-race hardening or power-loss recovery.

**Temporary restore destinations.** Every drill gets a fresh directory; original data is not overwritten. Temporary files are removed before a successful run is finalized. The end-to-end timer includes cleanup and excludes report persistence.

**Opt-in local overlap control.** CLI `run`/`drill --lock-file` enter a lock context before Store initialization or input loading and hold it through report persistence/output. Windows uses a nonblocking one-byte `msvcrt.locking` region at offset zero, including on an empty file; Unix uses `fcntl.flock(LOCK_EX | LOCK_NB)`. Busy acquisition becomes exit 75 without a run record. Other lock/input errors retain exit 2. The context unlocks on all ordinary outcomes and closes the handle; no PID contents or file deletion are used for ownership. The lock file must be empty, end in `.lock`, and be separate from database/sidecar paths and file identities. This is cooperative same-host coordination on trusted local storage, not a scheduler queue or distributed lease.

**A boring local stack.** Python, FastAPI, SQLite, and plain JavaScript keep the first version easy to run and inspect. SQLite uses per-operation connections and WAL. There is no frontend build service or third-party analytics.

**Read-only monitoring.** CLI `check` uses an existing read-only Store and `latest_real_run(dataset)`. A bound exact dataset predicate and JSON `sample:false` predicate precede `LIMIT 1`; start-time/ID ordering matches history. `check_health` evaluates the chosen record's outcome and completion age against an explicit positive policy. Missing evidence, stale evidence and latest failed/error runs produce unhealthy JSON/exit 1. Invalid policy/history or unusable timestamp/outcome metadata produces exit 2. No previous passing fallback, restore, row write, scheduler state, alert delivery or schema migration is involved.

`check_datasets` and CLI `check-many` apply that assessment to an explicit nonempty list of required labels. Exact duplicates are removed in first-occurrence order before lookup. Combined health requires every distinct label to pass, including labels absent from recorded inventory. Errors propagate before any aggregate JSON is printed; the old single-check format stays unchanged. Lookups remain sequential/live, without a shared cross-dataset snapshot or discovered-set inference.

CLI `check-many` requires exactly one selection source: repeated exact labels or `--config PATH`. Config selection calls the existing `validate_config` before any Store construction and passes its ordered labels to the unchanged `check_datasets` API. Thus missing-history and malformed-profile paths cannot initialize history, and never-recorded configured workloads remain in the expected set. No preflight JSON is printed; the existing aggregate result is emitted only after every assessment completes. Paths/settings supply no implicit baseline or snapshot health policy, and backup resources remain unopened.

**Narrow browser authority.** Real filesystem paths and backup credentials are not browser inputs. The demo mutation requires an explicit header and same-origin requests. Trusted hosts and a restrictive dashboard CSP reduce exposure; these controls do not replace authentication for a future hosted service.

**Restic is a subprocess boundary.** Arguments are passed without a shell; credentials come from the environment. Snapshot lookup and restore share a timeout and have no interactive stdin. Lookup JSON is validated in memory and only its full snapshot ID is retained. Restore output and stderr are suppressed so reports do not retain raw credential-bearing URLs or environment details. Inspect restic directly when diagnosing failures.

## Evidence contract

`validate-config` handles configuration preflight before any Store or lock is constructed. One strict document read feeds the same profile resolver used by `load_dataset`; every profile must validate before the summary is serialized. `validate_drill_options` shares the existing name, dataset, backend, snapshot, RTO and timeout rules between profile loading and execution. A normal selected-profile run still ignores unused settings. Preflight returns only exact labels in input order, creates no artifacts and does not open resources named by profiles. It adds no registry, schema or dependency, and does not certify resource availability or recovery.

A single-dataset `check --manifest PATH` loads the expected manifest with the ordinary strict loader. `check_health(expected_manifest=...)` uses the same validated `manifest_fingerprint` function as `run_drill`, preserving the existing canonical full-manifest hash. Only an opted-in assessment adds `expected_baseline_sha256` and recorded `baseline_sha256` fields. A valid different hash adds `baseline_mismatch` to any ordinary age/outcome reasons; an absent or malformed saved hash is an assessment error. Selection still chooses the latest real dataset run before comparing the baseline, and never falls back to an older matching run. Neither input is written and no restore occurs. `check-many` retains its existing freshness/outcome contract. This policy supplies an expected baseline explicitly; it adds no catalog, signatures or verification of the backup's current state.

A report records its ID, UTC timestamps, baseline hash, backend, requested snapshot identifier for restic, sample-data flag, objective, measured durations, integrity result, comparison counts and paths, outcome, and a sanitized error category. The additive `resolved_snapshot` field records the immutable full ID selected before restore; `snapshot` continues to record the requested selector. The resolved ID is used for the restore itself, not looked up again. It is retained on a later restore failure, and is `null` when resolution failed or the backend is a directory. Existing stored reports remain readable without migration.

Stored report JSON is not cryptographically signed. The application has no update/delete route, but anyone with filesystem access can alter the database. Filenames in reports may themselves be sensitive: use synthetic data for portfolio screenshots.

The CLI `export` command retrieves a saved report by ID and writes JSON or the existing standalone HTML rendering as UTF-8. It serializes before exclusively creating the destination, refuses existing files, and does not append or modify run evidence. It requires an existing database and output parent directory. This supports local evidence collection without starting an HTTP server; it does not schedule or deliver reports to an external service.

`new_text_output` owns the exclusive UTF-8 stream for exports and baseline saves. After a handled body or close failure, including interruption, it checks the created descriptor's device/inode against the current path's identity before removing output. Existing destinations, replacements and files with unknown identity are ineligible for removal. Connections/streams close before cleanup, and cleanup errors remain visible. This preserves the baseline writer's existing cleanup contract while preventing handled export failures from stranding owned partial evidence. It is not an atomic-publication, crash-durability or hostile-race guarantee; a successful command remains the readiness signal.

`Store(path, read_only=True)` skips directory, table, and journal initialization and uses an escaped absolute file URI with SQLite `mode=ro`. CLI export and history backup select this mode. CLI listing also selects it when the database file already exists, preserving archives even on rejected cursor requests; files without a runs table fail instead of being initialized. A missing list path retains first-use empty-history creation. Drill, profile run, demo and server setup retain writable connections. Reads preserve SQLite locking and committed WAL visibility rather than assuming an immutable database. Inserts through a read-only store fail at the SQLite boundary, and opening a missing database in this mode cannot create it. Read-only WAL access still follows SQLite's sidecar requirements, as documented in the README.

`backup-history` also selects read-only source access. `Store.backup_to(output)` rejects source/output sidecar-name overlap in either direction and pre-existing destination companions, including dangling links, before creating output. Native path-name comparison and parent-directory identity account for Windows casing and directory aliases. The method checks the runs table, exclusively creates a new destination, and calls SQLite's backup API in 128-page steps with a 15-second progress budget. It copies the entire database, including committed WAL content, and switches only the destination to `DELETE` journal mode. Connections close before success is returned. This is a local evidence archive, not a backup of the files referenced by evidence or an automatic retention policy.

`new_output_path` records the binary reservation's descriptor identity and closes that handle before SQLite opens the destination. Its failure cleanup shares the same device/inode check as `new_text_output`; destination close and copy errors, reservation-close errors and interruptions pass through that policy. Cleanup preserves replacement paths and files whose identity is unknown. If output is already absent, the original failure survives; cleanup errors remain visible. Existing destinations are rejected before becoming eligible for cleanup. This handles identifiable owned output after ordinary failures; it does not prevent concurrent path swaps during the copy or make cleanup atomic or crash-safe.

Named profiles save their key in the additive `dataset` field; direct drills can provide the same label. `Store.list(dataset=...)`, CLI history, and the read API apply an exact parameterized filter before the history limit using SQLite's JSON extraction. Old rows need no migration: absent or null labels remain unassigned and appear in unfiltered history. A dataset label links historical baseline fingerprints and resolved snapshot IDs, but it is not a separate catalog or a uniqueness guarantee across configuration files.

`Store.dataset_inventory()` and CLI `datasets` discover recorded real labels across all rows. One query streams stored ordering columns and JSON reports; each report is decoded once, explicit `sample:false` and valid string-label policy is applied, and one count/latest summary is retained per exact label. The max stored `(started_at, id)` tuple matches history ordering even if payload timestamps differ. Labels are sorted without normalization. CLI source access is read-only and requires existing history; no registry, configuration lookup, health classification, schema/index change or per-label query is introduced.

History reads also accept `before=RUN_ID` (`list --before` in the CLI). `Store.list` looks up the anchor's stored timestamp and ID, then applies a bound [SQLite row-value comparison](https://www.sqlite.org/rowvalue.html) before the page limit. Both sorting and the boundary use `(started_at DESC, id DESC)`, so equal timestamps have a deterministic order. Dataset filtering is combined with the cursor predicate. A missing anchor raises `HistoryCursorNotFound`, a ValueError subclass mapped to CLI exit 2 and API 404. This adds no schema migration and preserves the default 200-record JSON list. Pages follow live history rather than holding a transaction across requests.

An optional `status` predicate selects exactly `passed`, `failed` or `error`, combined with dataset/cursor predicates before limiting. Store validation rejects invalid selections before opening history; argparse choices and an API Literal query enforce the same values. The API uses 422 for invalid query values and 400 for read-time ValueError (including unusable decoded metadata); missing cursors keep their specific 404 handling. Selected reports are decoded and checked against the requested outcome, so conflicting status keys cannot return a different decoded outcome as a match. This is a selected-row consistency check, not evidence authentication or a scan for every malformed row. Samples and unlabelled legacy evidence remain eligible, and omitting status preserves mixed-history selection. No new schema/index, default sort, report fields or dashboard changes are introduced.
