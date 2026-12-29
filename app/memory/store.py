"""Persistent SQLite storage and PII-scrubbing ADK BaseMemoryService implementations."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from google.adk.events.event import Event
from google.adk.memory.base_memory_service import BaseMemoryService, SearchMemoryResponse
from google.adk.memory.memory_entry import MemoryEntry
from google.adk.sessions.session import Session
from google.genai import types

from app.adapters.knowledge_base import tokenize
from app.adapters.pii import PiiScrubber


class SqliteBlogStore:
    """Thread-safe SQLite repository for blog drafts, publications, and scrubbed memories.

    Every SQL query uses bound ``?`` parameters to prevent SQL injection.
    """

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blog_drafts (
                    slug TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    body_markdown TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    audience TEXT NOT NULL,
                    style_category TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    review_approved INTEGER NOT NULL DEFAULT 0,
                    review_score INTEGER,
                    review_notes TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS published_posts (
                    publication_id TEXT PRIMARY KEY,
                    slug TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    release_note TEXT NOT NULL,
                    approved_by TEXT NOT NULL,
                    published_path TEXT,
                    published_at TEXT NOT NULL,
                    FOREIGN KEY (slug) REFERENCES blog_drafts(slug)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS author_memories (
                    content_hash TEXT PRIMARY KEY,
                    app_name TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    author TEXT NOT NULL,
                    content_text TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_author_memories_scope
                ON author_memories (app_name, user_id, created_at DESC)
                """
            )

    def save_draft(
        self,
        *,
        slug: str,
        title: str,
        summary: str,
        body_markdown: str,
        tags: list[str],
        audience: str,
        style_category: str,
        review_approved: bool | None = None,
        review_score: int | None = None,
        review_notes: str | None = None,
    ) -> dict[str, Any]:
        """Insert or increment-version a blog draft snapshot."""
        now = datetime.now(UTC).isoformat()
        tags_json = json.dumps(tags)
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                """
                SELECT version, status, review_approved, review_score, review_notes
                FROM blog_drafts WHERE slug = ?
                """,
                (slug,),
            ).fetchone()

            if existing is None:
                version = 1
                approved_flag = 1 if review_approved else 0
                status = "approved" if approved_flag else "draft"
                conn.execute(
                    """
                    INSERT INTO blog_drafts (
                        slug, title, summary, body_markdown, tags_json, audience,
                        style_category, version, status, review_approved,
                        review_score, review_notes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slug,
                        title,
                        summary,
                        body_markdown,
                        tags_json,
                        audience,
                        style_category,
                        version,
                        status,
                        approved_flag,
                        review_score,
                        review_notes,
                        now,
                    ),
                )
            else:
                version = int(existing["version"]) + 1
                approved_flag = (
                    int(existing["review_approved"])
                    if review_approved is None
                    else (1 if review_approved else 0)
                )
                score_val = existing["review_score"] if review_score is None else review_score
                notes_val = existing["review_notes"] if review_notes is None else review_notes
                status = (
                    "published"
                    if existing["status"] == "published"
                    else ("approved" if approved_flag else "draft")
                )
                conn.execute(
                    """
                    UPDATE blog_drafts
                    SET title = ?, summary = ?, body_markdown = ?, tags_json = ?,
                        audience = ?, style_category = ?, version = ?, status = ?,
                        review_approved = ?, review_score = ?, review_notes = ?,
                        updated_at = ?
                    WHERE slug = ?
                    """,
                    (
                        title,
                        summary,
                        body_markdown,
                        tags_json,
                        audience,
                        style_category,
                        version,
                        status,
                        approved_flag,
                        score_val,
                        notes_val,
                        now,
                        slug,
                    ),
                )
        return self.get_draft(slug) or {}

    def get_draft(self, slug: str) -> dict[str, Any] | None:
        """Fetch a single blog draft by slug, or None if missing."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM blog_drafts WHERE slug = ?",
                (slug,),
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["tags"] = json.loads(record.pop("tags_json"))
        record["review_approved"] = bool(record["review_approved"])
        return record

    def list_drafts(self, *, status_filter: str = "all", limit: int = 10) -> list[dict[str, Any]]:
        """List saved drafts ordered by most recently updated."""
        with self._lock, self._connect() as conn:
            if status_filter == "all":
                rows = conn.execute(
                    """
                    SELECT slug, title, status, version, review_score, updated_at
                    FROM blog_drafts ORDER BY updated_at DESC LIMIT ?
                    """,
                    (limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT slug, title, status, version, review_score, updated_at
                    FROM blog_drafts WHERE status = ? ORDER BY updated_at DESC LIMIT ?
                    """,
                    (status_filter, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def record_publication(
        self,
        *,
        slug: str,
        channel: str,
        release_note: str,
        approved_by: str,
        published_path: str | None,
    ) -> dict[str, Any]:
        """Persist a confirmed publication record and mark the draft as published."""
        publication_id = f"pub-{uuid.uuid4().hex[:12]}"
        now = datetime.now(UTC).isoformat()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO published_posts (
                    publication_id, slug, channel, release_note,
                    approved_by, published_path, published_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (publication_id, slug, channel, release_note, approved_by, published_path, now),
            )
            conn.execute(
                "UPDATE blog_drafts SET status = ?, updated_at = ? WHERE slug = ?",
                ("published", now, slug),
            )
        return {
            "publication_id": publication_id,
            "slug": slug,
            "channel": channel,
            "release_note": release_note,
            "approved_by": approved_by,
            "published_path": published_path,
            "published_at": now,
        }

    def list_publications(self, *, slug: str | None = None) -> list[dict[str, Any]]:
        """List recorded publications, optionally filtered by slug."""
        with self._lock, self._connect() as conn:
            if slug is None:
                rows = conn.execute(
                    "SELECT * FROM published_posts ORDER BY published_at DESC"
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM published_posts WHERE slug = ? ORDER BY published_at DESC",
                    (slug,),
                ).fetchall()
        return [dict(row) for row in rows]

    def upsert_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        author: str,
        content_text: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> bool:
        """Store a deduplicated memory row. Returns True if inserted, False if duplicate."""
        digest = hashlib.sha256(
            f"{app_name}:{user_id}:{content_text.strip().lower()}".encode()
        ).hexdigest()
        now = datetime.now(UTC).isoformat()
        meta_json = json.dumps(dict(metadata or {}), default=str)
        with self._lock, self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO author_memories (
                    content_hash, app_name, user_id, author, content_text,
                    metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (digest, app_name, user_id, author, content_text, meta_json, now),
            )
            return cursor.rowcount > 0

    def search_memories(
        self,
        *,
        app_name: str,
        user_id: str,
        query: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search stored memories for ``(app_name, user_id)`` via deterministic token overlap."""
        query_tokens = tokenize(query)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT author, content_text, metadata_json, created_at
                FROM author_memories
                WHERE app_name = ? AND user_id = ?
                ORDER BY created_at DESC
                """,
                (app_name, user_id),
            ).fetchall()

        scored: list[tuple[int, dict[str, Any]]] = []
        for row in rows:
            item = dict(row)
            overlap = len(query_tokens & tokenize(item["content_text"]))
            if overlap > 0:
                scored.append((overlap, item))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["created_at"]))
        return [item for _, item in scored[:limit]]

    def all_memories_text(self, *, app_name: str, user_id: str) -> list[str]:
        """Return all stored memory texts for a user (useful for diagnostics and tests)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT content_text FROM author_memories
                WHERE app_name = ? AND user_id = ?
                ORDER BY created_at ASC
                """,
                (app_name, user_id),
            ).fetchall()
        return [str(row["content_text"]) for row in rows]


def extract_text_from_content(content: types.Content | None) -> str:
    """Concatenate plain text parts from a google.genai ``Content`` object."""
    if content is None or not content.parts:
        return ""
    return " ".join(part.text.strip() for part in content.parts if part.text).strip()


def _scrub_content(content: types.Content, scrubber: PiiScrubber) -> types.Content:
    scrubbed_parts: list[types.Part] = []
    for part in content.parts or []:
        if part.text is not None:
            scrubbed_parts.append(types.Part(text=scrubber.scrub_text(part.text).text))
        else:
            scrubbed_parts.append(part)
    return types.Content(role=content.role, parts=scrubbed_parts)


def _scrub_memory_entries(
    memories: Sequence[MemoryEntry],
    scrubber: PiiScrubber,
) -> list[MemoryEntry]:
    result: list[MemoryEntry] = []
    for entry in memories:
        scrubbed_content = _scrub_content(entry.content, scrubber)
        scrubbed_meta = (
            scrubber.scrub_data(entry.custom_metadata) if entry.custom_metadata else None
        )
        result.append(
            entry.model_copy(update={"content": scrubbed_content, "custom_metadata": scrubbed_meta})
        )
    return result


class ScrubbedSqliteMemoryService(BaseMemoryService):
    """Persistent SQLite-backed ADK BaseMemoryService that scrubs PII before every write."""

    def __init__(self, store: SqliteBlogStore, scrubber: PiiScrubber) -> None:
        self._store = store
        self._scrubber = scrubber

    async def add_session_to_memory(self, session: Session) -> None:
        await self.add_events_to_memory(
            app_name=session.app_name,
            user_id=session.user_id,
            events=session.events,
            session_id=session.id,
        )

    async def add_events_to_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        events: Sequence[Event],
        session_id: str | None = None,
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        entries: list[MemoryEntry] = []
        for event in events:
            text = extract_text_from_content(event.content)
            if not text:
                continue
            entries.append(
                MemoryEntry(
                    content=types.Content(
                        role=(
                            event.content.role if event.content and event.content.role else "user"
                        ),
                        parts=[types.Part(text=text)],
                    ),
                    author=event.author,
                    custom_metadata={"session_id": session_id, **dict(custom_metadata or {})},
                )
            )
        if entries:
            await self.add_memory(app_name=app_name, user_id=user_id, memories=entries)

    async def add_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        memories: Sequence[MemoryEntry],
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        scrubbed_global_meta = self._scrubber.scrub_data(dict(custom_metadata or {}))
        for entry in _scrub_memory_entries(memories, self._scrubber):
            text = extract_text_from_content(entry.content)
            if not text:
                continue
            merged_meta = {**scrubbed_global_meta, **dict(entry.custom_metadata or {})}
            self._store.upsert_memory(
                app_name=app_name,
                user_id=user_id,
                author=entry.author or "memory_consolidator",
                content_text=text,
                metadata=merged_meta,
            )

    async def search_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        query: str,
    ) -> SearchMemoryResponse:
        rows = self._store.search_memories(app_name=app_name, user_id=user_id, query=query)
        memories = [
            MemoryEntry(
                content=types.Content(role="model", parts=[types.Part(text=row["content_text"])]),
                author=row["author"],
                timestamp=row["created_at"],
            )
            for row in rows
        ]
        return SearchMemoryResponse(memories=memories)


class ScrubbingMemoryServiceWrapper(BaseMemoryService):
    """Decorator enforcing PII redaction before writing to any remote BaseMemoryService."""

    def __init__(self, inner: BaseMemoryService, scrubber: PiiScrubber) -> None:
        self._inner = inner
        self._scrubber = scrubber

    def _scrub_event(self, event: Event) -> Event:
        if event.content is None:
            return event
        return event.model_copy(update={"content": _scrub_content(event.content, self._scrubber)})

    async def add_session_to_memory(self, session: Session) -> None:
        scrubbed_events = [self._scrub_event(ev) for ev in session.events]
        scrubbed_session = session.model_copy(update={"events": scrubbed_events})
        await self._inner.add_session_to_memory(scrubbed_session)

    async def add_events_to_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        events: Sequence[Event],
        session_id: str | None = None,
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        await self._inner.add_events_to_memory(
            app_name=app_name,
            user_id=user_id,
            events=[self._scrub_event(ev) for ev in events],
            session_id=session_id,
            custom_metadata=self._scrubber.scrub_data(dict(custom_metadata or {})),
        )

    async def add_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        memories: Sequence[MemoryEntry],
        custom_metadata: Mapping[str, object] | None = None,
    ) -> None:
        await self._inner.add_memory(
            app_name=app_name,
            user_id=user_id,
            memories=_scrub_memory_entries(memories, self._scrubber),
            custom_metadata=self._scrubber.scrub_data(dict(custom_metadata or {})),
        )

    async def search_memory(
        self,
        *,
        app_name: str,
        user_id: str,
        query: str,
    ) -> SearchMemoryResponse:
        scrubbed_query = self._scrubber.scrub_text(query).text
        return await self._inner.search_memory(
            app_name=app_name,
            user_id=user_id,
            query=scrubbed_query,
        )
