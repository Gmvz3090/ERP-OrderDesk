from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path

from .intake import MASTER, MAX_LINES, UPDATE, Mail, assess, line, verify_fields


class Conflict(ValueError):
    pass


SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    fingerprint TEXT NOT NULL UNIQUE,
    mail TEXT NOT NULL,
    customer TEXT REFERENCES customers(id),
    po TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('review','draft','duplicate','closed')),
    assessment TEXT NOT NULL,
    draft_id INTEGER REFERENCES erp_drafts(id),
    created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS erp_drafts (
    id INTEGER PRIMARY KEY,
    customer TEXT NOT NULL REFERENCES customers(id),
    po TEXT NOT NULL,
    source_id INTEGER NOT NULL UNIQUE REFERENCES messages(id),
    lines TEXT NOT NULL,
    UNIQUE (customer, po)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    message_id INTEGER NOT NULL REFERENCES messages(id),
    kind TEXT NOT NULL,
    detail TEXT NOT NULL,
    created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
"""


def stamp(draft_id: int) -> str:
    return f"SO-D{draft_id:04d}"


class SQLiteERP:
    def find(self, db: sqlite3.Connection, customer: str, po: str):
        return db.execute(
            "SELECT id, source_id, lines FROM erp_drafts WHERE customer=? AND po=?",
            (customer, po),
        ).fetchone()

    def create(self, db: sqlite3.Connection, customer: str, po: str, message_id: int, items: list[dict]):
        items = [{field: item[field] for field in ("sku", "qty", "unit")} for item in items]
        cursor = db.execute(
            "INSERT INTO erp_drafts(customer,po,source_id,lines) VALUES(?,?,?,?)",
            (customer, po, message_id, json.dumps(items)),
        )
        return cursor.lastrowid


class Desk:
    def __init__(self, path: Path, extractor=None):
        self.path = path
        self.extractor = extractor
        self.erp = SQLiteERP()
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=10)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(SCHEMA)
            db.executemany("INSERT OR IGNORE INTO customers VALUES(?)",
                           [(customer["id"],) for customer in MASTER["customers"].values()])
            db.commit()

    @contextmanager
    def connection(self, write=False):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def ingest(self, mail: Mail) -> tuple[dict, bool]:
        data = json.dumps(asdict(mail), ensure_ascii=False)
        fingerprint = hashlib.sha256(data.encode()).hexdigest()
        with self.connection() as db:
            match = db.execute("SELECT id FROM messages WHERE fingerprint=?", (fingerprint,)).fetchone()
            if match:
                return self.detail(db, match["id"]), True
        assessment = assess(mail, self.extractor)
        customer = assessment["customer"]["id"] if assessment["customer"] else None
        po, items = assessment["po"], assessment["lines"]
        with self.connection(write=True) as db:
            match = db.execute("SELECT id FROM messages WHERE fingerprint=?", (fingerprint,)).fetchone()
            if match:
                return self.detail(db, match["id"]), True
            cursor = db.execute(
                "INSERT INTO messages(fingerprint,mail,customer,po,status,assessment) VALUES(?,?,?,?,?,?)",
                (fingerprint, data, customer, po, "review", json.dumps(assessment)),
            )
            message_id = cursor.lastrowid
            self.event(db, message_id, "Mail received", mail.sender)
            route = {"template": "Order template matched", "llm": "Model extraction", "manual": "Manual route"}
            self.event(db, message_id, route[assessment["route"]],
                       f"{len(items)} proposed line(s), PO {po or 'unresolved'}")
            if assessment["auto"]:
                self.write_draft(db, message_id, customer, po, items)
            else:
                self.event(db, message_id, "Review requested", " ".join(assessment["reasons"]))
            return self.detail(db, message_id), False

    def write_draft(self, db, message_id, customer, po, items):
        existing = self.erp.find(db, customer, po)
        if existing:
            key = stamp(existing["id"])
            db.execute("UPDATE messages SET status='duplicate',po=?,draft_id=? WHERE id=?",
                       (po, existing["id"], message_id))
            self.event(db, message_id, "Duplicate PO blocked", f"{key} already exists. The existing draft was preserved.")
        else:
            draft_id = self.erp.create(db, customer, po, message_id, items)
            db.execute("UPDATE messages SET status='draft',po=?,draft_id=? WHERE id=?",
                       (po, draft_id, message_id))
            self.event(db, message_id, "ERP draft created", stamp(draft_id))

    def event(self, db, message_id, kind, detail):
        db.execute("INSERT INTO events(message_id,kind,detail) VALUES(?,?,?)",
                   (message_id, kind, detail))

    def resolve(self, message_id: int, decision: dict) -> dict:
        if not isinstance(decision, dict) or decision.get("action") not in ("approve", "close"):
            raise ValueError("Choose approve or close.")
        note = decision.get("note")
        if not isinstance(note, str) or not 1 <= len(note.strip()) <= 500:
            raise ValueError("Add a short review note, up to 500 characters.")
        with self.connection(write=True) as db:
            record = self.detail(db, message_id)
            if record["status"] != "review":
                raise Conflict("This message has already been resolved. Refresh the inbox.")
            if decision["action"] == "close":
                db.execute("UPDATE messages SET status='closed' WHERE id=?", (message_id,))
                self.event(db, message_id, "Review closed", note.strip())
            else:
                if not record["can_approve"]:
                    raise Conflict("This message requires handling outside the new-order workflow.")
                candidate = decision.get("po")
                raw = decision.get("lines")
                if not isinstance(candidate, str) or len(candidate) > 40 or not isinstance(raw, list) or len(raw) > MAX_LINES:
                    raise ValueError("Enter a PO and up to 30 line items.")
                items = []
                for item in raw:
                    if (not isinstance(item, dict) or not isinstance(item.get("sku"), str)
                            or not isinstance(item.get("unit"), str)
                            or max(len(item["sku"]), len(item["unit"])) > 60):
                        raise ValueError("Each row requires a SKU, quantity and unit.")
                    items.append(line(item["sku"], item.get("qty"), item["unit"]))
                po = candidate.upper().strip()
                issues = verify_fields(po, items)
                if issues:
                    raise ValueError(" ".join(issues))
                self.event(db, message_id, "Operator approved", note.strip())
                self.write_draft(db, message_id, record["customer"]["id"], po, items)
            return self.detail(db, message_id)

    def get(self, message_id: int) -> dict:
        with self.connection() as db:
            return self.detail(db, message_id)

    def detail(self, db, message_id):
        row = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
        if row is None:
            raise KeyError(message_id)
        details = self.summary(row)
        mail = json.loads(row["mail"])
        draft = db.execute("SELECT * FROM erp_drafts WHERE id=?", (row["draft_id"],)).fetchone()
        return {
            **details, "mail": mail, "assessment": json.loads(row["assessment"]),
            "can_approve": bool(row["customer"] and not UPDATE.search(mail["subject"])
                                and not UPDATE.search(mail["body"])),
            "draft": {"id": stamp(draft["id"]), "source_id": draft["source_id"],
                      "lines": json.loads(draft["lines"])} if draft else None,
            "events": [dict(event) for event in db.execute(
                "SELECT kind,detail,created FROM events WHERE message_id=? ORDER BY seq", (message_id,))],
        }

    def summary(self, row):
        mail = json.loads(row["mail"])
        assessment = json.loads(row["assessment"])
        return {
            "id": row["id"], "subject": mail["subject"], "sender": mail["sender"],
            "customer": assessment["customer"], "po": row["po"], "status": row["status"],
            "route": assessment["route"], "created": row["created"],
            "draft_ref": stamp(row["draft_id"]) if row["draft_id"] else None,
        }

    def overview(self):
        with self.connection() as db:
            return {
                "messages": [self.summary(row) for row in db.execute(
                    "SELECT * FROM messages ORDER BY id DESC LIMIT 200")],
                "counts": {row["status"]: row["n"] for row in db.execute(
                    "SELECT status, COUNT(*) AS n FROM messages GROUP BY status")},
                "erp_drafts": db.execute("SELECT COUNT(*) FROM erp_drafts").fetchone()[0],
                "catalog": MASTER["catalog"],
                "model": self.extractor.model if self.extractor else None,
            }

    def export_drafts(self):
        with self.connection() as db:
            return [{"draft": stamp(row["id"]), "customer": row["customer"], "po": row["po"],
                     "source_id": row["source_id"], "lines": json.loads(row["lines"])}
                    for row in db.execute("SELECT * FROM erp_drafts ORDER BY id")]
