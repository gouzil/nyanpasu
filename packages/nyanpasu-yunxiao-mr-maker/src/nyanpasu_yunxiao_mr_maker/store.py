from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from typing import TYPE_CHECKING

from nyanpasu_yunxiao_mr_maker.models import ManagedMergeRequest, MergeRequestResult

if TYPE_CHECKING:
    from pathlib import Path


class YunxiaoMrMakerStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS yunxiao_mr_maker_results (
                    task_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    mr_iid INTEGER,
                    mr_url TEXT,
                    error TEXT,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS yunxiao_mr_maker_managed (
                    task_id TEXT PRIMARY KEY,
                    repo TEXT NOT NULL,
                    mr_iid INTEGER NOT NULL,
                    mr_url TEXT NOT NULL,
                    branch_name TEXT NOT NULL,
                    base_branch TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    task TEXT NOT NULL,
                    context_key TEXT NOT NULL,
                    last_digest TEXT NOT NULL,
                    active INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )

    def upsert_result(self, result: MergeRequestResult) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO yunxiao_mr_maker_results
                    (task_id, status, repo, branch_name, mr_iid, mr_url, error, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status = excluded.status,
                    repo = excluded.repo,
                    branch_name = excluded.branch_name,
                    mr_iid = excluded.mr_iid,
                    mr_url = excluded.mr_url,
                    error = excluded.error,
                    updated_at = excluded.updated_at
                """,
                (
                    result.task_id,
                    result.status,
                    result.repo,
                    result.branch_name,
                    result.mr_iid,
                    result.mr_url,
                    result.error,
                    result.updated_at,
                ),
            )

    def get_result(self, task_id: str) -> MergeRequestResult | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT task_id, status, repo, branch_name, mr_iid, mr_url, error, updated_at "
                "FROM yunxiao_mr_maker_results WHERE task_id = ?",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        return MergeRequestResult(
            task_id=row["task_id"],
            status=row["status"],
            repo=row["repo"],
            branch_name=row["branch_name"],
            mr_iid=row["mr_iid"],
            mr_url=row["mr_url"],
            error=row["error"],
            updated_at=row["updated_at"],
        )

    def upsert_managed(self, record: ManagedMergeRequest) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                """
                INSERT INTO yunxiao_mr_maker_managed
                    (task_id, repo, mr_iid, mr_url, branch_name, base_branch, title, body, task,
                     context_key, last_digest, active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    repo = excluded.repo,
                    mr_iid = excluded.mr_iid,
                    mr_url = excluded.mr_url,
                    branch_name = excluded.branch_name,
                    base_branch = excluded.base_branch,
                    title = excluded.title,
                    body = excluded.body,
                    task = excluded.task,
                    context_key = excluded.context_key,
                    last_digest = excluded.last_digest,
                    active = excluded.active,
                    updated_at = excluded.updated_at
                """,
                (
                    record.task_id,
                    record.repo,
                    record.mr_iid,
                    record.mr_url,
                    record.branch_name,
                    record.base_branch,
                    record.title,
                    record.body,
                    record.task,
                    record.context_key,
                    record.last_digest,
                    int(record.active),
                    record.created_at,
                    record.updated_at,
                ),
            )

    def get_managed(self, task_id: str) -> ManagedMergeRequest | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT * FROM yunxiao_mr_maker_managed WHERE task_id = ?", (task_id,)).fetchone()
        return _managed(row) if row is not None else None

    def list_active_managed(self) -> list[ManagedMergeRequest]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT * FROM yunxiao_mr_maker_managed WHERE active = 1 ORDER BY updated_at").fetchall()
        return [_managed(row) for row in rows]

    def update_managed_cursor(self, *, task_id: str, last_digest: str, active: bool) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "UPDATE yunxiao_mr_maker_managed SET last_digest = ?, active = ?, updated_at = ? WHERE task_id = ?",
                (last_digest, int(active), time.time(), task_id),
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        return db


def _managed(row: sqlite3.Row) -> ManagedMergeRequest:
    return ManagedMergeRequest(
        task_id=row["task_id"],
        repo=row["repo"],
        mr_iid=row["mr_iid"],
        mr_url=row["mr_url"],
        branch_name=row["branch_name"],
        base_branch=row["base_branch"],
        title=row["title"],
        body=row["body"],
        task=row["task"],
        context_key=row["context_key"],
        last_digest=row["last_digest"],
        active=bool(row["active"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
