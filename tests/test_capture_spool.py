from __future__ import annotations

import builtins
import errno
import importlib.util
import io
import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier, Event
from types import SimpleNamespace

import pytest

import capture_spool
from locking import file_lock
from memory_store import MemoryStore, StoreConflict
from memory_export import export_memory


@pytest.fixture(autouse=True)
def no_external_work(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("Spool tests must mock every process launch")
    monkeypatch.setattr(capture_spool.subprocess, "Popen", forbidden)
    monkeypatch.setattr(capture_spool, "spawn_worker", forbidden)


def load_hook(name: str, root: Path, monkeypatch):
    monkeypatch.delenv("CLAUDE_INVOKED_BY", raising=False)
    monkeypatch.delenv("MEMORY_COMPILER_INTERNAL", raising=False)
    path = Path(__file__).resolve().parents[1] / "hooks" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", root)
    monkeypatch.setattr(module, "SCRIPTS_DIR", root / "scripts")
    return module


def transcript(path: Path, *, codex: bool) -> str:
    text = "Full beginning password=super-secret-value " + "important knowledge " * 3000 + " COMPLETE END"
    if codex:
        rows = [
            {"type": "session_meta", "payload": {"id": "s1", "cwd": "/project", "model_provider": "openai"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": text}},
        ]
    else:
        rows = [{"message": {"role": "user", "content": text}}]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    return text


@pytest.mark.parametrize("name", ["codex-stop", "pre-compact", "session-end"])
def test_blocked_hook_returns_promptly_after_complete_sanitized_spool(tmp_path, monkeypatch, name) -> None:
    module = load_hook(name, tmp_path, monkeypatch)
    path = tmp_path / "session.jsonl"
    transcript(path, codex=name == "codex-stop")
    payload = {"transcript_path": str(path), "session_id": "s1", "cwd": "/project", "secret": "NEVER PERSIST RAW PAYLOAD"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    spawned = []
    def spawn(command, **kwargs):
        files = list((tmp_path / "reports/capture-spool").glob("*.json"))
        assert len(files) == 1  # Durability comes before process launch.
        spawned.append((command, kwargs))
        return SimpleNamespace(pid=1234)
    monkeypatch.setattr(capture_spool.subprocess, "Popen", spawn)
    held, release = Event(), Event()
    def hold_migration():
        with file_lock(tmp_path / "scripts/.locks/migration.lock"):
            held.set()
            assert release.wait(3)
    with ThreadPoolExecutor(max_workers=1) as pool:
        holder = pool.submit(hold_migration)
        assert held.wait(1)
        started = time.monotonic()
        try:
            assert module.main() == 0
            assert time.monotonic() - started < 1
        finally:
            release.set()
        holder.result(timeout=2)
    files = list((tmp_path / "reports/capture-spool").glob("*.json"))
    serialized = files[0].read_text()
    entry = json.loads(serialized)
    assert "Full beginning" in entry["context"]
    assert "COMPLETE END" in entry["context"]
    assert len(entry["context"]) > 50000
    assert "super-secret-value" not in serialized
    assert "NEVER PERSIST RAW PAYLOAD" not in serialized
    assert entry["metadata"]["session_id"] == "s1"
    assert entry["metadata"]["cwd"] == "/project"
    assert spawned[0][1]["start_new_session"] is True
    assert spawned[0][1]["stdin"] == capture_spool.subprocess.DEVNULL
    assert not MemoryStore(tmp_path).db_path.exists()


def test_spawn_failure_retains_spool_and_records_only_failure_category(tmp_path, monkeypatch) -> None:
    path = tmp_path / "session.jsonl"
    transcript(path, codex=True)
    def fail(*args, **kwargs):
        raise OSError("credentials password=do-not-log-this")
    monkeypatch.setattr(capture_spool.subprocess, "Popen", fail)
    status = capture_spool._spool_hook(tmp_path, json.dumps({"transcript_path": str(path)}), agent="codex", source="hook:stop")
    assert status == 1
    assert len(list((tmp_path / "reports/capture-spool").glob("*.json"))) == 1
    events = list((tmp_path / "reports/capture-spool/failures").glob("*.json"))
    assert json.loads(events[0].read_text())["reason"] == "importer_spawn_failed"
    assert "do-not-log-this" not in events[0].read_text()


def test_import_is_idempotent_bounded_and_never_advances_checkpoints(tmp_path) -> None:
    store = MemoryStore(tmp_path)
    store.initialize()
    content = "Beginning " + "complete source " * 3000 + "end"
    metadata = {"session_id": "s1", "agent": "codex", "transcript_path": "/session.jsonl", "captured_at": "2026-09-05T12:00:00+05:00"}
    path = capture_spool.persist_spooled_context(tmp_path, content, metadata)
    first = capture_spool.import_spooled_contexts(store)
    assert len(first) > 1
    assert "".join(job["context"] for job in store.jobs()) == content
    assert all(len(job["context"]) <= capture_spool.MAX_JOB_CHARS for job in store.jobs())
    assert store.get_state("capture_checkpoints", {}) == {}
    assert not path.exists()
    assert (path.parent / "imported" / path.name).is_file()
    capture_spool.persist_spooled_context(tmp_path, content, {**metadata, "captured_at": "2026-09-05T12:01:00+05:00"})
    assert capture_spool.import_spooled_contexts(store) == first
    assert len(store.jobs()) == len(first)
    assert store.get_state("capture_checkpoints", {}) == {}


def test_staged_import_leaves_original_spool_untouched(tmp_path) -> None:
    source = tmp_path / "original"
    path = capture_spool.persist_spooled_context(source, "Durable source", {"session_id": "s1"})
    before = path.read_bytes()
    store = MemoryStore(tmp_path / "staged")
    store.initialize()
    first = capture_spool.import_spooled_contexts(store, source_root=source, archive=False)
    assert first == capture_spool.import_spooled_contexts(store, source_root=source, archive=False)
    assert path.read_bytes() == before
    assert not (path.parent / "imported").exists()
    with pytest.raises(ValueError, match="archive=False"):
        capture_spool.import_spooled_contexts(store, source_root=source)


def test_invalid_or_modified_spool_is_retained(tmp_path) -> None:
    store = MemoryStore(tmp_path)
    store.initialize()
    path = capture_spool.persist_spooled_context(tmp_path, "Original", {"session_id": "s1"})
    payload = json.loads(path.read_text())
    payload["context"] = "Changed after publication"
    path.write_text(json.dumps(payload))
    assert capture_spool.import_spooled_contexts(store) == []
    assert path.exists()
    assert store.jobs() == []


def test_importer_waits_outside_hook_and_retains_spool_without_database(tmp_path) -> None:
    path = capture_spool.persist_spooled_context(tmp_path, "Durable source", {"session_id": "s1"})
    assert capture_spool.main(["--root", str(tmp_path), "--no-flush"]) == 0
    assert path.exists()


def test_concurrent_identical_capture_keeps_first_complete_spool(tmp_path, monkeypatch) -> None:
    rendezvous = Barrier(2)
    original = capture_spool.atomic_write
    def concurrent_write(path, content):
        rendezvous.wait(timeout=2)
        original(path, content)
    monkeypatch.setattr(capture_spool, "atomic_write", concurrent_write)
    def persist(index: int):
        return capture_spool.persist_spooled_context(tmp_path, "Same complete context", {
            "session_id": "s1", "captured_at": f"2026-09-05T12:00:0{index}+05:00",
        })
    with ThreadPoolExecutor(max_workers=2) as pool:
        paths = list(pool.map(persist, range(2)))
    assert paths[0] == paths[1]
    assert json.loads(paths[0].read_text())["context"] == "Same complete context"
    assert len(list(paths[0].parent.glob("*.json"))) == 1


def test_importer_rechecks_canonical_after_waiting_for_publication(tmp_path) -> None:
    capture_spool.persist_spooled_context(tmp_path, "Durable source", {"session_id": "s1"})
    entered = Event()
    def importer():
        entered.set()
        return capture_spool.main(["--root", str(tmp_path), "--no-flush"])
    with ThreadPoolExecutor(max_workers=1) as pool:
        with file_lock(tmp_path / "scripts/.locks/migration.lock"):
            future = pool.submit(importer)
            assert entered.wait(1)
            assert not future.done()
            MemoryStore(tmp_path).initialize()
        assert future.result(timeout=2) == 0
    assert MemoryStore(tmp_path).jobs()[0]["context"] == "Durable source"


def test_missing_transcript_event_never_persists_raw_payload(tmp_path) -> None:
    assert capture_spool._spool_hook(tmp_path, '{"password":"RAW SECRET"}', agent="codex", source="hook:stop") == 1
    event = next((tmp_path / "reports/capture-spool/failures").glob("*.json")).read_text()
    assert "missing_transcript_path" in event
    assert "RAW SECRET" not in event


def test_available_hook_gate_preserves_existing_hook_behavior(tmp_path) -> None:
    observed = []
    @capture_spool.guard_capture_hook(lambda: tmp_path, agent="codex", source="hook:stop")
    def normal_hook():
        with capture_spool.try_file_lock(tmp_path / "scripts/.locks/migration.lock") as locked:
            observed.append(locked)
        return "normal"
    assert normal_hook() == "normal"
    assert observed == [False]


@pytest.mark.parametrize("name", ["codex-stop", "pre-compact", "session-end"])
@pytest.mark.parametrize("raw", ['{"secret":"RAW SECRET",', '["RAW SECRET"]', 'null'])
def test_invalid_hook_payload_is_visible_and_never_selects_another_session(tmp_path, monkeypatch, name, raw):
    store = MemoryStore(tmp_path)
    store.initialize()
    module = load_hook(name, tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    if name == "codex-stop":
        def unrelated_session():
            raise AssertionError("Invalid payload must not select a legacy session")
        monkeypatch.setattr(module, "resolve_legacy_transcript", unrelated_session)
    assert module.main() == 1
    events = list((tmp_path / "reports/capture-spool/failures").glob("*.json"))
    assert len(events) == 1
    assert "RAW SECRET" not in events[0].read_text()
    assert store.jobs() == []
    assert store.get_state("capture_checkpoints", {}) == {}


@pytest.mark.parametrize("raw", [
    r'{"transcript_path":"C:\\Users\\example\\session.jsonl"}',
    r'{"transcript_path":"C:\Users\example\session.jsonl"}',
])
def test_shared_hook_parser_preserves_windows_transcript_paths(raw):
    assert capture_spool.parse_hook_payload(raw) == {
        "transcript_path": r"C:\Users\example\session.jsonl",
    }


def test_empty_payload_is_only_allowed_for_legacy_codex():
    with pytest.raises(ValueError):
        capture_spool.parse_hook_payload(" \n")
    assert capture_spool.parse_hook_payload(" \n", allow_empty=True) == {}


@pytest.mark.parametrize("raw", ['{"secret":"RAW SECRET",', '["RAW SECRET"]', 'null'])
def test_cutover_spool_rejects_same_invalid_payloads_without_work(tmp_path, raw):
    assert capture_spool._spool_hook(tmp_path, raw, agent="codex", source="hook:stop") == 1
    event = next((tmp_path / "reports/capture-spool/failures").glob("*.json")).read_text()
    assert "invalid_hook_payload" in event
    assert "RAW SECRET" not in event
    assert not list((tmp_path / "reports/capture-spool").glob("*.json"))


@pytest.mark.parametrize("name", ["codex-stop", "pre-compact", "session-end"])
@pytest.mark.parametrize("path_kind", ["missing", "directory", "empty"])
def test_unlocked_hook_reports_unavailable_transcript(tmp_path, monkeypatch, name, path_kind):
    import health

    store = MemoryStore(tmp_path)
    store.initialize()
    export_memory(store)
    module = load_hook(name, tmp_path, monkeypatch)
    path = tmp_path / "private-missing-session.jsonl"
    if path_kind == "directory":
        path.mkdir()
    payload = {"transcript_path": "" if path_kind == "empty" else str(path),
               "session_id": "private-session", "secret": "RAW SECRET"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    if name == "codex-stop":
        # A supplied but unavailable transcript must not import another session.
        def unrelated_session():
            raise AssertionError("Explicit transcript must not fall back to scanning")
        monkeypatch.setattr(module, "resolve_legacy_transcript", unrelated_session)
    assert module.main() == 1
    events = list((tmp_path / "reports/capture-spool/failures").glob("*.json"))
    assert len(events) == 1
    serialized = events[0].read_text()
    assert "RAW SECRET" not in serialized
    assert "private-session" not in serialized
    assert "private-missing-session" not in serialized
    assert store.jobs() == []
    assert store.get_state("capture_checkpoints", {}) == {}
    monkeypatch.setattr(health, "KNOWLEDGE_DIR", tmp_path / "knowledge")
    monkeypatch.setattr(health, "load_runtime_config", lambda: {})
    report = health.collect_health()
    assert report.status == "attention"
    assert report.export_drift == []
    assert report.capture_spool_files == [str(events[0].relative_to(tmp_path))]


@pytest.mark.parametrize("error", [OSError, sqlite3.OperationalError, ValueError, StoreConflict])
def test_unlocked_hook_records_safe_failure_without_database(tmp_path, error):
    @capture_spool.guard_capture_hook(lambda: tmp_path, agent="claude_code", source="session-end")
    def broken_hook():
        raise error("RAW SECRET from failed capture")

    assert broken_hook() == 1
    event = next((tmp_path / "reports/capture-spool/failures").glob("*.json")).read_text()
    assert error.__name__ in event
    assert "RAW SECRET" not in event
    location = json.loads(event)["error_location"]
    assert location["file"] == Path(__file__).name
    assert location["function"] == "broken_hook"
    assert isinstance(location["line"], int) and location["line"] > 0
    assert str(Path(__file__).resolve().parent) not in event


def test_unlocked_hook_does_not_swallow_cancellation(tmp_path):
    @capture_spool.guard_capture_hook(lambda: tmp_path, agent="claude_code", source="session-end")
    def cancelled_hook():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        cancelled_hook()
    assert not (tmp_path / "reports/capture-spool/failures").exists()


@pytest.mark.parametrize("name", ["codex-stop", "pre-compact", "session-end"])
def test_unlocked_hook_still_captures_complete_valid_transcript(tmp_path, monkeypatch, name):
    import capture_service

    store = MemoryStore(tmp_path)
    store.initialize()
    module = load_hook(name, tmp_path, monkeypatch)
    path = tmp_path / "session.jsonl"
    transcript(path, codex=name == "codex-stop")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"transcript_path": str(path)})))
    monkeypatch.setattr(capture_service, "spawn_worker", lambda store, ids: True)
    assert module.main() in (None, 0)
    context = "".join(job["context"] for job in store.jobs())
    assert "Full beginning" in context and "COMPLETE END" in context
    assert "super-secret-value" not in context
    assert len(store.get_state("capture_checkpoints")) == 1
    assert not (tmp_path / "reports/capture-spool/failures").exists()


@pytest.mark.parametrize("name", ["codex-stop", "pre-compact", "session-end"])
def test_published_store_uses_checkpoint_while_migration_gate_is_busy(tmp_path, monkeypatch, name):
    import capture_service

    store = MemoryStore(tmp_path)
    store.initialize()
    module = load_hook(name, tmp_path, monkeypatch)
    path = tmp_path / "session.jsonl"
    transcript(path, codex=name == "codex-stop")
    payload = json.dumps({"transcript_path": str(path), "session_id": "s1"})
    monkeypatch.setattr(capture_service, "spawn_worker", lambda store, ids: True)
    monkeypatch.setattr(capture_spool, "spawn_spool_importer", lambda root: True)

    def capture():
        monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
        assert module.main() in (None, 0)

    capture()
    original = {job["id"] for job in store.jobs()}
    assert len(original) > 1
    message = {"role": "assistant", "content": "New decision"}
    if name == "codex-stop":
        row = {"type": "response_item", "payload": {"type": "message", **message}}
    else:
        row = {"message": message}
    with path.open("a") as out:
        out.write(json.dumps(row) + "\n")

    with file_lock(tmp_path / "scripts/.locks/migration.lock"):
        capture()
    assert not list((tmp_path / "reports/capture-spool").glob("*.json"))
    new = [job for job in store.jobs() if job["id"] not in original]
    assert len(new) == 1
    assert new[0]["context"] == "**Assistant:** New decision\n\n"
    assert new[0]["metadata"]["after_message_count"] == 1
    capture()
    assert len(store.jobs()) == len(original) + 1


def test_codex_hook_without_transcript_field_retains_legacy_discovery(tmp_path, monkeypatch):
    import capture_service

    store = MemoryStore(tmp_path)
    store.initialize()
    module = load_hook("codex-stop", tmp_path, monkeypatch)
    transcript(tmp_path / "rollout-fixture.jsonl", codex=True)
    monkeypatch.setattr(module, "CODEX_SESSIONS_DIR", tmp_path)
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(capture_service, "spawn_worker", lambda store, ids: True)
    assert module.main() in (None, 0)
    assert store.jobs()[0]["metadata"]["session_id"] == "s1"
    assert "COMPLETE END" in "".join(job["context"] for job in store.jobs())


def test_unlocked_hook_returns_failure_when_marker_cannot_be_written(tmp_path, monkeypatch, capsys):
    @capture_spool.guard_capture_hook(lambda: tmp_path, agent="claude_code", source="session-end")
    def broken_hook():
        raise OSError("RAW SECRET")

    def unavailable(*args, **kwargs):
        raise OSError("RAW SECRET from filesystem")

    monkeypatch.setattr(capture_spool, "atomic_write", unavailable)
    assert broken_hook() == 1
    assert "could not be persisted" in capsys.readouterr().err


def test_windows_nonblocking_lock_uses_immediate_mode_and_never_unlocks_failed_acquisition(tmp_path, monkeypatch) -> None:
    original_import = builtins.__import__
    calls = []
    fake = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0)
    def locking(descriptor, mode, size):
        calls.append(mode)
        raise OSError(errno.EACCES, "busy")
    fake.locking = locking
    def import_without_fcntl(name, *args, **kwargs):
        if name == "fcntl":
            raise ImportError("Windows")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", import_without_fcntl)
    monkeypatch.setitem(sys.modules, "msvcrt", fake)
    with capture_spool.try_file_lock(tmp_path / "gate.lock") as acquired:
        assert acquired is False
    assert calls == [fake.LK_NBLCK]


@pytest.mark.parametrize("gate_available", [True, False])
def test_codex_schema_null_transcript_skips_capture_without_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gate_available: bool,
) -> None:
    store = MemoryStore(tmp_path)
    store.initialize()
    module = load_hook("codex-stop", tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "session_id": "ephemeral-session", "transcript_path": None,
        "hook_event_name": "Stop", "stop_hook_active": False,
        "last_assistant_message": "RAW SECRET",
    })))

    def unrelated_session() -> None:
        raise AssertionError("A null transcript must not select another session")

    monkeypatch.setattr(module, "resolve_legacy_transcript", unrelated_session)
    lock = nullcontext() if gate_available else file_lock(tmp_path / "scripts/.locks/migration.lock")
    with lock:
        assert module.main() in (None, 0)
    assert store.jobs() == []
    assert store.get_state("capture_checkpoints", {}) == {}
    assert not list((tmp_path / "reports/capture-spool").glob("*.json"))
    assert not (tmp_path / "reports/capture-spool/failures").exists()


