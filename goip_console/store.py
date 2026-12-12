"""SQLite store: received SMS, sent items, settings snapshots, AI proposals, audit trail, raw pushes.

The device keeps only 20 messages per line and loses them on restart, so this database is the
durable inbox.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sms (
    id INTEGER PRIMARY KEY, source TEXT NOT NULL, line INTEGER, card TEXT, sender TEXT NOT NULL,
    device_time TEXT NOT NULL, text TEXT NOT NULL, first_seen REAL NOT NULL,
    UNIQUE(line, sender, text, device_time));
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, line INTEGER NOT NULL,
    number TEXT NOT NULL, text TEXT NOT NULL, smskey TEXT, status TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, grp TEXT NOT NULL, form_id TEXT NOT NULL,
    reason TEXT NOT NULL, fields TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, question TEXT NOT NULL, answer TEXT NOT NULL,
    changes TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending');
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS push_raw (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, addr TEXT NOT NULL, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY, expires REAL NOT NULL);
"""


class Store:
    def __init__(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()  # one connection shared by the web, poller and push threads
        with self._lock:
            self._db.executescript(_SCHEMA)
            self._db.execute("PRAGMA journal_mode=WAL")

    def _run(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._db.execute(sql, args)
            self._db.commit()
            return cur

    def _rows(self, sql: str, args: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, args).fetchall()]

    # ---- received SMS ----------------------------------------------------------------------
    def add_sms(self, source: str, line: int | None, card: str, sender: str,
                device_time: str, text: str) -> bool:
        """Store one message; returns False when it was already known (poll and push overlap)."""
        if line is None:
            # The unique key does not collapse rows without a line (NULLs count as different), so look first.
            if self._rows("SELECT 1 FROM sms WHERE line IS NULL AND sender=? AND text=? AND device_time=? LIMIT 1",
                          (sender, text, device_time)):
                return False
        cur = self._run(
            "INSERT OR IGNORE INTO sms(source,line,card,sender,device_time,text,first_seen)"
            " VALUES(?,?,?,?,?,?,?)", (source, line, card, sender, device_time, text, time.time()))
        return cur.rowcount > 0

    def has_push_near(self, line: int | None, sender: str, text: str, received_at: float | None,
                      tolerance_s: float = 600) -> bool:
        """Was this same message already stored by push around `received_at`?

        A pushed message carries no device clock, so the match is on content plus arrival time. The
        device keeps a message for as long as it runs, so a time window measured from "now" would let
        the poll store the pushed message a second time once the window has passed. With no usable
        device time, any pushed copy of the same content counts.
        """
        if received_at is None:
            rows = self._rows("SELECT 1 FROM sms WHERE source='push' AND line IS ? AND sender=? AND text=? LIMIT 1",
                              (line, sender, text))
        else:
            rows = self._rows("SELECT 1 FROM sms WHERE source='push' AND line IS ? AND sender=? AND text=?"
                              " AND first_seen BETWEEN ? AND ? LIMIT 1",
                              (line, sender, text, received_at - tolerance_s, received_at + tolerance_s))
        return bool(rows)

    def list_sms(self, limit: int = 200, before_id: int | None = None, search: str = "",
                 line: int | None = None) -> list[dict]:
        """Newest first. `before_id` pages back in time; `search` matches part of the sender or the text."""
        where, args = [], []
        if before_id is not None:
            where.append("id < ?")
            args.append(before_id)
        if search:
            # The typed text is matched as it stands: % and _ are not wildcards for the operator.
            like = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(sender LIKE ? ESCAPE '\\' OR text LIKE ? ESCAPE '\\')")
            args += [like, like]
        if line is not None:
            where.append("line = ?")
            args.append(line)
        sql = "SELECT * FROM sms" + (" WHERE " + " AND ".join(where) if where else "")
        # Ids rise with arrival, so paging by id keeps the same order as the list itself.
        return self._rows(sql + " ORDER BY id DESC LIMIT ?", (*args, limit))

    def sms_lines(self) -> list[int]:
        """The lines that have ever received a message, for the inbox's line filter."""
        return [r["line"] for r in self._rows("SELECT DISTINCT line FROM sms WHERE line IS NOT NULL ORDER BY line")]

    def latest_sms_id(self) -> int:
        rows = self._rows("SELECT COALESCE(MAX(id), 0) AS n FROM sms")
        return rows[0]["n"]

    # ---- sent items ------------------------------------------------------------------------
    def add_outbox(self, kind: str, line: int, number: str, text: str, smskey: str) -> int:
        return self._run("INSERT INTO outbox(ts,kind,line,number,text,smskey,status) VALUES(?,?,?,?,?,?,?)",
                         (time.time(), kind, line, number, text, smskey, "SENT TO DEVICE")).lastrowid

    def get_outbox(self, row_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM outbox WHERE id=?", (row_id,))
        return rows[0] if rows else None

    def update_outbox(self, row_id: int, status: str, error: str) -> None:
        self._run("UPDATE outbox SET status=?, error=? WHERE id=?", (status, error, row_id))

    def list_outbox(self, limit: int = 100) -> list[dict]:
        return self._rows("SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (limit,))

    # ---- settings snapshots ----------------------------------------------------------------
    def add_snapshot(self, grp: str, form_id: str, reason: str, fields: dict[str, str]) -> int:
        return self._run("INSERT INTO snapshots(ts,grp,form_id,reason,fields) VALUES(?,?,?,?,?)",
                         (time.time(), grp, form_id, reason, json.dumps(fields))).lastrowid

    def list_snapshots(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT id,ts,grp,form_id,reason FROM snapshots ORDER BY id DESC LIMIT ?", (limit,))

    def get_snapshot(self, snap_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM snapshots WHERE id=?", (snap_id,))
        if not rows:
            return None
        rows[0]["fields"] = json.loads(rows[0]["fields"])
        return rows[0]

    # ---- AI proposals ----------------------------------------------------------------------
    def add_proposal(self, question: str, answer: str, changes: list[dict]) -> int:
        return self._run("INSERT INTO proposals(ts,question,answer,changes) VALUES(?,?,?,?)",
                         (time.time(), question, answer, json.dumps(changes))).lastrowid

    def get_proposal(self, prop_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM proposals WHERE id=?", (prop_id,))
        if not rows:
            return None
        rows[0]["changes"] = json.loads(rows[0]["changes"])
        return rows[0]

    def list_proposals(self, limit: int = 20) -> list[dict]:
        rows = self._rows("SELECT * FROM proposals ORDER BY id DESC LIMIT ?", (limit,))
        for r in rows:
            r["changes"] = json.loads(r["changes"])
        return rows

    def set_proposal_status(self, prop_id: int, status: str) -> None:
        self._run("UPDATE proposals SET status=? WHERE id=?", (status, prop_id))

    # ---- sign-ins -------------------------------------------------------------------------
    # Kept here so a restart of the console does not sign everyone out. Only a hash of each token is
    # stored: a copy of the database must not be usable as a session.
    def add_session(self, token_hash: str, expires: float) -> None:
        self._run("DELETE FROM sessions WHERE expires < ?", (time.time(),))
        self._run("INSERT OR REPLACE INTO sessions(token_hash, expires) VALUES(?,?)", (token_hash, expires))

    def session_expiry(self, token_hash: str) -> float:
        rows = self._rows("SELECT expires FROM sessions WHERE token_hash=?", (token_hash,))
        return rows[0]["expires"] if rows else 0.0

    def delete_session(self, token_hash: str) -> None:
        self._run("DELETE FROM sessions WHERE token_hash=?", (token_hash,))

    # ---- audit and raw pushes --------------------------------------------------------------
    def audit(self, action: str, detail: dict | str) -> None:
        text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        self._run("INSERT INTO audit(ts,action,detail) VALUES(?,?,?)", (time.time(), action, text))

    def list_audit(self, limit: int = 100) -> list[dict]:
        return self._rows("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))

    def add_push_raw(self, addr: str, data: str) -> None:
        self._run("INSERT INTO push_raw(ts,addr,data) VALUES(?,?,?)", (time.time(), addr, data))
        # Keep-alives arrive every few seconds per line; keep only the newest few thousand.
        self._run("DELETE FROM push_raw WHERE id < (SELECT MAX(id) FROM push_raw) - 5000")

    def list_push_raw(self, limit: int = 50) -> list[dict]:
        return self._rows("SELECT * FROM push_raw ORDER BY id DESC LIMIT ?", (limit,))
