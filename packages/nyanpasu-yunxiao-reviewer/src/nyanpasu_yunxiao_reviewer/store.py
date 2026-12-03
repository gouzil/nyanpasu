from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


class YunxiaoReviewerStore:
    """Small persistent state for poll baselines and published reviews."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS yunxiao_reviewer_heads (
                    repo TEXT NOT NULL,
                    iid INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    observed_at REAL NOT NULL,
                    PRIMARY KEY (repo, iid)
                );
                CREATE TABLE IF NOT EXISTS yunxiao_reviewer_publications (
                    task_id TEXT PRIMARY KEY,
                    repo TEXT NOT NULL,
                    iid INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    comment_id TEXT NOT NULL,
                    posted_at REAL NOT NULL
                );
                """
            )

    def observe(self, *, repo: str, iid: int, head_sha: str, updated_at: str) -> tuple[bool, bool]:
        """Record a head and report (changed, first observation)."""
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT head_sha FROM yunxiao_reviewer_heads WHERE repo = ? AND iid = ?", (repo, iid)
            ).fetchone()
            if row is not None and row[0] == head_sha:
                return False, False
            db.execute(
                """
                INSERT INTO yunxiao_reviewer_heads (repo, iid, head_sha, updated_at, observed_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(repo, iid) DO UPDATE SET
                    head_sha = excluded.head_sha,
                    updated_at = excluded.updated_at,
                    observed_at = excluded.observed_at
                """,
                (repo, iid, head_sha, updated_at, time.time()),
            )
        return True, row is None

    def forget(self, *, repo: str, iid: int) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM yunxiao_reviewer_heads WHERE repo = ? AND iid = ?", (repo, iid))

    def was_published(self, task_id: str) -> bool:
        with closing(self._connect()) as db, db:
            row = db.execute("SELECT 1 FROM yunxiao_reviewer_publications WHERE task_id = ?", (task_id,)).fetchone()
        return row is not None

    def record_publication(self, *, task_id: str, repo: str, iid: int, head_sha: str, comment_id: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT OR REPLACE INTO yunxiao_reviewer_publications
                    (task_id, repo, iid, head_sha, comment_id, posted_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (task_id, repo, iid, head_sha, comment_id, time.time()),
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30)
