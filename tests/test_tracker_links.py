import asyncio
import hashlib
import json
import uuid
from types import SimpleNamespace

import pytest

import compiler_service as service
import mcp_server
from memory_store import MemoryStore, StoreValidationError
from tracker_source import import_outcome

SOURCE = "daily/2026-09-01.md"


@pytest.fixture
def store(tmp_path, monkeypatch):
    memory = MemoryStore(tmp_path)
    memory.initialize()
    monkeypatch.setattr(mcp_server, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(mcp_server, "_record_article_read", lambda _: None)
    monkeypatch.setattr(service, "export_committed", lambda _: None)
    return memory


def add(store, issue=1):
    key = f"itsaplan:{uuid.uuid4()}:{uuid.uuid4()}:{issue}:1:accepted"
    event = {
        "eventKey": key,
        "projectId": 2,
        "scope": "compiler",
        "issueId": issue,
        "revision": 1,
        "kind": "accepted",
        "at": "2026-09-01T22:00:00Z",
        "previous": None,
        "author": "owner",
        "criteria": "b" * 64,
        "report": {
            "resultVersion": "abcdef",
            "decision": "Решение №" + str(issue),
            "reason": "Faster",
            "limits": "Local",
            "unknowns": "None",
        },
        "proofs": [{"check": "validation", "by": "editor", "reference": "device test"}],
    }
    packet = json.dumps(event, ensure_ascii=False)
    fingerprint = hashlib.sha256(packet.encode()).hexdigest()
    import_outcome(store, packet, fingerprint, project_id=2, scope="compiler")
    return key, fingerprint


def article(name, *keys):
    change = {
        "path": "concepts/" + name,
        "projects": ["compiler"],
        "summary": name,
        "body": f"---\ntitle: {name}\nsources: [{SOURCE}]\ncreated: 2026-09-01\nupdated: 2026-09-01\n---\n\nOriginal text.",
    }
    if keys:
        change["tracker_events"] = list(keys)
    return change


def run(monkeypatch, store, proposal, **options):
    async def propose(prompt, **kwargs):
        return SimpleNamespace(
            text=json.dumps(proposal), runtime="fixture", model="fixture", cost_usd=0
        )

    monkeypatch.setattr(service, "call_readonly_model", propose)
    return asyncio.run(service.compile_source(store, SOURCE, **options))


def events(*pairs):
    return mcp_server.get_tracker_revisions("compiler", 2, dict(pairs))["events"]


def test_same_day_is_not_a_link_and_exact_revision_survives_restart(store, monkeypatch):
    a, b = add(store), add(store, 2)
    assert events(a)[0]["state"] == "pending"
    proposal = {
        "articles": [
            article("first", a[0]),
            article("second", b[0]),
            article("shared", a[0], b[0]),
            article("unrelated"),
        ]
    }
    run(monkeypatch, store, proposal)
    first, second = events(a, b)
    assert [r["title"] for r in first["articles"]] == ["first", "shared"]
    assert [r["title"] for r in second["articles"]] == ["second", "shared"]
    reopened = MemoryStore(store.root)
    assert run(monkeypatch, reopened, proposal)["changed"] == 0
    assert reopened.tracker_results("compiler", 2, dict([a, b]))["events"] == [first, second]
    run(
        monkeypatch,
        reopened,
        {"articles": [], "no_changes_reason": "Already incorporated"},
        force=True,
    )
    assert events(a, b) == [first, second]
    shared = first["articles"][1]
    origins = mcp_server.get_article_tracker_events("compiler", 2, shared["id"], 1)["events"]
    assert [row["issueId"] for row in origins] == [1, 2]
    assert not store.article_events("compiler", 2, shared["id"], 2)
    assert not store.article_events("wrong", 2, shared["id"], 1)
    old = first["articles"][0]
    change = article("first")
    change["body"] += "\nNewer text"
    store.commit_articles([change])
    assert events(a)[0]["articles"][0] == {**old, "currentRevision": 2}
    exact = mcp_server.get_tracker_revisions("compiler", 2, dict([a]), old["id"])["article"]
    assert exact["body"].endswith("Original text.") and exact["revision"] == 1
    assert store.tracker_results("compiler", 2, dict([b]), old["id"])["article"] is None
    for scope, project, digest in [
        ("other", 2, a[1]),
        ("compiler", 1, a[1]),
        ("compiler", 2, "0" * 64),
    ]:
        assert store.tracker_results(scope, project, {a[0]: digest}, old["id"])["article"] is None
    store.commit_articles([{**change, "projects": ["other"]}])
    assert store.tracker_results("compiler", 2, dict([a]), old["id"])["article"] is None
    assert not store.article_events("compiler", 2, old["id"], 1)
    assert [r["title"] for r in events(a)[0]["articles"]] == ["shared"]


def test_multibyte_batch_keeps_event_whole_and_rejects_later_same_day_id(store, monkeypatch):
    store.import_source(SOURCE, "Текст до событий 🌐\n\n")
    a = add(store)
    prefix = len(store.read_source(SOURCE).encode())
    b = add(store, 2)
    with pytest.raises(StoreValidationError):
        run(monkeypatch, store, {"articles": [article("bad", b[0])]}, max_batch_bytes=prefix + 48)
    assert [x["state"] for x in events(a, b)] == ["error", "pending"]
    assert store.snapshot()["pipeline"] == {} and not store.list_articles()
    assert (
        run(monkeypatch, store, {"articles": [article("one", a[0])]}, max_batch_bytes=prefix + 48)[
            "processed_bytes"
        ]
        == prefix
    )
    with pytest.raises(StoreValidationError):
        run(monkeypatch, store, {"articles": [article("bad", a[0], b[0])]})
    run(
        monkeypatch,
        store,
        {"articles": [], "no_changes_reason": "No durable facts", "unlinked_events": [b[0]]},
    )
    assert events(b) == [{"eventKey": b[0], "state": "unchanged", "articles": []}]


def test_atomic_rollback_retry_edits_and_recreated_path(store, monkeypatch):
    store.import_source(SOURCE, "# Day\n\n")
    store.commit_articles([article("item")])
    a = add(store)
    edits = {
        "path": "concepts/item",
        "edits": [{"old": "Original text.", "new": "New edition."}],
        "tracker_events": [a[0]],
    }
    for change in [
        article("item", a[0]),
        {**edits, "projects": ["another"]},
        {**edits, "tracker_events": [a[0], a[0]]},
        article("uncited"),
    ]:
        with pytest.raises(StoreValidationError):
            run(monkeypatch, store, {"articles": [change]})
        assert store.read_article("concepts/item")["revision"] == 1
        assert events(a)[0]["state"] == "error"
        assert not store.snapshot()["pipeline"]
    with monkeypatch.context() as patch:

        def fail(*args):
            raise RuntimeError("disk unavailable")

        patch.setattr(store, "_set", fail)
        with pytest.raises(RuntimeError):
            run(patch, store, {"articles": [edits]})
        assert events(a)[0]["articles"] == []
        assert store.read_article("concepts/item")["revision"] == 1
    run(monkeypatch, store, {"articles": [edits]})
    assert events(a)[0]["articles"][0]["revision"] == 2
    store.commit_articles([], deletions=["concepts/item"])
    store.commit_articles([article("item")])
    assert events(a)[0]["state"] == "unavailable" and not events(a)[0]["articles"]


def test_small_batch_does_not_consume_partial_entry_and_recovery_links_once(store, monkeypatch):
    item = add(store)
    prefix = run(
        monkeypatch,
        store,
        {"articles": [], "no_changes_reason": "Daily header"},
        max_batch_bytes=96,
    )
    assert 0 < prefix["processed_bytes"] < 96
    with pytest.raises(StoreValidationError, match="entire tracker entry"):
        run(monkeypatch, store, {"articles": [article("truncated", item[0])]}, max_batch_bytes=96)
    assert events(item)[0]["state"] == "error"
    assert (
        store.snapshot()["pipeline"]["ingested"]["2026-09-01.md"]["size"]
        == prefix["processed_bytes"]
    )
    run(monkeypatch, store, {"articles": [article("complete", item[0])]})
    assert events(item)[0]["articles"][0]["title"] == "complete"


def test_plain_text_event_lookalike_cannot_claim_a_revision(store, monkeypatch):
    fake = f"itsaplan:{uuid.uuid4()}:{uuid.uuid4()}:18:1:accepted"
    store.import_source(SOURCE, "Event " + fake + "\n")
    with pytest.raises(StoreValidationError):
        run(monkeypatch, store, {"articles": [article("bad", fake)]})
    assert not store.list_articles()


def test_correction_links_only_to_its_own_revision(store, monkeypatch):
    first = add(store)
    run(monkeypatch, store, {"articles": [article("policy", first[0])]})
    key = first[0].replace(":accepted", ":reopened")
    packet = json.dumps(
        {
            "eventKey": key,
            "projectId": 2,
            "scope": "compiler",
            "issueId": 1,
            "revision": 1,
            "kind": "reopened",
            "cause": "criteria_changed",
            "at": "2026-09-01T22:30:00Z",
            "previous": first[0],
        }
    )
    fingerprint = hashlib.sha256(packet.encode()).hexdigest()
    import_outcome(store, packet, fingerprint, project_id=2, scope="compiler")
    run(
        monkeypatch,
        store,
        {
            "articles": [
                {
                    "path": "concepts/policy",
                    "tracker_events": [key],
                    "edits": [{"old": "Original text.", "new": "Needs revalidation."}],
                }
            ]
        },
    )
    old, correction = events(first, (key, fingerprint))
    assert old["articles"][0]["revision"] == 1
    assert correction["articles"][0]["revision"] == 2
    assert store.article_events("compiler", 2, old["articles"][0]["id"], 2)[0]["kind"] == "reopened"
