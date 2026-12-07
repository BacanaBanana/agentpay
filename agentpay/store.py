"""SQLite storage for payments plus a tamper-evident, hash-chained audit log."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    payee TEXT NOT NULL,
    amount INTEGER NOT NULL,          -- minor units
    currency TEXT NOT NULL,
    category TEXT NOT NULL,
    description TEXT NOT NULL,
    reason TEXT NOT NULL,             -- why the agent says it needs to pay
    status TEXT NOT NULL,             -- pending_approval|approved|executed|denied|rejected|failed|cancelled
    status_detail TEXT NOT NULL DEFAULT '',
    backend TEXT NOT NULL,
    backend_ref TEXT NOT NULL DEFAULT '',
    idempotency_key TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,              -- agent|human|system
    event TEXT NOT NULL,
    payment_id TEXT,
    data TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

COUNTS_TOWARD_LIMITS = ("pending_approval", "approved", "executed")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.lock = threading.RLock()

    # ---------- key/value (kill switch, sandbox balance) ----------
    def get(self, k: str, default: str | None = None) -> str | None:
        row = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return row["v"] if row else default

    def put(self, k: str, v: str) -> None:
        self.db.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))

    # ---------- payments ----------
    def insert_payment(self, p: dict) -> None:
        cols = ",".join(p)
        self.db.execute(f"INSERT INTO payments({cols}) VALUES({','.join('?' * len(p))})", tuple(p.values()))

    def update_payment(self, pid: str, **fields) -> None:
        fields["updated_at"] = now()
        sets = ",".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE payments SET {sets} WHERE id=?", (*fields.values(), pid))

    def payment(self, pid: str) -> dict | None:
        row = self.db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
        return dict(row) if row else None

    def by_idempotency(self, key: str) -> dict | None:
        row = self.db.execute("SELECT * FROM payments WHERE idempotency_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def payments(self, status: str | None = None, limit: int = 50) -> list[dict]:
        q, args = "SELECT * FROM payments", []
        if status:
            q += " WHERE status=?"
            args.append(status)
        q += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self.db.execute(q, args)]

    def spent_since(self, since_iso: str, currency: str) -> int:
        marks = ",".join("?" * len(COUNTS_TOWARD_LIMITS))
        row = self.db.execute(
            f"SELECT COALESCE(SUM(amount),0) s FROM payments WHERE created_at>=? AND currency=? AND status IN ({marks})",
            (since_iso, currency, *COUNTS_TOWARD_LIMITS),
        ).fetchone()
        return int(row["s"])

    # ---------- audit log ----------
    def audit(self, actor: str, event: str, payment_id: str | None = None, **data) -> None:
        with self.lock:
            last = self.db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else "genesis"
            ts = now()
            body = json.dumps(data, sort_keys=True, default=str)
            h = hashlib.sha256(f"{prev}|{ts}|{actor}|{event}|{payment_id}|{body}".encode()).hexdigest()
            self.db.execute(
                "INSERT INTO audit(ts,actor,event,payment_id,data,prev_hash,hash) VALUES(?,?,?,?,?,?,?)",
                (ts, actor, event, payment_id, body, prev, h),
            )

    def audit_rows(self, limit: int = 100) -> list[dict]:
        rows = self.db.execute("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in reversed(rows)]

    def verify_audit(self) -> tuple[bool, str]:
        prev = "genesis"
        n = 0
        for r in self.db.execute("SELECT * FROM audit ORDER BY seq"):
            expect = hashlib.sha256(
                f"{prev}|{r['ts']}|{r['actor']}|{r['event']}|{r['payment_id']}|{r['data']}".encode()
            ).hexdigest()
            if r["prev_hash"] != prev or r["hash"] != expect:
                return False, f"audit log broken at entry {r['seq']}"
            prev = r["hash"]
            n += 1
        return True, f"audit log intact ({n} entries)"
