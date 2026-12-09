"""SQLite-backed review queue.

A proposal's fingerprint is the identity of the decision (subject + exact writes).
Once a fingerprint is approved or rejected it is never re-queued, which is what
makes daily re-runs safe.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterator

from .models import MatchReport, Proposal


class Status(StrEnum):
    PENDING = "pending"  # awaiting a reviewer
    APPLIED = "applied"  # approved and written to the CRM
    FAILED = "failed"  # approved but the write failed; can be retried
    REJECTED = "rejected"
    SUPERSEDED = "superseded"  # no longer produced by the pipeline (CRM or site changed)


DECIDED = (Status.APPLIED, Status.REJECTED)

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    title TEXT NOT NULL,
    confidence TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    results TEXT NOT NULL DEFAULT '[]',
    error TEXT,
    first_seen_run INTEGER NOT NULL,
    last_seen_run INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    recycled_account_id TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary TEXT,
    report TEXT
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class StoredProposal:
    id: int
    fingerprint: str
    kind: str
    subject: str
    title: str
    confidence: str
    payload: dict[str, Any]
    status: Status
    results: list[dict[str, Any]]
    error: str | None
    created_at: str
    decided_at: str | None
    # Account this proposal created and a reviewer later reverted. The API can't delete,
    # so re-approving reuses (reactivates) it instead of creating a second copy.
    recycled_account_id: str | None = None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> StoredProposal:
        return cls(
            id=row["id"],
            fingerprint=row["fingerprint"],
            kind=row["kind"],
            subject=row["subject"],
            title=row["title"],
            confidence=row["confidence"],
            payload=json.loads(row["payload"]),
            status=Status(row["status"]),
            results=json.loads(row["results"]),
            error=row["error"],
            created_at=row["created_at"],
            decided_at=row["decided_at"],
            recycled_account_id=row["recycled_account_id"],
        )


@dataclass
class SyncResult:
    new: int = 0
    refreshed: int = 0
    skipped_decided: int = 0
    superseded: int = 0


class Store:
    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(proposals)")}
        if "recycled_account_id" not in columns:  # databases created before undo support
            self._conn.execute("ALTER TABLE proposals ADD COLUMN recycled_account_id TEXT")

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._conn:
            yield self._conn

    # -- runs ---------------------------------------------------------------

    def start_run(self) -> int:
        with self._tx() as c:
            return c.execute("INSERT INTO runs (started_at) VALUES (?)", (_now(),)).lastrowid

    def finish_run(self, run_id: int, summary: dict[str, Any], report: MatchReport) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE runs SET finished_at = ?, summary = ?, report = ? WHERE id = ?",
                (
                    _now(),
                    json.dumps(summary),
                    json.dumps({"locations": report.locations, "unlisted_accounts": report.unlisted_accounts}),
                    run_id,
                ),
            )

    def latest_run(self) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM runs WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return None
        return {
            "id": row["id"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "summary": json.loads(row["summary"]),
            "report": json.loads(row["report"]),
        }

    # -- proposals ------------------------------------------------------------

    def sync_proposals(self, run_id: int, proposals: list[Proposal]) -> SyncResult:
        """Queue this run's proposals without re-queuing anything already decided."""
        result = SyncResult()
        seen: set[str] = set()
        with self._tx() as c:
            for p in proposals:
                fp = p.fingerprint
                if fp in seen:
                    continue
                seen.add(fp)
                row = c.execute("SELECT status FROM proposals WHERE fingerprint = ?", (fp,)).fetchone()
                payload = json.dumps(p.to_payload())
                if row is None:
                    c.execute(
                        """INSERT INTO proposals (fingerprint, kind, subject, title, confidence, payload,
                               first_seen_run, last_seen_run, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (fp, str(p.kind), p.subject, p.title, str(p.confidence), payload, run_id, run_id, _now()),
                    )
                    result.new += 1
                elif Status(row["status"]) in DECIDED:
                    result.skipped_decided += 1
                else:
                    # Same decision still needed: refresh evidence, revive if it had been superseded.
                    status = Status.PENDING if row["status"] == Status.SUPERSEDED else row["status"]
                    c.execute(
                        """UPDATE proposals SET payload = ?, title = ?, confidence = ?, status = ?, last_seen_run = ?
                           WHERE fingerprint = ?""",
                        (payload, p.title, str(p.confidence), status, run_id, fp),
                    )
                    result.refreshed += 1
            # Anything still awaiting action that this run no longer produces is out of date.
            # (A failed proposal that already wrote something stays failed so it can be finished.)
            result.superseded = c.execute(
                """UPDATE proposals SET status = ?
                   WHERE last_seen_run < ? AND (status = ? OR (status = ? AND results = '[]'))""",
                (Status.SUPERSEDED, run_id, Status.PENDING, Status.FAILED),
            ).rowcount
        return result

    def list(self, status: Status | None = None) -> list[StoredProposal]:
        if status is None:
            rows = self._conn.execute("SELECT * FROM proposals ORDER BY kind, title COLLATE NOCASE").fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM proposals WHERE status = ? ORDER BY kind, title COLLATE NOCASE", (status,)
            ).fetchall()
        return [StoredProposal.from_row(r) for r in rows]

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT status, COUNT(*) AS n FROM proposals GROUP BY status").fetchall()
        counts = {s.value: 0 for s in Status}
        counts.update({r["status"]: r["n"] for r in rows})
        return counts

    def last_decision_at(self) -> str | None:
        row = self._conn.execute("SELECT MAX(decided_at) AS t FROM proposals").fetchone()
        return row["t"]

    def get(self, proposal_id: int) -> StoredProposal | None:
        row = self._conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        return StoredProposal.from_row(row) if row else None

    def save_results(self, proposal_id: int, results: list[dict[str, Any]]) -> None:
        """Persist progress after each write so a retry never repeats a completed step."""
        with self._tx() as c:
            c.execute("UPDATE proposals SET results = ? WHERE id = ?", (json.dumps(results), proposal_id))

    def reopen(self, proposal_id: int) -> None:
        """Undo a rejection. Nothing was written, so it simply goes back to the queue."""
        with self._tx() as c:
            c.execute(
                "UPDATE proposals SET status = ?, error = NULL, decided_at = NULL WHERE id = ? AND status = ?",
                (Status.PENDING, proposal_id, Status.REJECTED),
            )

    def mark_reverted(self, proposal_id: int, created_account_id: str | None) -> None:
        """Undo an approval after its writes were reversed: back to the queue, undecided."""
        with self._tx() as c:
            c.execute(
                """UPDATE proposals SET status = ?, results = '[]', error = NULL, decided_at = NULL,
                       recycled_account_id = COALESCE(?, recycled_account_id)
                   WHERE id = ?""",
                (Status.PENDING, created_account_id, proposal_id),
            )

    def set_error(self, proposal_id: int, error: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE proposals SET error = ? WHERE id = ?", (error, proposal_id))

    def set_status(self, proposal_id: int, status: Status, error: str | None = None) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE proposals SET status = ?, error = ?, decided_at = ? WHERE id = ?",
                (status, error, _now(), proposal_id),
            )
