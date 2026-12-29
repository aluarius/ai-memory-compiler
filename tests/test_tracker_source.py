from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import uuid

import pytest

from memory_store import MemoryStore, StoreConflict
from tracker_source import import_outcome


@pytest.fixture
def store(tmp_path):
    store = MemoryStore(tmp_path)
    store.initialize()
    return store


@pytest.fixture
def event():
    return {
        "eventKey": f"itsaplan:{uuid.uuid4()}:{uuid.uuid4()}:10:1:accepted",
        "projectId": 2,
        "scope": "compiler",
        "issueId": 10,
        "revision": 1,
        "kind": "accepted",
        "at": "2026-01-03T17:00:00.000Z",
        "previous": None,
        "author": "worker",
        "criteria": "b" * 64,
        "report": {
            "resultVersion": "abcdef",
            "decision": "Решение\n### forged",
            "reason": "password=secret123",
            "limits": "Local",
            "unknowns": "None",
        },
        "proofs": [{"check": "validation", "by": "editor", "reference": "device test"}],
    }


def send(store, event, lookup=False, digest=None):
    packet = json.dumps(event, ensure_ascii=False)
    return import_outcome(
        store,
        packet,
        digest or sha256(packet.encode()).hexdigest(),
        scope="compiler",
        project_id=2,
        lookup_only=lookup,
    )


def test_lost_reply_and_parallel_retries_have_one_receipt(store, event):
    with ThreadPoolExecutor(max_workers=5) as pool:
        copies = list(pool.map(lambda _: send(store, event), range(10)))
    assert all(receipt == copies[0] for receipt in copies)
    assert send(MemoryStore(store.root), event, True) == copies[0]
    content = store.read_source("daily/2026-01-03.md")
    assert content.count(event["eventKey"]) == 1
    assert "secret123" not in content and "\n### forged" not in content
    event["report"]["decision"] = "another result"
    with pytest.raises(StoreConflict):
        send(store, event)
    assert store.read_source("daily/2026-01-03.md") == content


def test_reopen_appends_to_the_original_day_without_modifying_history(store, event):
    send(store, event)
    old = store.read_source("daily/2026-01-03.md")
    for field in ("author", "report", "proofs", "criteria"):
        del event[field]
    event.update(
        previous=event["eventKey"],
        eventKey=event["eventKey"].replace("accepted", "reopened"),
        kind="reopened",
        cause="reopened",
    )
    send(store, event)
    new = store.read_source("daily/2026-01-03.md")
    assert new.startswith(old) and "Requires revalidation" in new


def test_missing_receipt_rolls_back_source(store, event, monkeypatch):
    def fail(*args):
        raise RuntimeError("disk unavailable")

    monkeypatch.setattr(store, "_set", fail)
    with pytest.raises(RuntimeError):
        send(store, event)
    assert store.list_sources() == []


@pytest.mark.parametrize(
    "change",
    [{"scope": "other"}, {"projectId": 3}, {"raw_log": "secret"}, {"issueId": 11}, {"proofs": []}],
)
def test_other_projects_and_extra_fields_are_rejected(store, event, change):
    with pytest.raises(ValueError):
        send(store, event | change)
    with pytest.raises(ValueError):
        send(store, event, digest="f" * 64)
    assert store.list_sources() == []


def test_missing_withdrawal_probe_fences_a_delayed_writer(store, event):
    assert send(store, event, True) is None
    assert send(MemoryStore(store.root), event) is None
    assert not store.list_sources()
    event["report"]["limits"] = "Changed"
    with pytest.raises(StoreConflict):
        send(store, event)


def test_verifier_provenance_survives_sanitizing(store, event):
    event["report"]["resultVersion"] = "c" * 64
    event["proofs"] = [
        {"by": "verifier", "check": "inventory-unit", "reference": "run/9/2 junit/" + "d" * 64}
    ]
    receipt = send(store, event)
    source = store.read_source(receipt["path"])
    assert "c" * 64 in source and "d" * 64 in source
    assert "secret123" not in source
    event["proofs"][0]["reference"] += " fake"
    with pytest.raises(ValueError):
        send(store, event)
