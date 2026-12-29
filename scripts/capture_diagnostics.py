"""Private correlation of capture failures with local job metadata."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from memory_store import MemoryStore, content_hash


def _reference(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return content_hash(value)
    except UnicodeEncodeError:
        # A JSON string can contain an unpaired surrogate.
        return None


def failure_context(payload: dict | None) -> dict:
    """Hash exact strings without recording identifiers, paths or arbitrary hook fields."""
    data = payload or {}
    refs = {key: digest for key in ("session_id", "turn_id", "transcript_path")
            if (digest := _reference(data.get(key)))}
    path = data.get("transcript_path")
    if payload is None:
        state = "unknown"
    elif "transcript_path" not in data:
        state = "absent"
    elif path is None:
        state = "null"
    elif not isinstance(path, str):
        state = "invalid_type"
    elif not path.strip():
        state = "blank"
    elif "transcript_path" not in refs:
        state = "invalid_text"
    else:
        state = "provided"
    return {"transcript_state": state, "refs": refs}


def _marker(path: Path) -> dict[str, Any]:
    """Read only allowlisted diagnostic fields. A damaged marker still needs review."""
    try:
        if path.is_symlink() or path.stat().st_size > 16_384:
            raise ValueError
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("kind") != "capture_spool_failed":
            raise ValueError
    except (OSError, ValueError, RecursionError):
        data = {"reason": "unreadable"}
    result = {}
    created = data.get("created")
    if isinstance(created, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{2}:[0-9]{2}", created
    ):
        result["created"] = created
    for key, choices in (
        ("agent", ("codex", "claude_code")),
        ("source", ("hook:stop", "session-end", "pre-compact")),
        ("stage", ("gate", "parse", "capture", "spool", "importer")),
        ("transcript_state", ("absent", "null", "blank", "invalid_type", "invalid_text", "provided")),
    ):
        result[key] = data.get(key) if data.get(key) in choices else "unknown"
    reason = data.get("reason")
    if reason in ("unreadable", "invalid_hook_payload", "missing_transcript_path",
                  "transcript_capture_failed", "importer_spawn_failed"):
        result["reason"] = reason
    elif isinstance(reason, str) and reason.startswith("capture_hook_failed:"):
        result["reason"] = "capture_hook_failed"
    else:
        result["reason"] = "unknown"
    error_type = data.get("error_type") or (reason.partition(":")[2] if isinstance(reason, str) else "")
    if error_type in ("ValueError", "FileNotFoundError", "PermissionError", "UnicodeDecodeError",
                      "UnicodeEncodeError", "OSError", "OperationalError", "DatabaseError",
                      "StoreConflict", "StoreValidationError", "IsADirectoryError"):
        result["reason"] += ":" + error_type
    refs = data.get("refs")
    result["refs"] = {
        key: value for key in ("session_id", "turn_id", "transcript_path")
        if isinstance(refs, dict) and isinstance(value := refs.get(key), str)
        and re.fullmatch("[0-9a-f]{64}", value)
    }
    return result


def capture_failures(store: MemoryStore, paths: list[Path], *, database_ok: bool) -> list[dict]:
    """Report candidates, never infer recovery from a later job or a timestamp."""
    failures = [dict(file=str(p.relative_to(store.root)), **_marker(p)) for p in paths]
    sessions = {(f["agent"], f["refs"]["session_id"]) for f in failures
                if "session_id" in f["refs"] and f["agent"] != "unknown"}
    if not sessions or not database_ok:
        return failures
    counts: Counter = Counter()
    turns = defaultdict(list)
    try:
        with store.connect(readonly=True) as db:
            for job in db.execute("SELECT id,status,metadata_json FROM jobs WHERE kind='flush'"):
                meta = json.loads(job["metadata_json"])
                if not isinstance(meta, dict) or not isinstance(meta.get("agent"), str):
                    continue
                key = (meta["agent"], _reference(meta.get("session_id")))
                if key not in sessions:
                    continue
                counts[key] += 1
                if turn := _reference(meta.get("turn_id")):
                    turns[key, turn].append({"id": job["id"], "status": job["status"]})
    except (OSError, sqlite3.Error, ValueError, RecursionError):
        return failures  # No match data is safer than reporting partial results.
    for failure in failures:
        refs = failure["refs"]
        key = (failure["agent"], refs.get("session_id"))
        if key in sessions:
            failure["session_job_count"] = counts[key]
            if "turn_id" in refs:
                failure["turn_jobs"] = turns[key, refs["turn_id"]]
    return failures
