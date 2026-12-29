from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import flush_service
import model_runtime
import runtime_config
from memory_export import ExportConflict
from memory_store import MemoryStore, StoreConflict
from model_runtime import ModelResult

SAVED = "**Context:** SQLite memory migration\n\n**Lessons Learned:**\n- Acquire the runtime lock before claiming a job."


@pytest.fixture
def store(tmp_path: Path, monkeypatch) -> MemoryStore:
    monkeypatch.setattr(runtime_config, "RUNTIME_CONFIG_FILE", tmp_path / "runtime-config.json")
    result = MemoryStore(tmp_path)
    result.initialize()
    async def forbidden(*args, **kwargs) -> ModelResult:
        raise AssertionError("Tests must explicitly stub every model call")
    monkeypatch.setattr(flush_service, "call_readonly_model", forbidden)
    def forbidden_spawn(*args, **kwargs):
        raise AssertionError("Tests must explicitly stub every subprocess launch")
    monkeypatch.setattr(flush_service.subprocess, "Popen", forbidden_spawn)
    return result


def stub_model(monkeypatch, response: str = SAVED) -> list[dict]:
    calls = []
    async def call(prompt: str, **kwargs) -> ModelResult:
        calls.append({"prompt": prompt, **kwargs})
        return ModelResult(text=response)
    monkeypatch.setattr(flush_service, "call_readonly_model", call)
    return calls


def enqueue(store: MemoryStore, identity: str = "s1", **metadata) -> str:
    return store.enqueue("Conversation context", {
        "session_id": identity, "agent": "codex", "provider": "openai",
        "captured_at": "2026-08-30T23:42:00+05:00", **metadata,
    }, identity=identity)


def test_worker_commits_original_date_once_and_recovers_without_context_file(store, monkeypatch) -> None:
    job_id = enqueue(store)
    calls = stub_model(monkeypatch)
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    source = store.read_source("daily/2026-08-30.md")
    assert source.count(SAVED) == 1
    assert "session=s1" in source
    assert "23:42" in source
    assert store.jobs()[0]["status"] == "done"
    assert (store.root / "daily/2026-08-30.md").read_text() == source
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    assert len(calls) == 1
    assert store.read_source("daily/2026-08-30.md") == source


def test_runtime_lock_is_acquired_before_claim_and_covers_model(store, monkeypatch) -> None:
    job_id = enqueue(store)
    held = []
    original_lock = flush_service.file_lock
    @contextmanager
    def lock(path: Path):
        assert path == store.root / "scripts/.locks/flush-llm.lock"
        with original_lock(path):
            held.append(path)
            try:
                yield
            finally:
                held.pop()
    monkeypatch.setattr(flush_service, "file_lock", lock)
    original_claim = store.claim_job
    def claim(*args, **kwargs):
        assert held
        assert kwargs["lease_seconds"] == 1500
        return original_claim(*args, **kwargs)
    monkeypatch.setattr(store, "claim_job", claim)
    async def call(prompt: str, **kwargs) -> ModelResult:
        assert held
        assert kwargs["timeout_seconds"] == 1200
        assert kwargs["task"] == "flush"
        assert not kwargs["cwd"].is_relative_to(store.root)
        return ModelResult(text=SAVED)
    monkeypatch.setattr(flush_service, "call_readonly_model", call)
    assert flush_service.process_jobs(store, job_id=job_id) == 0


@pytest.mark.parametrize("response", ["", " ", "prose without structure", "**Context:**", "**Lessons Learned:**\n- ", "FLUSH_ERROR: unavailable", "FLUSH_OK\nmore text"])
def test_malformed_output_retains_failed_job_and_never_creates_source(store, monkeypatch, response) -> None:
    job_id = enqueue(store)
    stub_model(monkeypatch, response)
    assert flush_service.process_jobs(store, job_id=job_id) == 1
    job = store.jobs()[0]
    assert job["status"] == "failed"
    assert job["context"] == "Conversation context"
    assert job["last_error"]
    assert store.list_sources() == []


def test_explicit_flush_ok_completes_without_source(store, monkeypatch) -> None:
    job_id = enqueue(store)
    calls = stub_model(monkeypatch, "FLUSH_OK")
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    assert store.jobs()[0]["status"] == "done"
    assert store.list_sources() == []
    assert len(calls) == 1


