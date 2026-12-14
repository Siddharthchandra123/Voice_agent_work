import asyncio
import re
import sqlite3
import threading
import uuid

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from app.config import settings


MEMORY_CATEGORIES = {
    "fact",
    "preference",
    "project",
    "instruction"
}


def utc_now():
    return datetime.now(timezone.utc).isoformat()


class MemoryStore:

    def __init__(self, db_path=None):

        raw_path = db_path or settings.agent_memory_db_path
        self.path = Path(raw_path).expanduser()

        if not self.path.is_absolute():
            self.path = Path.cwd() / self.path

        self.lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

        self.initialize()

    @contextmanager
    def connection(self):

        conn = sqlite3.connect(
            str(self.path),
            timeout=15
        )

        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")

        try:
            yield conn
            conn.commit()

        except Exception:
            conn.rollback()
            raise

        finally:
            conn.close()

    def initialize(self):

        with self.lock, self.connection() as db:

            db.execute("PRAGMA journal_mode=WAL")

            db.executescript("""
                CREATE TABLE IF NOT EXISTS memories (

                    id TEXT PRIMARY KEY,

                    scope_id TEXT NOT NULL,

                    category TEXT NOT NULL,

                    content TEXT NOT NULL,

                    source TEXT NOT NULL,

                    importance REAL NOT NULL DEFAULT 0.5,

                    created_at TEXT NOT NULL,

                    updated_at TEXT NOT NULL,

                    last_accessed_at TEXT,

                    UNIQUE(scope_id, category, content)
                );

                CREATE INDEX IF NOT EXISTS idx_memories_scope
                ON memories(scope_id, updated_at);

                CREATE TABLE IF NOT EXISTS episodes (

                    id TEXT PRIMARY KEY,

                    scope_id TEXT NOT NULL,

                    session_id TEXT NOT NULL,

                    user_message TEXT NOT NULL,

                    assistant_response TEXT NOT NULL,

                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_episodes_scope
                ON episodes(scope_id, session_id, created_at);
            """)

    @staticmethod
    def validate_scope(scope_id):

        if not isinstance(scope_id, str):
            raise ValueError("Invalid memory scope.")

        scope_id = scope_id.strip()

        if not scope_id or len(scope_id) > 128:
            raise ValueError("Invalid memory scope length.")

        return scope_id

    @staticmethod
    def tokens(text):

        stopwords = {
            "the", "and", "for", "with", "that",
            "this", "from", "have", "has", "are",
            "was", "were", "you", "your", "what",
            "how", "can", "could", "would", "should"
        }

        return {
            word for word in re.findall(
                r"[a-z0-9_]{2,}",
                text.lower()
            )
            if word not in stopwords
        }

    def remember_sync(
        self,
        scope_id,
        content,
        category="fact",
        source="user",
        importance=0.5
    ):

        scope_id = self.validate_scope(scope_id)

        if category not in MEMORY_CATEGORIES:
            raise ValueError("Invalid memory category.")

        if not isinstance(content, str):
            raise ValueError("Memory content must be text.")

        content = content.strip()

        if not content or len(content) > 4000:
            raise ValueError("Invalid memory content length.")

        if not isinstance(source, str) or len(source) > 100:
            raise ValueError("Invalid memory source.")

        if (
            isinstance(importance, bool)
            or not isinstance(importance, (int, float))
            or not 0 <= importance <= 1
        ):
            raise ValueError("Importance must be between 0 and 1.")

        now = utc_now()

        with self.lock, self.connection() as db:

            existing = db.execute(
                """
                SELECT id FROM memories
                WHERE scope_id=? AND category=? AND content=?
                """,
                (scope_id, category, content)
            ).fetchone()

            if existing:

                memory_id = existing["id"]

                db.execute(
                    """
                    UPDATE memories
                    SET source=?, importance=?, updated_at=?
                    WHERE id=?
                    """,
                    (source, float(importance), now, memory_id)
                )

            else:

                memory_id = str(uuid.uuid4())

                db.execute(
                    """
                    INSERT INTO memories (
                        id, scope_id, category, content,
                        source, importance, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        memory_id,
                        scope_id,
                        category,
                        content,
                        source,
                        float(importance),
                        now,
                        now
                    )
                )

        return {
            "id": memory_id,
            "scope_id": scope_id,
            "category": category,
            "content": content,
            "importance": float(importance)
        }

    async def remember(self, *args, **kwargs):

        return await asyncio.to_thread(
            self.remember_sync,
            *args,
            **kwargs
        )

    def search_sync(self, scope_id, query, limit=5):

        scope_id = self.validate_scope(scope_id)

        if not isinstance(query, str):
            raise ValueError("Query must be text.")

        if not 1 <= limit <= 20:
            raise ValueError("Invalid search limit.")

        query_tokens = self.tokens(query)

        with self.lock, self.connection() as db:

            rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_id=?
                ORDER BY updated_at DESC
                LIMIT 500
                """,
                (scope_id,)
            ).fetchall()

            ranked = []

            for row in rows:

                content_tokens = self.tokens(row["content"])

                overlap = len(query_tokens & content_tokens)

                if query_tokens and overlap == 0:
                    continue

                score = (
                    overlap / max(len(query_tokens), 1)
                    + row["importance"] * 0.05
                )

                ranked.append((score, row))

            ranked.sort(
                key=lambda x: (
                    x[0],
                    x[1]["importance"],
                    x[1]["updated_at"]
                ),
                reverse=True
            )

            selected = ranked[:limit]

            now = utc_now()

            db.executemany(
                """
                UPDATE memories
                SET last_accessed_at=?
                WHERE id=?
                """,
                [(now, row["id"]) for _, row in selected]
            )

            return [
                {
                    "id": row["id"],
                    "category": row["category"],
                    "content": row["content"],
                    "importance": row["importance"],
                    "score": round(score, 4),
                    "updated_at": row["updated_at"]
                }
                for score, row in selected
            ]

    async def search(self, *args, **kwargs):

        return await asyncio.to_thread(
            self.search_sync,
            *args,
            **kwargs
        )

    def list_sync(self, scope_id, limit=50):

        scope_id = self.validate_scope(scope_id)

        if not 1 <= limit <= 100:
            raise ValueError("Invalid list limit.")

        with self.lock, self.connection() as db:

            rows = db.execute(
                """
                SELECT * FROM memories
                WHERE scope_id=?
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (scope_id, limit)
            ).fetchall()

            return [dict(row) for row in rows]

    async def list_memories(self, *args, **kwargs):

        return await asyncio.to_thread(
            self.list_sync,
            *args,
            **kwargs
        )

    def forget_sync(self, scope_id, memory_id):

        scope_id = self.validate_scope(scope_id)

        with self.lock, self.connection() as db:

            cursor = db.execute(
                """
                DELETE FROM memories
                WHERE id=? AND scope_id=?
                """,
                (memory_id, scope_id)
            )

            return cursor.rowcount == 1

    async def forget(self, *args, **kwargs):

        return await asyncio.to_thread(
            self.forget_sync,
            *args,
            **kwargs
        )

    def save_episode_sync(
        self,
        scope_id,
        session_id,
        user_message,
        assistant_response
    ):

        scope_id = self.validate_scope(scope_id)
        session_id = self.validate_scope(session_id)

        if not isinstance(user_message, str):
            raise ValueError("Invalid user message.")

        if not isinstance(assistant_response, str):
            raise ValueError("Invalid assistant response.")

        if len(user_message) > 20000 or len(assistant_response) > 20000:
            raise ValueError("Episode exceeds size limit.")

        episode_id = str(uuid.uuid4())
        now = utc_now()

        with self.lock, self.connection() as db:

            db.execute(
                """
                INSERT INTO episodes (
                    id, scope_id, session_id,
                    user_message, assistant_response, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    episode_id,
                    scope_id,
                    session_id,
                    user_message,
                    assistant_response,
                    now
                )
            )

        return {
            "id": episode_id,
            "created_at": now
        }

    async def save_episode(self, *args, **kwargs):

        return await asyncio.to_thread(
            self.save_episode_sync,
            *args,
            **kwargs
        )

    def load_history_sync(
        self,
        scope_id,
        session_id,
        limit=10
    ):

        scope_id = self.validate_scope(scope_id)
        session_id = self.validate_scope(session_id)

        if not 1 <= limit <= 100:
            raise ValueError("Invalid history limit.")

        with self.lock, self.connection() as db:

            rows = db.execute(
                """
                SELECT user_message, assistant_response
                FROM episodes
                WHERE scope_id=? AND session_id=?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (scope_id, session_id, limit)
            ).fetchall()

            history = []

            for row in reversed(rows):

                history.append({
                    "role": "user",
                    "content": row["user_message"]
                })

                history.append({
                    "role": "assistant",
                    "content": row["assistant_response"]
                })

            return history

    async def load_history(self, *args, **kwargs):

        return await asyncio.to_thread(
            self.load_history_sync,
            *args,
            **kwargs
        )

    def stats_sync(self, scope_id):

        scope_id = self.validate_scope(scope_id)

        with self.lock, self.connection() as db:

            memories = db.execute(
                "SELECT COUNT(*) FROM memories WHERE scope_id=?",
                (scope_id,)
            ).fetchone()[0]

            episodes = db.execute(
                "SELECT COUNT(*) FROM episodes WHERE scope_id=?",
                (scope_id,)
            ).fetchone()[0]

        return {
            "scope_id": scope_id,
            "memories": memories,
            "episodes": episodes,
            "database": str(self.path)
        }

    async def stats(self, scope_id):

        return await asyncio.to_thread(
            self.stats_sync,
            scope_id
        )


memory = MemoryStore()