@pytest.mark.parametrize("name", ["codex-stop", "pre-compact", "session-end"])
def test_failed_capture_is_correlatable_without_raw_identifiers(tmp_path, monkeypatch, name):
    from memory_store import content_hash

    module = load_hook(name, tmp_path, monkeypatch)
    payload = {"session_id": "private-session", "turn_id": "private-turn",
               "transcript_path": str(tmp_path / "private-path"), "content": "private-input"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert module.main() == 1
    marker, = (tmp_path / "reports/capture-spool/failures").glob("*.json")
    raw = marker.read_text()
    assert "private-" not in raw
    event = json.loads(raw)
    assert event["stage"] == "capture"
    assert event["transcript_state"] == "provided"
    assert event["refs"] == {
        key: content_hash(payload[key]) for key in ("session_id", "turn_id", "transcript_path")
    }
    assert event["error_location"]["function"] == "require_transcript_path"


@pytest.mark.parametrize("value,state", [
    (None, "null"), (False, "invalid_type"), ("  ", "blank"), ("\ud800", "invalid_text"),
])
def test_bad_path_diagnostics_do_not_mask_original_failure(tmp_path, monkeypatch, value, state):
    module = load_hook("session-end", tmp_path, monkeypatch)
    payload = {"transcript_path": value, "session_id": ["private-input"], "turn_id": "\ud800"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    assert module.main() == 1
    marker, = (tmp_path / "reports/capture-spool/failures").glob("*.json")
    event = json.loads(marker.read_text())
    assert event["transcript_state"] == state
    assert event["refs"] == {}


def test_spool_and_normal_failure_share_refs_and_keep_parse_errors_separate(tmp_path, monkeypatch):
    module = load_hook("codex-stop", tmp_path, monkeypatch)
    payload = json.dumps({"session_id": "private-id", "transcript_path": str(tmp_path / "missing")})
    monkeypatch.setattr(sys, "stdin", io.StringIO(payload))
    assert module.main() == 1
    assert capture_spool._spool_hook(tmp_path, payload, agent="codex", source="hook:stop") == 1
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"session_id":"private-id"'))
    assert module.main() == 1
    failures = tmp_path / "reports/capture-spool/failures"
    events = {e["stage"]: e for p in failures.glob("*.json") if (e := json.loads(p.read_text()))}
    assert events["capture"]["refs"] == events["spool"]["refs"]
    assert events["spool"]["error_type"] == "FileNotFoundError"
    assert events["parse"]["refs"] == {}
    assert events["parse"]["transcript_state"] == "unknown"
    assert "private-id" not in json.dumps(events)


def test_codex_spool_null_transcript_remains_a_noop(tmp_path):
    raw = json.dumps({"transcript_path": None, "session_id": "ephemeral"})
    assert capture_spool._spool_hook(tmp_path, raw, agent="codex", source="hook:stop") == 0
    assert not (tmp_path / "reports/capture-spool").exists()


def test_database_failure_before_capture_keeps_hook_refs(tmp_path, monkeypatch):
    from memory_store import content_hash

    module = load_hook("codex-stop", tmp_path, monkeypatch)
    payload = {"session_id": "private-session", "turn_id": "private-turn",
               "transcript_path": "/private-file"}
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))

    def unavailable(*args):
        raise sqlite3.OperationalError("private-database-path")

    monkeypatch.setattr(MemoryStore, "is_initialized", unavailable)
    assert module.main() == 1
    marker, = (tmp_path / "reports/capture-spool/failures").glob("*.json")
    assert "private-" not in marker.read_text()
    event = json.loads(marker.read_text())
    assert event["stage"] == "gate"
    assert event["error_type"] == "OperationalError"
    assert event["refs"]["turn_id"] == content_hash(payload["turn_id"])
