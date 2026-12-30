# Operations

After migration, `scripts/memory.sqlite` owns memory and pipeline state.
Markdown, legacy JSON files and retrieval indexes are not recovery authorities.
Run these commands from the repository root.

## Start with health

```bash
uv run python scripts/health.py
uv run python scripts/health.py --json --strict
```

Health performs local checks without model calls. It reports the storage
backend, database integrity, active and archived sources, compile checkpoints,
job states, structural issues and export drift.

Exit code `2` means structural errors. With `--strict`, other attention items
return `1`; otherwise they can return `0`. Read the status and details, not
only the non-strict exit code. An unreadable canonical store must not silently
fall back to exported files.

## Runtime configuration

`scripts/runtime-config.json` selects `flush_runtime`, `compile_runtime`
and `lint_runtime` independently. Supported values are `claude` and `codex`.
For example:

```json
{
  "flush_runtime": "codex",
  "compile_runtime": "codex",
  "lint_runtime": "claude",
  "codex_bin": "/absolute/path/to/codex",
  "codex_model": null,
  "claude_model": "claude-opus-4-8"
}
```

A nonempty project `codex_bin` pin wins over `MEMORY_CODEX_BIN`.
Without a project pin, the environment override and executable discovery
provide fallbacks. Point to the actual CLI, not a desktop wrapper. This matters
for hooks, NVM installations and launchd, which may inherit a different PATH.
`MEMORY_CODEX_MODEL` overrides `codex_model`.

When a task uses Codex, `scripts/health.py --strict` checks the CLI path and
executable permissions without starting the CLI. After a Node or Codex upgrade,
check `runtime_errors` in the JSON report and update a stale project pin before
retrying queued jobs. Run the check in the worker's environment if it relies on
`MEMORY_CODEX_BIN` or `PATH`.

With a recent CLI that supports `--ignore-user-config`, the project can set
`"codex_isolate_config": true` to exclude interactive MCP/plugin configuration
and execution rules from background calls while retaining the CLI's credentials.
Set `"codex_reasoning_effort": "medium"` to avoid inheriting interactive `xhigh`.
These settings affect only this project's subprocesses. Validate the exact
binary with a bounded smoke before enabling isolation; custom provider routing
from the ignored global config will not be inherited.

Compilation model calls default to 1,200 seconds per bounded batch.
`MEMORY_COMPILE_TIMEOUT_SECONDS` accepts a positive finite number; invalid
values use the default. Flush extraction has a 1,200-second model timeout
and a longer job lease. Both Claude and Codex calls are bounded. Timeout or
authentication failures retain work for inspection and retry.