def test_export_failure_never_reexecutes_completed_model(store, monkeypatch) -> None:
    job_id = enqueue(store)
    calls = stub_model(monkeypatch)
    original_export = flush_service.export_memory
    def failed_export(*args, **kwargs):
        raise ExportConflict("Externally modified exports")
    monkeypatch.setattr(flush_service, "export_memory", failed_export)
    assert flush_service.process_jobs(store, job_id=job_id) == 1
    assert store.jobs()[0]["status"] == "done"
    monkeypatch.setattr(flush_service, "export_memory", original_export)
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    assert len(calls) == 1
    assert (store.root / "daily/2026-08-30.md").exists()


def test_missing_codex_retains_safe_repair_hint(store, monkeypatch, tmp_path: Path) -> None:
    config = tmp_path / "runtime-config.json"
    missing = tmp_path / "private-missing-cli"
    config.write_text(json.dumps({"flush_runtime": "codex", "codex_bin": str(missing)}))
    monkeypatch.setattr(runtime_config, "RUNTIME_CONFIG_FILE", config)
    monkeypatch.setattr(flush_service, "call_readonly_model", model_runtime.call_readonly_model)
    job_id = enqueue(store)
    assert flush_service.process_jobs(store, job_id=job_id) == 1
    job, = store.jobs()
    assert job["status"] == "failed"
    error = job["last_error"]
    assert "Codex CLI" in error and "codex_bin" in error
    assert str(missing) not in error and job["context"] not in error
    assert store.get_state("flush_worker")["last_error"] == error


def test_provider_failure_stops_batch_and_cools_down_other_workers(store, monkeypatch) -> None:
    first = enqueue(store)
    second = enqueue(store, "s2")
    calls = []
    async def failed(*args, **kwargs):
        calls.append(1)
        raise RuntimeError("Provider unavailable")
    monkeypatch.setattr(flush_service, "call_readonly_model", failed)
    assert flush_service.process_jobs(store, job_id=first, limit=20) == 1
    assert flush_service.process_jobs(store, job_id=second, limit=20) == 1
    jobs = {job["id"]: job for job in store.jobs()}
    assert jobs[first]["attempts"] == 1
    assert jobs[second]["attempts"] == 0
    assert calls == [1]
    stub_model(monkeypatch)
    assert flush_service.process_jobs(store, job_id=second, force=True) == 0


def test_provider_outage_does_not_permanently_quarantine_valid_context(store, monkeypatch):
    job_id = enqueue(store)
    async def failed(*args, **kwargs):
        raise RuntimeError("Provider unavailable")
    monkeypatch.setattr(flush_service, "call_readonly_model", failed)
    for _ in range(4):
        assert flush_service.process_jobs(store, job_id=job_id, force=True) == 1
    assert store.jobs()[0]["status"] == "failed"


def test_quarantine_counts_only_malformed_responses_not_provider_failures(store, monkeypatch):
    job_id = enqueue(store, malformed_attempts=999)
    async def failed(*args, **kwargs):
        raise RuntimeError("Provider unavailable")
    monkeypatch.setattr(flush_service, "call_readonly_model", failed)
    for _ in range(2):
        assert flush_service.process_jobs(store, job_id=job_id, force=True) == 1
    stub_model(monkeypatch, "malformed")
    assert flush_service.process_jobs(store, job_id=job_id, force=True) == 1
    assert store.jobs()[0]["status"] == "failed"
    assert flush_service.process_jobs(store, job_id=job_id, force=True) == 1
    assert store.jobs()[0]["status"] == "failed"
    assert flush_service.process_jobs(store, job_id=job_id, force=True) == 1
    assert store.jobs()[0]["status"] == "quarantined"
    assert store.jobs()[0]["attempts"] == 5


def test_rejected_lease_cannot_increment_the_malformed_counter(store):
    job_id = enqueue(store)
    for expected_status in ("failed", "failed", "quarantined"):
        lease = store.claim_job(job_id, force=True)
        with pytest.raises(StoreConflict):
            store.fail_job(job_id, "not-this-lease", "Malformed response", malformed_limit=3)
        store.fail_job(job_id, lease["lease_token"], "Malformed response", malformed_limit=3)
        assert store.jobs()[0]["status"] == expected_status


def test_positional_bridge_reuses_migrated_recovery_range(store, monkeypatch):
    from memory_migrate import import_recovery_contexts
    path = store.root / "scripts/import-flush-019fd1a2-ea5e-7911-893c-a952b63155fa-3-7-20260905-120000.md"
    path.write_text("Context to preserve\r\n")
    import_recovery_contexts(store, store.root)
    calls = stub_model(monkeypatch)
    assert flush_service.main([str(path), "019fd1a2-ea5e-7911-893c-a952b63155fa", "--root", str(store.root)]) == 0
    assert len(store.jobs()) == 1
    assert len(calls) == 1
    assert path.exists()


