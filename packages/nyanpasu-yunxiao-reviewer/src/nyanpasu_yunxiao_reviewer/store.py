from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from typing import TYPE_CHECKING, Any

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
                    ci_status TEXT NOT NULL DEFAULT '',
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
                CREATE TABLE IF NOT EXISTS yunxiao_reviewer_comments (
                    repo TEXT NOT NULL,
                    iid INTEGER NOT NULL,
                    comment_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    observed_at REAL NOT NULL,
                    PRIMARY KEY (repo, iid, comment_id)
                );
                CREATE TABLE IF NOT EXISTS yunxiao_reviewer_reviewers (
                    repo TEXT NOT NULL,
                    iid INTEGER NOT NULL,
                    reviewer_key TEXT NOT NULL,
                    observed_at REAL NOT NULL,
                    PRIMARY KEY (repo, iid, reviewer_key)
                );
                """
            )
            columns = {row[1] for row in db.execute("PRAGMA table_info(yunxiao_reviewer_heads)")}
            if "ci_status" not in columns:
                db.execute("ALTER TABLE yunxiao_reviewer_heads ADD COLUMN ci_status TEXT NOT NULL DEFAULT ''")

    def observe(
        self, *, repo: str, iid: int, head_sha: str, updated_at: str, ci_status: str | None = None
    ) -> tuple[bool, bool, bool, bool]:
        """Record a head and CI status, reporting (changed, first, head_changed, ci_changed).

        ``ci_status=None`` means CI was not observed this cycle; keep the stored value.
        """
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT head_sha, ci_status FROM yunxiao_reviewer_heads WHERE repo = ? AND iid = ?", (repo, iid)
            ).fetchone()
            first = row is None
            head_changed = first or row[0] != head_sha
            if ci_status is None:
                ci_status = row[1] if row is not None else ""
            ci_changed = not first and row[1] != ci_status
            if not head_changed and not ci_changed:
                return False, False, False, False
            db.execute(
                """
                INSERT INTO yunxiao_reviewer_heads (repo, iid, head_sha, ci_status, updated_at, observed_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(repo, iid) DO UPDATE SET
                    head_sha = excluded.head_sha,
                    ci_status = excluded.ci_status,
                    updated_at = excluded.updated_at,
                    observed_at = excluded.observed_at
                """,
                (repo, iid, head_sha, ci_status, updated_at, time.time()),
            )
        return True, first, head_changed, ci_changed

    def heads(self, repo: str) -> list[tuple[int, str]]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT iid, head_sha FROM yunxiao_reviewer_heads WHERE repo = ?", (repo,)).fetchall()
        return [(int(row[0]), str(row[1])) for row in rows]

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

    def new_comments(self, *, repo: str, iid: int, comments: tuple[Any, ...]) -> list[Any]:
        """Return unseen comments; the first observation baselines existing comments."""
        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT comment_id FROM yunxiao_reviewer_comments WHERE repo = ? AND iid = ?", (repo, iid)
            ).fetchall()
            known = {row[0] for row in rows}
            if not known:
                db.execute(
                    "INSERT OR IGNORE INTO yunxiao_reviewer_comments "
                    "(repo, iid, comment_id, created_at, observed_at) VALUES (?, ?, '', '', ?)",
                    (repo, iid, time.time()),
                )
                db.executemany(
                    "INSERT OR IGNORE INTO yunxiao_reviewer_comments "
                    "(repo, iid, comment_id, created_at, observed_at) VALUES (?, ?, ?, ?, ?)",
                    [
                        (repo, iid, comment.comment_id, comment.created_at, time.time())
                        for comment in comments
                        if comment.comment_id
                    ],
                )
                return []
            return [comment for comment in comments if comment.comment_id and comment.comment_id not in known]

    def new_reviewers(self, *, repo: str, iid: int, reviewers: tuple[Any, ...]) -> list[Any]:
        """Return unseen reviewers; the first observation baselines existing reviewers."""
        with closing(self._connect()) as db, db:
            rows = db.execute(
                "SELECT reviewer_key FROM yunxiao_reviewer_reviewers WHERE repo = ? AND iid = ?", (repo, iid)
            ).fetchall()
            known = {row[0] for row in rows}
            if not known:
                db.execute(
                    "INSERT OR IGNORE INTO yunxiao_reviewer_reviewers (repo, iid, reviewer_key, observed_at) "
                    "VALUES (?, ?, '', ?)",
                    (repo, iid, time.time()),
                )
                db.executemany(
                    "INSERT OR IGNORE INTO yunxiao_reviewer_reviewers (repo, iid, reviewer_key, observed_at) "
                    "VALUES (?, ?, ?, ?)",
                    [(repo, iid, reviewer.key, time.time()) for reviewer in reviewers if getattr(reviewer, "key", "")],
                )
                return []
            return [reviewer for reviewer in reviewers if reviewer.key and reviewer.key not in known]

    def record_reviewer(self, *, repo: str, iid: int, reviewer: Any) -> None:
        if not reviewer.key:
            return
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO yunxiao_reviewer_reviewers (repo, iid, reviewer_key, observed_at) VALUES (?, ?, ?, ?)",
                (repo, iid, reviewer.key, time.time()),
            )

    def record_comment(self, *, repo: str, iid: int, comment: Any) -> None:
        if not comment.comment_id:
            return
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO yunxiao_reviewer_comments "
                "(repo, iid, comment_id, created_at, observed_at) VALUES (?, ?, ?, ?, ?)",
                (repo, iid, comment.comment_id, comment.created_at, time.time()),
            )

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=30)
