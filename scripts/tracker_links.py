"""Exact byte spans and immutable article revisions for local tracker events."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

from article_schema import StoreValidationError, article_path, parse_article


def enabled(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tracker_entries'"
        ).fetchone()
        is not None
    )


def register(conn, key, fingerprint, path, length, project_id, scope):
    # Existing v1 databases acquire the extension in the first source transaction.
    conn.execute("""CREATE TABLE IF NOT EXISTS tracker_entries(
        event_key TEXT PRIMARY KEY REFERENCES source_events(event_key),
        fingerprint TEXT NOT NULL, project_id INTEGER NOT NULL, scope TEXT NOT NULL,
        source_path TEXT NOT NULL REFERENCES sources(path),
        start_byte INTEGER NOT NULL, end_byte INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','processed','error')),
        UNIQUE(source_path,start_byte), CHECK(end_byte>start_byte AND start_byte>=0))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tracker_links(
        event_key TEXT NOT NULL REFERENCES tracker_entries(event_key),
        revision_id INTEGER NOT NULL REFERENCES revisions(id),
        PRIMARY KEY(event_key, revision_id))""")
    conn.execute("CREATE INDEX IF NOT EXISTS tracker_revision ON tracker_links(revision_id)")
    end = conn.execute(
        "SELECT length(CAST(content AS BLOB)) FROM sources WHERE path=?", (path,)
    ).fetchone()[0]
    conn.execute(
        """INSERT INTO tracker_entries
        (event_key,fingerprint,project_id,scope,source_path,start_byte,end_byte)
        VALUES (?,?,?,?,?,?,?)""",
        (key, fingerprint, project_id, scope, path, end - length, end),
    )


@dataclass(frozen=True)
class Batch:
    path: str
    start: int
    end: int
    scopes: dict[str, str]

    def instructions(self) -> str:
        if not self.scopes:
            return ""
        return (
            "\nUse only these registered tracker event IDs and their exact project scopes: "
            + json.dumps(self.scopes, ensure_ascii=False)
            + '. For each changed article using a tracker event add "tracker_events": ["exact ID"] '
            "to the article object and include that scope in projects. An event may support "
            'multiple articles. Account for all remaining IDs in a top-level "unlinked_events" '
            "array when they warrant no article change. Do not copy IDs into Markdown or link "
            "unrelated entries from the same day. Respect corrections and retractions."
        )


class IncompleteEntry(StoreValidationError):
    def __init__(self, path: str, row: sqlite3.Row):
        super().__init__("The batch must contain the entire tracker entry")
        self.entry = Batch(
            path, row["start_byte"], row["end_byte"], {row["event_key"]: row["scope"]}
        )


def batch(conn, path: str, start: int, end: int, limit: int) -> Batch:
    """Keep complete registered entries together even across paragraph boundaries."""
    scopes = {}
    if enabled(conn):
        for row in conn.execute(
            """SELECT * FROM tracker_entries WHERE source_path=? AND start_byte<? AND end_byte>?
               ORDER BY start_byte""",
            (path, limit, start),
        ):
            left, right = row["start_byte"], row["end_byte"]
            if left >= end:
                break
            if left < start or (left == start and right > limit):
                raise IncompleteEntry(path, row)
            if right > limit:
                end = left
                break
            end = max(end, right)
            if row["state"] != "processed":
                scopes[row["event_key"]] = row["scope"]
    return Batch(path, start, end, scopes)


def _keys(values, batch: Batch) -> set[str]:
    if (
        not isinstance(values, list)
        or any(not isinstance(key, str) or key not in batch.scopes for key in values)
        or len(values) != len(set(values))
    ):
        raise StoreValidationError("Invalid tracker event references for this batch")
    return set(values)


def extract(value: dict, batch: Batch) -> dict[str, set[str]]:
    """Consume only structured claims. Source text cannot establish a link."""
    unused = _keys(value.pop("unlinked_events", []), batch)
    mapped = {}
    used = set()
    for change in value["articles"]:
        if not isinstance(change, dict) or "tracker_events" not in change:
            continue
        keys = _keys(change.pop("tracker_events"), batch)
        path = article_path(str(change.get("path", "")))
        if not keys or path in mapped:
            raise StoreValidationError("Expected distinct article mappings")
        mapped[path] = keys
        used.update(keys)
    if unused & used or unused | used != set(batch.scopes):
        raise StoreValidationError(
            "Account for every tracker event exactly once or in related articles"
        )
    return mapped


def finish(conn, selected: Batch, mappings: dict[str, set[str]], written: dict[str, int]) -> None:
    actual = batch(conn, selected.path, selected.start, selected.end, selected.end)
    if actual != selected:
        raise StoreValidationError("Tracker batch has changed")
    for path, keys in mappings.items():
        revision_id = written.get(path)
        if revision_id is None:
            raise StoreValidationError("A tracker event requires an actual new article revision")
        row = conn.execute(
            "SELECT projects_json FROM revisions WHERE id=?", (revision_id,)
        ).fetchone()
        projects = json.loads(row[0])
        for key in keys:
            if key not in actual.scopes or actual.scopes[key] not in projects:
                raise StoreValidationError("Tracker event outside the batch or article project")
            conn.execute("INSERT INTO tracker_links VALUES (?,?)", (key, revision_id))
    mark(conn, actual, "processed")


def mark(conn, selected: Batch, state: str) -> None:
    if selected.scopes:
        conn.executemany(
            "UPDATE tracker_entries SET state=? WHERE event_key=? AND state!='processed'",
            [(state, key) for key in selected.scopes],
        )


def _visible(project: str, row: sqlite3.Row) -> bool:
    return project in json.loads(row["current_projects"]) and project in json.loads(
        row["projects_json"]
    )


def _links(conn, project: str, key: str, article_id: str | None = None):
    for row in conn.execute(
        """SELECT r.*, a.revision AS current_revision, a.projects_json AS current_projects
           FROM tracker_links l JOIN revisions r ON r.id=l.revision_id
           JOIN articles a ON a.id=r.article_id
           WHERE l.event_key=? AND (? IS NULL OR r.article_id=?) ORDER BY r.path""",
        (key, article_id, article_id),
    ):
        if not _visible(project, row):
            continue
        parsed = parse_article(dict(row))
        yield {
            "id": row["article_id"],
            "revision": row["revision"],
            "title": parsed["title"],
            "path": row["path"],
            "summary": row["summary"],
            "updated": parsed["updated"],
            "currentRevision": row["current_revision"],
            "body": row["body"],
        }


def lookup(conn, project: str, project_id: int, receipts: dict[str, str], article_id=None):
    """Require a matching receipt, the historical scope and the current live article."""
    if not project.strip() or project_id <= 0 or not 1 <= len(receipts) <= 8:
        raise ValueError("Invalid project or receipt count")
    if article_id is not None and (not article_id or len(receipts) != 1):
        raise ValueError("One event required to read an article")
    available = enabled(conn)
    results = []
    for key, fingerprint in receipts.items():
        entry = (
            available
            and conn.execute(
                """SELECT state FROM tracker_entries WHERE event_key=? AND fingerprint=?
               AND project_id=? AND scope=?""",
                (key, fingerprint, project_id, project),
            ).fetchone()
        )
        if article_id:
            article = next(_links(conn, project, key, article_id), None) if entry else None
            if article:
                article.pop("currentRevision")
            return {"article": article}
        state = entry["state"] if entry else "unavailable"
        refs = []
        if state == "processed":
            for article in _links(conn, project, key):
                refs.append(
                    {k: article[k] for k in ("id", "revision", "currentRevision", "title", "path")}
                )
            if refs:
                state = "linked"
            elif conn.execute("SELECT 1 FROM tracker_links WHERE event_key=?", (key,)).fetchone():
                state = "unavailable"
            else:
                state = "unchanged"
        results.append({"eventKey": key, "state": state, "articles": refs})
    return {"events": results}


def origins(conn, project: str, project_id: int, article_id: str, revision: int) -> list[dict]:
    if not enabled(conn):
        return []
    rows = conn.execute(
        """SELECT e.event_key, e.source_path, r.projects_json, a.projects_json AS current_projects
           FROM revisions r JOIN articles a ON a.id=r.article_id
           JOIN tracker_links l ON l.revision_id=r.id
           JOIN tracker_entries e ON e.event_key=l.event_key
           WHERE r.article_id=? AND r.revision=? AND e.scope=? AND e.project_id=?
           ORDER BY e.source_path, e.start_byte""",
        (article_id, revision, project, project_id),
    )
    result = []
    for row in rows:
        if _visible(project, row):
            _, issue, version, kind = row["event_key"].rsplit(":", 3)
            result.append(
                {
                    "eventKey": row["event_key"],
                    "issueId": int(issue),
                    "revision": int(version),
                    "kind": kind,
                    "source": row["source_path"],
                }
            )
    return result