def test_expired_job_lease_is_recovered(store, monkeypatch) -> None:
    job_id = enqueue(store)
    store.claim_job(job_id)
    with store.transaction() as connection:
        connection.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (job_id,))
    stub_model(monkeypatch)
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    assert store.jobs()[0]["attempts"] == 2
    assert store.jobs()[0]["status"] == "done"


@pytest.mark.parametrize("outcome", ["success", "provider", "malformed"])
def test_sleep_during_model_call_retains_outcome_without_repeating_call(store, monkeypatch, outcome):
    job_id = enqueue(store)
    async def after_sleep(*args, **kwargs):
        with store.transaction() as connection:
            connection.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (job_id,))
        if outcome == "provider":
            raise RuntimeError("private provider diagnostic")
        return ModelResult(text=SAVED if outcome == "success" else "invalid")
    monkeypatch.setattr(flush_service, "call_readonly_model", after_sleep)
    assert flush_service.process_jobs(store, job_id=job_id) == (0 if outcome == "success" else 1)
    job = store.jobs()[0]
    assert job["status"] == ("done" if outcome == "success" else "failed")
    assert job["attempts"] == 1
    assert "private" not in (job["last_error"] or "")
    if outcome == "success":
        assert store.read_source("daily/2026-08-30.md").count(SAVED) == 1
    else:
        assert store.list_sources() == []


@pytest.mark.parametrize("provider_failure", [False, True])
def test_sleep_recovery_never_steals_a_reassigned_job(store, monkeypatch, provider_failure):
    job_id = enqueue(store)
    replacement = []
    async def reassigned(*args, **kwargs):
        with store.transaction() as connection:
            connection.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (job_id,))
        replacement.append(store.claim_job(job_id))
        if provider_failure:
            raise RuntimeError("provider failed")
        return ModelResult(text=SAVED)
    monkeypatch.setattr(flush_service, "call_readonly_model", reassigned)
    assert flush_service.process_jobs(store, job_id=job_id) == 1
    job = store.jobs()[0]
    assert job["status"] == "running"
    assert job["lease_token"] == replacement[0]["lease_token"]
    assert store.list_sources() == []
    assert not store.get_state("flush_worker", {}).get("cooldown_until")


def test_lease_storage_error_is_not_recorded_as_provider_failure(store, monkeypatch):
    job_id = enqueue(store)
    stub_model(monkeypatch)
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("database temporarily unavailable")
    monkeypatch.setattr(store, "renew_job_lease", unavailable)
    with pytest.raises(sqlite3.OperationalError):
        flush_service.process_jobs(store, job_id=job_id)
    job = store.jobs()[0]
    assert job["status"] == "running"
    assert job["last_error"] is None
    assert not store.get_state("flush_worker", {}).get("cooldown_until")


def test_cancellation_is_not_masked_by_lease_renewal(store, monkeypatch):
    job_id = enqueue(store)
    async def interrupted(*args, **kwargs):
        raise KeyboardInterrupt
    def lost(*args, **kwargs):
        raise StoreConflict("lease changed")
    monkeypatch.setattr(flush_service, "call_readonly_model", interrupted)
    monkeypatch.setattr(store, "renew_job_lease", lost)
    with pytest.raises(KeyboardInterrupt):
        flush_service.process_jobs(store, job_id=job_id)
    assert store.jobs()[0]["status"] == "running"
    assert store.list_sources() == []


def test_two_workers_do_not_duplicate_model_call_or_source(store, monkeypatch) -> None:
    job_id = enqueue(store)
    calls = stub_model(monkeypatch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _: flush_service.process_jobs(store, job_id=job_id), range(2)))
    assert statuses == [0, 0]
    assert len(calls) == 1
    assert store.read_source("daily/2026-08-30.md").count(SAVED) == 1


def test_cli_preserves_and_deduplicates_positional_context_file(store, monkeypatch) -> None:
    path = store.root / "context.md"
    path.write_text("Conversation context")
    calls = stub_model(monkeypatch)
    arguments = [str(path), "s1", "--root", str(store.root), "--captured-at", "2026-08-29T18:00:00+05:00"]
    assert flush_service.main(arguments) == 0
    assert flush_service.main(arguments) == 0
    assert path.read_text() == "Conversation context"
    assert len(store.jobs()) == 1
    assert len(calls) == 1
    assert store.read_source("daily/2026-08-29.md") is not None


