from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import aiosqlite


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: Optional[aiosqlite.Connection] = None

    async def init(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS submissions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tweet_id TEXT NOT NULL,
                tweet_url TEXT NOT NULL,
                author TEXT,
                title TEXT,
                bvid TEXT,
                status TEXT NOT NULL,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_submissions_tweet_id ON submissions(tweet_id)"
        )
        await self._conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not initialized")
        return self._conn

    async def create_job(self, tweet_id: str, tweet_url: str, status: str = "queued") -> int:
        now = _utc_now()
        cursor = await self.conn.execute(
            """
            INSERT INTO submissions (tweet_id, tweet_url, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (tweet_id, tweet_url, status, now, now),
        )
        await self.conn.commit()
        return int(cursor.lastrowid)

    async def update_job(self, job_id: int, **fields: Any) -> None:
        if not fields:
            return
        allowed = {"tweet_url", "author", "title", "bvid", "status", "error_message"}
        updates = {k: v for k, v in fields.items() if k in allowed}
        if not updates:
            return
        updates["updated_at"] = _utc_now()
        assignments = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [job_id]
        await self.conn.execute(f"UPDATE submissions SET {assignments} WHERE id = ?", values)
        await self.conn.commit()

    async def find_latest_success(self, tweet_id: str) -> Optional[dict[str, Any]]:
        cursor = await self.conn.execute(
            """
            SELECT * FROM submissions
            WHERE tweet_id = ? AND status = 'success' AND bvid IS NOT NULL AND bvid != ''
            ORDER BY id DESC LIMIT 1
            """,
            (tweet_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def find_latest_by_tweet_id(self, tweet_id: str) -> Optional[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM submissions WHERE tweet_id = ? ORDER BY id DESC LIMIT 1",
            (tweet_id,),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def get_recent_history(self, limit: int = 10) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM submissions ORDER BY id DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_unresolved_failed(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return latest failed row per tweet_id that has never succeeded, oldest first."""
        cursor = await self.conn.execute(
            """
            SELECT s.*
            FROM submissions s
            INNER JOIN (
                SELECT tweet_id, MAX(id) AS max_id
                FROM submissions
                WHERE status = 'failed'
                  AND tweet_id NOT IN (
                      SELECT DISTINCT tweet_id FROM submissions WHERE status = 'success'
                  )
                GROUP BY tweet_id
            ) latest ON s.id = latest.max_id
            ORDER BY s.id ASC
            LIMIT ?
            """,
            (limit,),
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_stats(self) -> dict[str, int]:
        cursor = await self.conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM submissions GROUP BY status"
        )
        rows = await cursor.fetchall()
        stats = {r["status"]: int(r["cnt"]) for r in rows}
        stats["total"] = sum(stats.values())
        return stats