Compiler models receive read-only temporary snapshots and return the
[validated JSON contract](../AGENTS.md#model-change-set-contract).
They do not edit the live repository. Runtime credentials and billing remain
the responsibility of the selected provider; local retrieval uses neither.

## Durable capture and job recovery

Capture persists sanitized context, provenance and checkpoint advancement in
one transaction before it starts a detached worker. A failed spawn therefore
leaves a recoverable job. Workers use expiring leases; an old worker cannot
publish after another worker takes its lease.

Workers renew their own unchanged lease after a model call while still holding
the runtime lock. This preserves a completed response across machine sleep,
without repeating the model call. A changed token or completed job rejects
renewal; normal completion and failure still require a live lease.
Renewal errors from local storage do not start a provider-wide cooldown.
Cancellation unwinds without renewing the lease or replacing the cancellation
with a storage error.

On macOS, Codex model calls use a process-scoped `caffeinate -i` assertion to
prevent idle system sleep. The display can sleep, and global power settings
remain unchanged. Closing the lid or forcing sleep can still interrupt work.
Codex deadlines check both wall time and monotonic time, so suspended time or
a backwards clock adjustment cannot extend an unfinished call indefinitely.
Timeout errors retain a bounded error diagnostic with prompt echoes removed
and the shared credential redaction applied.
On macOS, process-group cleanup briefly retries `EPERM` while exiting members
are reaped. Persistent permission failures still propagate; cleanup never treats
them as proof that the model process stopped.

Provenance uses a shared scalar whitelist and secret redaction. Checkpoint keys
and import scope use an opaque hash of the original transcript identity, so
redacted identifiers cannot merge unrelated sessions. Existing checkpoint keys
upgrade atomically on their next capture. Existing jobs and source history are
not retroactively rewritten by this code update.
Pending jobs older than one hour also produce an attention status, so a failed
spawn cannot remain invisible indefinitely.
Before SQLite publication, a hook that finds the migration lock busy saves
sanitized text in `reports/capture-spool/` and detaches the waiting importer.
Imported files remain under `imported/`. Once SQLite is initialized, hooks
use the normal incremental capture path even when the migration lock is busy.
They read transcripts outside the gate and commit jobs and checkpoints together.
Unimported spools and capture failure records appear in health output.

Normal hooks also retain a failure marker in `reports/capture-spool/failures/`
when an explicit transcript is missing or capture raises an I/O, validation,
database or checkpoint-conflict error. A failed hook returns nonzero. Markers
include time, hook source, stage (parse, gate, capture, spool or importer),
error category, code location when available, and the transcript field state.
They never include the payload, exception text or raw identifiers. An explicit
Codex null transcript is a valid no-op. Only an absent field permits the legacy
session lookup.

Run `uv run python scripts/health.py --json` and inspect `capture_failures`.
Each `refs` entry is the SHA-256 of the exact UTF-8 session ID, turn ID or
transcript path supplied by the hook. Empty, invalid and unavailable fields
have no reference. Compare the same field locally using `content_hash`.
These stable fingerprints are private operational data. A relative or redacted
path can differ from the original string.

With an available database, `session_job_count` counts jobs for the same
agent and session. `turn_jobs` additionally requires an identical turn ID.
Missing keys mean the comparison was unavailable. A match is a lead only.
Verify the transcript ranges, job status and daily entries before importing
a missing range. The marker contains no text for replay. Old or damaged
markers stay visible even without references. If the file is unavailable,
record the limits of the investigation.
After verifying recovery, preserve the reviewed marker under a `resolved/`
subdirectory of `failures/`. Health checks the unresolved top-level markers;
successful later captures do not automatically remove earlier failure evidence.

```bash
uv run python scripts/flush.py --drain --limit 10
uv run python scripts/flush.py --retry-failed --limit 5
```

`--drain` includes pending jobs, eligible failures and expired leases.
`--retry-failed` restricts work to eligible failures and expired leases.
Both respect retry cooldowns; their default limit is 100. A failed model call
stops the batch. Canonical processing lives in `flush_service.process_jobs`;
`flush.py` dispatches there for migrated stores.

Each nonempty daily result is exported after its SQLite commit, outside
the model lock and before that worker asks for more work. Export conflicts
preserve external changes. Retry publication with `scripts/memory_export.py`
without repeating the model call.

Automatic hooks use `--background`. One drainer per store processes a
bounded batch and checks for newly queued work again after releasing its
slot. Additional hooks keep committing their contexts and checkpoints.

For Codex, the optional integer `codex_flush_limit_per_10m` in
`scripts/runtime-config.json` sets a local rolling budget. The default 0
disables pacing. A value of 5 waits until the oldest of the last five
model calls is ten minutes old. One batch uses one slot. Completed calls
include errors, no-memory results and manual calls. Only automatic Codex
drains wait. Waits hold no job lease or model lock. This budget is local
to one store and does not predict the account's actual provider quota.

Set `codex_flush_batch_size` to 2 or 3 for automatic Codex drains (default
1). The worker groups already queued first attempts in FIFO order, up to
32,000 context characters combined. There is no wait to fill a batch.
Large individual contexts, retries and manual calls run alone. The drain
limit continues to count jobs. Set the size to 1 to disable grouping.
Grouped contexts share a model prompt. Use 1 for strict input isolation.

Each request uses fresh opaque keys and a strict per-key output schema.
A missing or invalid entry fails only its job. Ambiguous JSON, unknown
keys and duplicate fields invalidate the response. Valid entries retain
their own capture dates and leases and are published in one export.
The SQLite runtime event `flush_request` stores job IDs, elapsed milliseconds
and the number of detected HTTP 429 retry notices. A CLI retry stays within
the same invocation. Earlier `flush_complete` events still count for pacing
until the first request record. Later ones track individual job outcomes.

`health.py --json` reports `background_flush_after` for local pacing and
`flush_rate_limit` for an active CLI HTTP 429 wait. Both use Unix seconds.
The CLI owns retries within the existing deadline. Recognition of its
structured warning is best effort. Only a job ID, attempt and retry time
are retained for the notice. A retry in progress does not mark the job failed.

With `flush_runtime=codex`, SQLite workers require a Codex CLI supporting
`exec --output-schema`. They request a JSON entry and render its sections
locally before validation and redaction. Only `{"entry":"FLUSH_OK"}` skips
the daily entry. Invalid or empty results count as malformed responses.
Claude and legacy workers keep their existing Markdown format.

Provider and environment failures retain the context and apply a six-hour
cooldown, including a worker-wide pause after runtime failure. They do not
automatically quarantine jobs. Repeated structurally invalid extraction can
quarantine a job after three malformed responses. A separate transactional
counter excludes provider failures. Inspect quarantined records manually;
neither normal retries nor `--force` bypass quarantine.

After fixing the cause, an explicit retry can bypass cooldown:

```bash
uv run python scripts/flush.py --retry-failed --limit 1 --force
```

Do not use force in unattended maintenance. A zero worker exit code can mean
there was no eligible work, so check health again before declaring the queue
empty. Never delete contexts or reset checkpoints to clear an alert.

Repeating `import_session.py` retries unfinished jobs from that transcript,
session and requested message range, even when its capture checkpoint already
advanced. It does not drain unrelated jobs. Cooldown, quarantine or an active
lease on unfinished requested work returns a nonzero exit code; already completed
work remains successful. Successful imports also run the normal compile trigger.

Job completion and the daily entry commit atomically. Capture time determines
the source date. Export follows separately: if it fails, the completed job
stays complete and its model response does not need to be regenerated.
Legacy recovery files remain preserved after migration, including previously
quarantined files under `reports/failed-flushes/permanent/`.

## Compilation and maintenance

```bash
uv run python scripts/compile.py --dry-run
uv run python scripts/compile.py
uv run python scripts/compile.py --skip-today
uv run python scripts/index_rewrite.py --dry-run
uv run python scripts/consolidate.py --dry-run
uv run python scripts/lint.py --structural-only
```

Compilation processes bounded source prefixes and commits articles, revisions,
build events and the exact processed-byte checkpoint together. An interrupted
later batch resumes from the committed prefix. A generation conflict rejects
the stale proposal rather than overwriting newer memory.

For existing articles, the model can return exact text replacements instead of
repeating entire bodies. Python applies them to the original snapshot and checks
the complete result. Missing, overlapping or otherwise ambiguous matches reject
the batch without advancing its checkpoint. New articles still use full bodies;
complete replacements remain supported when needed.

Summary rewriting changes metadata only. Consolidation accepts deletions only
inside its validated candidate set and preserves valid remaining references.
Neither operation delegates unrestricted file editing or Git rollback to a model.

After successful queue work, automatic compilation handles past-day backlog
during the day; after 22:00 local time it can include today's source.
A 30-minute debounce limits repeated automatic triggers.
`scripts/maintenance.py` drains the queue, performs maintenance and reports
health. Review [the launchd template](launchd-maintenance.plist) before
installing a scheduler; avoid duplicate schedules and duplicate hooks.

The installed template runs at 19:00 local time. Its former 04:30 run
repeatedly executed during macOS DarkWake;
Codex WebSocket requests returned HTTP 403 and compilation timed out.
After changing the installed plist, verify the registered calendar trigger
and a fresh completed maintenance pass. An evening schedule does not
guarantee future network or credential availability.

### macOS scheduler launch failures

Database health does not prove that the nightly scheduler ran. Check the latest
completed pass in `scripts/maintenance.log` and the installed LaunchAgent when
maintenance output stops advancing:

```bash
launchctl print "gui/$(id -u)/com.aluarius.memory-compiler-maintenance"
tail -60 scripts/maintenance.log
tail -40 /tmp/memory-compiler-maintenance.err
```

A process can fail before Python starts, leaving both application logs and
stderr unchanged. On 2026-09-13, the agent reported `OS_REASON_CODESIGNING` and
its `uv` crash report showed `CODESIGNING: Launch Constraint Violation` after
a Homebrew `uv` update. Inspect the matching report in
`~/Library/Logs/DiagnosticReports/`; do not diagnose this from exit `-9` alone.
Apple describes these checks in its
[launch constraints documentation](https://developer.apple.com/documentation/Security/applying-launch-environment-and-library-constraints).

Verify the installed executable and its signature first. Use the paths from
your installed plist if they differ from this installation:

```bash
/opt/homebrew/bin/uv --version
codesign --verify --verbose=2 /opt/homebrew/bin/uv
plutil -lint "$HOME/Library/LaunchAgents/com.aluarius.memory-compiler-maintenance.plist"
```

If the updated executable passes verification and the agent is not running,
reload only this agent's registration, then retry its normal maintenance pass.
Do not disable signature enforcement, remove quarantine attributes, or re-sign
the executable to hide an unexplained verification failure.

```bash
launchctl bootout "gui/$(id -u)/com.aluarius.memory-compiler-maintenance"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/com.aluarius.memory-compiler-maintenance.plist"
launchctl kickstart "gui/$(id -u)/com.aluarius.memory-compiler-maintenance"
```

The retry uses the regular pipeline and can call the configured model, including
Sunday's full lint. A successful `kickstart` only proves that launchd accepted
the request. Confirm a fresh completed pass, agent exit code `0`, and
`uv run python scripts/health.py --json --strict` before declaring recovery.
Keep the crash report and recovery contexts; this procedure does not repair or
roll back canonical data.

### Tracker events and article history

The first tracker import creates the additive SQLite tables `tracker_entries` and `tracker_links` in the same transaction as the source entry and its receipt. A registered event has a stable key, digest, project ID, exact scope and UTF-8 byte interval. Older entries without a registered interval have no inferred attribution.

A compile batch must contain each selected event in full. If the byte budget cannot hold a single entry, increase the batch size and retry. The compiler supplies the eligible event keys and project scopes in the model instructions. An article change can include `tracker_events`, an array of the exact keys it used. Explicitly list unused keys in the top-level `unlinked_events` array. Use the usual `no_changes_reason` when nothing changes.

The same key can contribute to multiple articles. Multiple keys can contribute to one revision. A missing, conflicting, out-of-batch or out-of-project attribution fails the batch. Links require a new revision. Their transaction includes the article, build record and byte checkpoint. A retry can recover a failed batch. Reprocessing an old source does not reassign existing links.

The read-only MCP tool `get_tracker_revisions` accepts the project scope, numeric project ID and a map of up to eight event keys to receipt fingerprints. With one receipt and an article ID it reads the historical body. To trace a revision back to its contributing issues, call `get_article_tracker_events` with `project`, `project_id`, `article_id` and `revision`. Both reads check the historical and current scope of the stable article ID. Recreating a path does not restore access to the previous article.

## Markdown export and Obsidian

```bash
uv run python scripts/memory_export.py
uv run python scripts/memory_export.py --destination /absolute/path/to/new-export
```

Export projects one consistent database snapshot into article files, a
generated catalog, a build log and daily sources. Each file replacement is
atomic; the directory as a whole is not a transaction. Interrupted exports
are retryable. Agents keep reading SQLite throughout.

Outside edits are conflicts, not automatic imports. Review and preserve them
before deciding whether to incorporate them through a validated canonical
change or replace them. Unknown files are not wholesale deleted.
Explicit `--force` preserves conflicting content under
`reports/export-conflicts/`; replaced and retired content has recovery
history under `reports/export-revisions/` and `reports/retired-exports/`.

Obsidian is an optional export reader. Editing its vault does not update
canonical memory and can make the next export stop for conflict review.
Use a separate export directory if that separation is easier to maintain.

## Retrieval and model cache

BM25 reads canonical article records and requires no model. Hybrid retrieval
adds local `intfloat/multilingual-e5-small` embeddings through optional
FastEmbed. The installed FastEmbed integration registers the official small
ONNX model explicitly; it does not substitute a third-party fork.

```bash
uv sync --extra semantic
uv run --extra semantic python scripts/semantic_search.py index
uv run --extra semantic python scripts/evaluate_retrieval.py
uv run python scripts/evaluate_retrieval.py --mode bm25
```

Only the explicit index command can download model files.
`scripts/.models/` stores the cache; ordinary queries use local files only.
`scripts/semantic-index.sqlite` is a separate disposable SQLite database.
Content and model fingerprints reject stale vectors, and reindexing reuses
unchanged embeddings.
Once explicitly enabled by creating the semantic index, successful compilation
refreshes it from the local cache. Maintenance also runs an offline refresh.
Neither automatic refresh downloads a model; unavailable semantics remain a
visible lexical fallback rather than blocking canonical commits.

MCP hybrid search reports a lexical fallback if the cache or index is missing
or stale. The evaluator instead reports hybrid as unavailable or failed, with
no fabricated score. Missing expected article paths invalidate the fixture;
missed questions remain in the report. See the
[32-question measurement and limitations](storage-options.md#measured-retrieval).

To reuse an already downloaded cache in another installation, copy the whole
model cache with its `refs`, `snapshots` and `blobs` layout and preserve relative
symlinks. Copying only `model.onnx` or only the snapshot directory is insufficient.
The measured cache occupies about 465 MB on disk.

After moving the cache, explicitly reindex against that installation's current
canonical articles, then evaluate offline. Rebuild the semantic index rather
than raw-copying a SQLite file with possible WAL state. Restart that
installation's MCP process after code or root changes; do not stop unrelated
agent sessions.

## Migration and cutover

The migration gate prevents new-code legacy writers from completing after
canonical publication. Spooling preserves hook deliveries while that gate is
held. Processes already running old code still require an initial quiescence
check; the copied-corpus evaluation alone does not prove live cutover or recovery.

For a legacy installation:

1. Identify the exact repository and deploy the new gated entry points.
   Let old-code worker and maintenance processes finish before migration;
   do not stop unrelated interactive agents. New-code hooks can spool during
   the migration. For an older installation without this gate, pause captures.
2. Run `uv run python scripts/memory_migrate.py` in that repository.
   For rehearsal, use `--root /isolated/root --source-root /legacy/root`;
   this reads the legacy corpus and writes only the isolated destination.
3. Retain the tar under `reports/migration-backups/` and the original files.
   Migration stages the database, checks integrity and article hashes, and
   publishes only after validation. It preserves UTF-8 article/source bytes,
   archived source aliases, legacy state and recoverable contexts.
4. Inspect health, counts, source provenance and queued jobs. Repeated migration
   recognizes an initialized store; an unknown existing database stops the
   operation instead of being replaced.
5. Reuse the model cache if available, explicitly reindex, and run retrieval
   evaluation. Confirm direct article and source reads work without relying on
   exported Markdown.
6. Check the configured runtime, drain recoverable jobs, compile pending source
   batches, and inspect every failure or quarantine. A completed migration
   alone does not prove pipeline recovery.
7. Export and review drift, then run the integrated acceptance gate. Resume
   any processors you explicitly paused after checking its results.

Migration does not delete the legacy corpus, nested Git history, temporary
contexts or permanent-recovery directories.
Legacy reservations were not proof of durable processing. Capture reuses
retained recovery ranges only when their complete sanitized text matches the
transcript. Unconfirmed historical ranges are conservatively recaptured and
labelled `legacy_unverified`; this can introduce one-time duplicate summaries
but does not silently discard sessions based on an unproven checkpoint.

## Memory audits

For checks, use `MemoryStore(root, readonly=True)`. Keep full snapshots in
memory only. Save a short report with the affected IDs, counts and checks.
Do not create SQLite copies or JSON dumps for checks or individual edits.

If a repair requires a rollback point beyond a transaction, use
`MemoryStore.backup` once at `reports/backups/audit-rollback.sqlite`.
If that path is occupied, preserve it and resolve the previous repair
before starting another repair that needs a backup. Never use a second name.
After verifying the repair and database integrity, remove only the temporary
copy created by this repair. On failure or interruption, keep it and report
the path when possible. Leave user backups, migration archives and recovery
contexts untouched.

## Backup and restore

Use `MemoryStore.backup(destination)`, which calls SQLite's online backup API.
It builds the complete snapshot privately and publishes the destination
exclusively. An existing file or symlink, including one created during the
backup, is never overwritten. An interrupted backup does not publish a partial
destination.
Choose a new destination for each explicitly requested permanent backup.
The backup is a standalone rollback-journal snapshot, safe to move and open
read-only without WAL companions. Migration enables WAL after publishing the
snapshot at its final path; restore tooling must do the same before restarting
writers, using `MemoryStore(root).initialize()` on the validated installation.
For example, from the repository root:

```bash
PYTHONPATH=scripts uv run python -c 'from pathlib import Path; from memory_store import MemoryStore; MemoryStore(Path.cwd()).backup(Path("reports/backups/pre-maintenance.sqlite"))'
```

Retain the resulting database, migration tar and any export-conflict history.
The model cache is reusable; the semantic index is rebuildable.
Do not copy only `memory.sqlite` while a WAL database is active: committed data
can still reside in its WAL. SQLite explains these constraints in its
[WAL documentation](https://www.sqlite.org/wal.html).

Restore deliberately:

1. Stop this installation's hooks, workers, MCP process and maintenance
   scheduler. Prevent new captures during the restore window.
2. Preserve the current database with the backup API if it is readable.
   If it is damaged, preserve the stopped database and its WAL/SHM companions
   together for investigation; do not treat that raw set as a verified backup.
3. Validate the selected backup in an isolated root with integrity and content
   checks. Confirm its timestamp and understand which newer jobs or sources
   require recovery from the preserved current state.
4. Move the old database and companions to a uniquely named recovery location
   before installing the validated snapshot. Never attach stale WAL files to
   the restored database, and never erase the recovery location as cleanup.
5. Run health, recover newer work deliberately, regenerate exports and rebuild
   retrieval indexes. Verify provenance and checkpoint consistency before
   restarting the installation.

A Git checkout of exported articles is not a database restore. Article
revisions support inspection of canonical history; use validated changes for
targeted recovery instead of arbitrary SQL or filesystem replacement.