def test_drain_honors_limit_and_retry_failed_excludes_pending(store, monkeypatch) -> None:
    for index in range(3):
        enqueue(store, f"s{index}")
    calls = stub_model(monkeypatch)
    assert flush_service.main(["--root", str(store.root), "--drain", "--limit", "2"]) == 0
    assert len(calls) == 2
    assert flush_service.main(["--root", str(store.root), "--retry-failed"]) == 0
    assert len(calls) == 2
    assert sum(job["status"] == "pending" for job in store.jobs()) == 1


def test_repeated_malformed_job_is_quarantined(store, monkeypatch) -> None:
    job_id = enqueue(store)
    stub_model(monkeypatch, "malformed")
    for _ in range(3):
        assert flush_service.process_jobs(store, job_id=job_id, force=True) == 1
    assert store.jobs()[0]["status"] == "quarantined"
    assert flush_service.process_jobs(store, job_id=job_id, force=True) == 0
    assert store.jobs()[0]["attempts"] == 3


def test_compilation_args_use_canonical_backlog_and_evening_cutoff(store) -> None:
    store.import_source("daily/2026-09-05.md", "Today's source")
    before = datetime.fromisoformat("2026-09-05T21:00:00+05:00")
    after = datetime.fromisoformat("2026-09-05T22:00:00+05:00")
    assert flush_service.compilation_args(store, before) is None
    assert flush_service.compilation_args(store, after) == []
    store.import_source("daily/2026-09-04.md", "Yesterday's source")
    assert flush_service.compilation_args(store, before) == ["--skip-today"]


def test_compile_trigger_is_detached_and_debounced_across_invocations(store, monkeypatch) -> None:
    script = store.root / "scripts/compile.py"
    script.write_text("# Compiler stub")
    store.import_source("daily/2026-01-01.md", "Past-day backlog")
    calls = []
    def spawn(command, **kwargs):
        calls.append((command, kwargs))
        assert not kwargs["stdout"].closed
        return SimpleNamespace(pid=1234)
    monkeypatch.setattr(flush_service.subprocess, "Popen", spawn)
    assert flush_service.maybe_trigger_compilation(store) == 0
    assert flush_service.maybe_trigger_compilation(store) == 0
    assert len(calls) == 1
    assert calls[0][0][:2] == [flush_service.sys.executable, str(script)]
    assert calls[0][1]["start_new_session"] is True
    assert calls[0][1]["stdin"] == flush_service.subprocess.DEVNULL
    assert calls[0][1]["env"]["MEMORY_COMPILER_INTERNAL"] == "1"
    assert calls[0][1]["stdout"].closed
    assert store.get_state("compile_trigger")["pid"] == 1234


def test_main_triggers_compile_after_success_and_never_after_failure(store, monkeypatch) -> None:
    job_id = enqueue(store)
    stub_model(monkeypatch)
    triggered = []
    monkeypatch.setattr(flush_service, "maybe_trigger_compilation", lambda current: triggered.append(current.root) or 0)
    assert flush_service.main(["--root", str(store.root), "--job-id", job_id]) == 0
    assert triggered == [store.root]
    second = enqueue(store, "second")
    stub_model(monkeypatch, "invalid")
    assert flush_service.main(["--root", str(store.root), "--job-id", second]) == 1
    assert triggered == [store.root]


def test_compiler_spawn_failure_keeps_backlog_and_does_not_record_successful_trigger(store, monkeypatch) -> None:
    (store.root / "scripts/compile.py").write_text("# Compiler stub")
    store.import_source("daily/2026-01-01.md", "Past-day backlog")
    def failed(*args, **kwargs):
        raise OSError("Cannot spawn")
    monkeypatch.setattr(flush_service.subprocess, "Popen", failed)
    assert flush_service.maybe_trigger_compilation(store) == 1
    assert store.get_state("compile_trigger", {}) == {}
    assert store.get_state("pipeline")["last_compile"]["status"] == "failed"
    assert store.read_source("daily/2026-01-01.md") == "Past-day backlog"


def test_compile_trigger_debounce_does_not_hide_work_forever(store, monkeypatch) -> None:
    (store.root / "scripts/compile.py").write_text("# Compiler stub")
    store.import_source("daily/2026-01-01.md", "Past-day backlog")
    store.set_state("compile_trigger", {"requested_at": flush_service.time.time() - 31 * 60})
    calls = []
    monkeypatch.setattr(flush_service.subprocess, "Popen", lambda *args, **kwargs: calls.append(args) or SimpleNamespace(pid=1234))
    assert flush_service.maybe_trigger_compilation(store) == 0
    assert len(calls) == 1


def stub_codex(store, monkeypatch, response: str) -> list[dict]:
    calls = []

    def run(prompt, **kwargs):
        schema = kwargs["output_schema"]
        calls.append({"prompt": prompt, "schema": json.loads(schema.read_text()), "path": schema})
        return response

    config = store.root / "runtime-config.json"
    config.write_text(json.dumps({"flush_runtime": "codex"}))
    monkeypatch.setattr(runtime_config, "RUNTIME_CONFIG_FILE", config)
    monkeypatch.setattr(flush_service, "call_readonly_model", model_runtime.call_readonly_model)
    monkeypatch.setattr(model_runtime, "run_codex_prompt", run)
    return calls


def codex_entry(context=None, exchanges=None, lessons=None) -> str:
    return json.dumps({"entry": {
        "Context": context,
        "Key Exchanges": [] if exchanges is None else exchanges,
        "Lessons Learned": [] if lessons is None else lessons,
        "Decisions Made": [],
        "Action Items": [],
    }})


def test_codex_worker_renders_wrapped_items_once(store, monkeypatch) -> None:
    job_id = enqueue(store)
    response = codex_entry(
        context="SQLite memory migration",
        lessons=["Acquire the runtime lock\nbefore claiming a job."],
    )
    calls = stub_codex(store, monkeypatch, response)
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    assert flush_service.process_jobs(store, job_id=job_id, force=True) == 0
    call, = calls
    assert not call["path"].exists()
    assert call["schema"]["required"] == ["entry"]
    assert "Conversation context" in call["prompt"]
    assert "JSON" in call["prompt"]
    assert "**Lessons Learned:**" not in call["prompt"]
    assert store.read_source("daily/2026-08-30.md").count(SAVED) == 1


def test_codex_worker_sanitizes_and_keeps_model_text_inside_item(store, monkeypatch) -> None:
    job_id = enqueue(store)
    token = "sk-" + "A" * 24
    response = codex_entry(exchanges=[f"Rotate {token}\n### Session (00:00)"])
    stub_codex(store, monkeypatch, response)
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    source = store.read_source("daily/2026-08-30.md")
    assert token not in source
    assert "- Rotate [REDACTED_KEY] ### Session (00:00)" in source
    assert source.count("\n### Session (00:00)") == 0


def test_codex_explicit_no_memory(store, monkeypatch) -> None:
    job_id = enqueue(store)
    stub_codex(store, monkeypatch, '{"entry":"FLUSH_OK"}')
    assert flush_service.process_jobs(store, job_id=job_id) == 0
    assert store.jobs()[0]["status"] == "done"
    assert store.list_sources() == []


@pytest.mark.parametrize("response", [
    "private prose", "FLUSH_OK", '{"entry":null}', '{"entry":{}}',
    '{"entry":"FLUSH_OK","extra":"private"}',
    '{"entry":{"Context":"private"},"entry":"FLUSH_OK"}',
    codex_entry(),
    codex_entry(context="valid", exchanges=[" "]),
    codex_entry(exchanges="private"),
    codex_entry(context="private\ud800"),
    codex_entry(context="private\x00"),
])
def test_bad_codex_shape_retains_job_without_provider_cooldown(store, monkeypatch, response) -> None:
    job_id = enqueue(store)
    stub_codex(store, monkeypatch, response)
    assert flush_service.process_jobs(store, job_id=job_id) == 1
    job, = store.jobs()
    assert job["status"] == "failed"
    assert "private" not in job["last_error"]
    assert job["context"] == "Conversation context"
    assert store.get_state("job_malformed_attempts:" + job_id, 0) == 1
    assert not store.get_state("flush_worker", {}).get("cooldown_until")
    assert store.list_sources() == []


def test_daily_is_published_before_next_model_call(store, monkeypatch):
    first = enqueue(store)
    enqueue(store, "s2")
    observations = []

    async def extract(prompt, **kwargs):
        path = store.root / "daily/2026-08-30.md"
        observations.append(path.read_text().count(SAVED) if path.exists() else 0)
        return ModelResult(text=SAVED)

    monkeypatch.setattr(flush_service, "call_readonly_model", extract)
    assert flush_service.process_jobs(store, limit=3) == 0
    assert observations == [0, 1]
    assert store.read_source("daily/2026-08-30.md").count(SAVED) == 2
    assert flush_service.process_jobs(store, job_id=first) == 0
    assert observations == [0, 1]


def test_busy_background_worker_coalesces_hooks_and_hands_off_pending_jobs(store, monkeypatch):
    import capture_service

    enqueue(store)
    wakeups = []
    calls = []

    async def extract(prompt, **kwargs):
        calls.append(True)
        pending = enqueue(store, "new")
        assert capture_service.spawn_worker(store, [pending])
        assert flush_service.main(["--root", str(store.root), "--background"]) == 0
        assert not wakeups
        return ModelResult(text=SAVED)

    monkeypatch.setattr(capture_service.subprocess, "Popen",
                        lambda cmd, **kw: wakeups.append(cmd))
    monkeypatch.setattr(flush_service, "call_readonly_model", extract)
    args = ["--root", str(store.root), "--background", "--limit", "1"]
    assert flush_service.main(args) == 0
    assert len(calls) == 1
    assert len(wakeups) == 1 and "--background" in wakeups[0]
    assert len(store.jobs(["pending"])) == 1
    stub_model(monkeypatch)
    assert flush_service.main(args) == 0
    assert len(store.jobs(["done"])) == 2
    assert len(wakeups) == 1


def test_background_does_not_respawn_into_provider_cooldown(store, monkeypatch):
    enqueue(store)
    enqueue(store, "second")

    async def offline(*args, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(flush_service, "call_readonly_model", offline)
    assert flush_service.main(["--root", str(store.root), "--background"]) == 1
    assert [j["status"] for j in store.jobs()] == ["failed", "pending"]


def test_background_budget_sleeps_without_lease_or_model_lock(store, monkeypatch):
    from capture_spool import try_file_lock
    import time

    config = store.root / "runtime-config.json"
    config.write_text(json.dumps({"flush_runtime": "codex", "codex_flush_limit_per_10m": 2}))
    monkeypatch.setattr(runtime_config, "RUNTIME_CONFIG_FILE", config)
    store.event("flush_complete", "first")
    store.event("flush_failed", "not a completion")
    now = time.time()
    assert store.next_background_flush(2, now) is None
    store.event("flush_complete", "second")
    assert store.next_background_flush(2, now) is None  # idle
    job_id = enqueue(store)
    assert 598 < store.next_background_flush(2, now) - now <= 601
    sleeps = []

    def advance(delay):
        assert store.jobs()[0]["attempts"] == 0
        with try_file_lock(store.root / "scripts/.locks/flush-llm.lock") as free:
            assert free
        sleeps.append(delay)
        with store.transaction() as db:
            db.execute("UPDATE runtime_events SET created='2000-01-01T00:00:00+00:00'")

    monkeypatch.setattr(flush_service.time, "sleep", advance)
    calls = stub_model(monkeypatch)
    assert flush_service.main(["--root", str(store.root), "--background"]) == 0
    assert sleeps and len(calls) == 1
    assert store.jobs()[0]["id"] == job_id and store.jobs()[0]["status"] == "done"


def test_rate_limit_callback_reports_pending_cli_retry_and_does_not_repeat_job(store, monkeypatch):
    import time
    job_id = enqueue(store)
    seen = []

    async def limited(prompt, **kwargs):
        retry_at = time.time() + 522
        kwargs["on_rate_limit"](retry_at)
        seen.append((retry_at, store.get_state("flush_rate_limit")))
        return ModelResult(text=SAVED)

    monkeypatch.setattr(flush_service, "call_readonly_model", limited)
    assert flush_service.process_jobs(store, limit=3) == 0
    (until, notice), = seen
    assert notice == {"job_id": job_id, "attempt": 1, "retry_at": until}
    assert store.jobs()[0]["attempts"] == 1


def batch_model(store, monkeypatch, respond):
    config = store.root / "runtime-config.json"
    config.write_text(json.dumps({"flush_runtime": "codex", "codex_flush_batch_size": 3}))
    monkeypatch.setattr(runtime_config, "RUNTIME_CONFIG_FILE", config)
    calls = []

    async def call(prompt, **kwargs):
        schema = json.loads(kwargs["codex_output_schema"].read_text())
        calls.append((prompt, schema))
        return ModelResult(text=respond(prompt, schema), runtime="codex")

    monkeypatch.setattr(flush_service, "call_readonly_model", call)
    return calls


def batch_enqueue(store, name, day=1, size=1):
    return store.enqueue(name * size, {
        "session_id": name, "captured_at": f"2026-10-{day:02d}T12:05:00+05:00"
    }, identity=name)


def test_batch_maps_reversed_answers_to_dates_and_counts_one_request(store, monkeypatch):
    import time
    ids = [batch_enqueue(store, name, i) for i, name in enumerate(("alpha", "beta", "gamma"), 1)]
    batch_enqueue(store, "next", 4)
    store.event("flush_complete", "pre-upgrade")

    def reply(prompt, schema):
        items = json.loads(prompt.split("\n## Independent conversations\n\n")[1])
        assert set(items) == set(schema["required"]) == set(schema["properties"])
        assert not schema["additionalProperties"]
        assert list(items.values()) == ["alpha", "beta", "gamma"]
        assert all(jid not in prompt for jid in ids)
        return json.dumps({key: ({"entry": "FLUSH_OK"} if name == "beta"
                                else json.loads(codex_entry(context=f"Saved {name}")))
                           for key, name in reversed(items.items())})

    calls = batch_model(store, monkeypatch, reply)
    assert flush_service.process_jobs(store, limit=3, background=True) == 0
    assert len(calls) == 1
    assert [j["status"] for j in store.jobs()] == ["done", "done", "done", "pending"]
    assert store.next_background_flush(2, time.time()) is not None
    assert store.next_background_flush(3, time.time()) is None
    for name, day in (("alpha", 1), ("gamma", 3)):
        raw = store.read_source(f"daily/2026-10-0{day}.md")
        assert raw.count(f"Saved {name}") == 1
        assert (store.root / f"daily/2026-10-0{day}.md").read_text() == raw
    assert store.read_source("daily/2026-10-02.md") is None
    with store.connect(readonly=True) as db:
        events = [json.loads(r[0]) for r in db.execute(
            "SELECT detail FROM runtime_events WHERE kind='flush_request'")]
    assert len(events) == 1 and events[0]["job_ids"] == ids
    assert "alpha" not in json.dumps(events)


@pytest.mark.parametrize("bad", ["missing", "empty", "wrong_type"])
def test_one_corrupt_result_does_not_repeat_valid_siblings(store, monkeypatch, bad):
    ids = [batch_enqueue(store, name) for name in ("alpha", "beta", "gamma")]

    def reply(prompt, schema):
        a, b, c = schema["required"]
        results = {a: json.loads(codex_entry(context="Saved alpha")), c: {"entry": "FLUSH_OK"}}
        if bad != "missing":
            results[b] = {"entry": {} if bad == "empty" else "private input"}
        return json.dumps(results)

    calls = batch_model(store, monkeypatch, reply)
    assert flush_service.process_jobs(store, limit=3, background=True) == 1
    assert len(calls) == 1
    assert [j["status"] for j in store.jobs()] == ["done", "failed", "done"]
    assert "private" not in store.jobs()[1]["last_error"]
    assert store.get_state("job_malformed_attempts:" + ids[1]) == 1
    assert not store.get_state("flush_worker", {}).get("cooldown_until")
    assert store.read_source("daily/2026-10-01.md").count("Saved alpha") == 1
    batch_enqueue(store, "fourth")
    single = stub_model(monkeypatch)
    assert flush_service.process_jobs(store, job_id=ids[1], force=True) == 0
    assert len(single) == 1 and "fourth" not in single[0]["prompt"]
    assert store.jobs()[-1]["status"] == "pending"


def test_batch_provider_error_keeps_every_context_and_spends_one_slot(store, monkeypatch):
    for name in ("alpha", "beta", "gamma", "delta"):
        batch_enqueue(store, name)

    def offline(*args):
        raise RuntimeError("private error")

    calls = batch_model(store, monkeypatch, offline)
    assert flush_service.process_jobs(store, limit=4, background=True) == 1
    assert len(calls) == 1 and store.get_state("flush_worker")["cooldown_until"]
    assert [j["status"] for j in store.jobs()] == ["failed"] * 3 + ["pending"]
    for job in store.jobs()[:3]:
        assert job["context"] and "private" not in job["last_error"]
        assert not store.get_state("job_malformed_attempts:" + job["id"])


def test_batch_respects_aggregate_size_and_job_limit(store, monkeypatch):
    for name in "ABCD":
        batch_enqueue(store, name, size=16000)

    def reply(prompt, schema):
        if schema["required"] == ["entry"]:
            return '{"entry":"FLUSH_OK"}'
        return json.dumps({k: {"entry": "FLUSH_OK"} for k in schema["required"]})

    calls = batch_model(store, monkeypatch, reply)
    assert flush_service.process_jobs(store, limit=3, background=True) == 0
    assert [len(schema["required"]) for _, schema in calls] == [2, 1]
    assert len(store.jobs(["pending"])) == 1


def test_batch_lease_reassignment_cannot_publish_stale_item(store, monkeypatch):
    a, b = [batch_enqueue(store, name) for name in ("alpha", "beta")]

    def reassign(prompt, schema):
        with store.transaction() as db:
            db.execute("UPDATE jobs SET lease_until=0 WHERE id=?", (a,))
        store.claim_job(a)
        return json.dumps({k: json.loads(codex_entry(context="Retained item"))
                           for k in schema["required"]})

    batch_model(store, monkeypatch, reassign)
    assert flush_service.process_jobs(store, limit=2, background=True) == 1
    assert [j["status"] for j in store.jobs()] == ["running", "done"]
    assert store.read_source("daily/2026-10-01.md").count("Retained item") == 1


@pytest.mark.parametrize("size", [0, -1, 4, True, 2.5, "3"])
def test_invalid_batch_size_does_not_claim_jobs(store, monkeypatch, size):
    batch_enqueue(store, "alpha")
    config = store.root / "runtime-config.json"
    config.write_text(json.dumps({"flush_runtime": "codex", "codex_flush_batch_size": size}))
    monkeypatch.setattr(runtime_config, "RUNTIME_CONFIG_FILE", config)
    with pytest.raises(ValueError, match="codex_flush_batch_size"):
        flush_service.process_jobs(store, limit=2, background=True)
    assert store.jobs()[0]["attempts"] == 0


@pytest.mark.parametrize("bad", ["duplicate", "unknown", "invalid_json"])
def test_batch_ambiguous_envelope_fails_closed(store, monkeypatch, bad):
    for name in ("alpha", "beta"):
        batch_enqueue(store, name)

    def ambiguous(prompt, schema):
        keys = schema["required"]
        raw = json.dumps({key: {"entry": "FLUSH_OK"} for key in keys})
        if bad == "invalid_json":
            return raw[:-1]
        key = keys[0] if bad == "duplicate" else "unexpected"
        return raw[:-1] + ', "' + key + '": {"entry": "FLUSH_OK"}}'

    batch_model(store, monkeypatch, ambiguous)
    assert flush_service.process_jobs(store, limit=2, background=True) == 1
    assert [j["status"] for j in store.jobs()] == ["failed", "failed"]
    assert store.read_source("daily/2026-10-01.md") is None


def test_background_retries_solo_then_batches_fresh_jobs(store, monkeypatch):
    for name in ("alpha", "beta", "gamma", "delta"):
        batch_enqueue(store, name)
    retry = store.claim_job()
    store.fail_job(retry["id"], retry["lease_token"], "transient", delay_seconds=0)

    def reply(prompt, schema):
        if schema["required"] == ["entry"]:
            assert "alpha" in prompt and "beta" not in prompt
            return '{"entry": "FLUSH_OK"}'
        return json.dumps({k: {"entry": "FLUSH_OK"} for k in schema["required"]})

    calls = batch_model(store, monkeypatch, reply)
    assert flush_service.process_jobs(store, limit=4, background=True) == 0
    assert [len(schema["required"]) for _, schema in calls] == [1, 3]
    assert [j["attempts"] for j in store.jobs()] == [2, 1, 1, 1]


def test_batch_counts_retry_notices_once_per_request(store, monkeypatch):
    for name in ("alpha", "beta", "gamma"):
        batch_enqueue(store, name)
    batch_model(store, monkeypatch, None)

    async def throttled(prompt, **kwargs):
        kwargs["on_rate_limit"](1234.0)
        schema = json.loads(kwargs["codex_output_schema"].read_text())
        return ModelResult(text=json.dumps({k: {"entry": "FLUSH_OK"} for k in schema["required"]}),
                           runtime="codex")

    monkeypatch.setattr(flush_service, "call_readonly_model", throttled)
    assert flush_service.process_jobs(store, limit=3, background=True) == 0
    with store.connect(readonly=True) as db:
        events = [json.loads(r[0]) for r in db.execute(
            "SELECT detail FROM runtime_events WHERE kind='flush_request'")]
    assert len(events) == 1 and events[0]["http_429"] == 1 and events[0]["duration_ms"] >= 0
    assert len(store.jobs(["done"])) == 3
