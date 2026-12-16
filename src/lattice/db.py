"""SQLite storage. Only metadata, hashes, summaries and notes are kept; never PDFs."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

STATES = ("unread", "skimming", "read", "key-reference")

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    doi      TEXT UNIQUE,
    pmid     TEXT UNIQUE,
    title    TEXT NOT NULL,
    authors  TEXT NOT NULL DEFAULT '',
    year     INTEGER,
    journal  TEXT NOT NULL DEFAULT '',
    pdf_hash TEXT UNIQUE,
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT UNIQUE NOT NULL COLLATE NOCASE,
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS paper_questions (
    paper_id    INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    PRIMARY KEY (paper_id, question_id)
);
CREATE TABLE IF NOT EXISTS status (
    paper_id   INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
    state      TEXT NOT NULL CHECK (state IN ('unread','skimming','read','key-reference')),
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS summaries (
    paper_id    INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
    claim       TEXT NOT NULL,
    method      TEXT NOT NULL,
    sample      TEXT NOT NULL,
    limitation  TEXT NOT NULL,
    model       TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    source      TEXT NOT NULL,
    verified_at TEXT
);
CREATE TABLE IF NOT EXISTS notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id   INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS conflicts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_a    INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    paper_b    INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK (paper_a <> paper_b)
);
CREATE TABLE IF NOT EXISTS gaps (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES questions(id) ON DELETE CASCADE,
    text        TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
"""


class LatticeError(Exception):
    """An error with a message meant to be shown to the user as-is."""


def home() -> Path:
    return Path(os.environ.get("LATTICE_HOME") or Path.home() / ".lattice")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect() -> Iterator[sqlite3.Connection]:
    home().mkdir(parents=True, exist_ok=True)
    path = home() / "lattice.db"
    conn = None
    try:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        with conn:
            yield conn
    except sqlite3.DatabaseError as exc:
        raise LatticeError(f"Problem with the database at {path}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()


def get_paper(conn: sqlite3.Connection, paper_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT p.*, s.state FROM papers p JOIN status s ON s.paper_id = p.id WHERE p.id = ?",
        (paper_id,),
    ).fetchone()
    if row is None:
        raise LatticeError(f"No paper with id {paper_id}. Run `lattice list` to see ids.")
    return row


def find_duplicate(conn: sqlite3.Connection, **keys: Any) -> int | None:
    for column in ("doi", "pmid", "pdf_hash"):
        value = keys.get(column)
        if value:
            row = conn.execute(f"SELECT id FROM papers WHERE {column} = ?", (value,)).fetchone()
            if row:
                return row["id"]
    return None


def fill_missing(conn: sqlite3.Connection, paper_id: int, record: dict[str, Any]) -> list[str]:
    """Add identifiers the stored paper lacks, skipping any that belong to another paper."""
    paper = get_paper(conn, paper_id)
    filled = []
    for column in ("doi", "pmid", "pdf_hash"):
        value = record.get(column)
        if value and not paper[column] and find_duplicate(conn, **{column: value}) is None:
            conn.execute(f"UPDATE papers SET {column} = ? WHERE id = ?", (value, paper_id))
            filled.append(column)
    return filled


def insert_paper(conn: sqlite3.Connection, record: dict[str, Any], state: str = "unread") -> int:
    cur = conn.execute(
        "INSERT INTO papers (doi, pmid, title, authors, year, journal, pdf_hash, added_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (
            record.get("doi") or None,
            record.get("pmid") or None,
            record["title"],
            record.get("authors") or "",
            record.get("year"),
            record.get("journal") or "",
            record.get("pdf_hash") or None,
            now(),
        ),
    )
    paper_id = cur.lastrowid
    conn.execute("INSERT INTO status VALUES (?,?,?)", (paper_id, state, now()))
    return paper_id


def set_status(conn: sqlite3.Connection, paper_id: int, state: str) -> None:
    get_paper(conn, paper_id)
    if state not in STATES:
        raise LatticeError(f"Status must be one of: {', '.join(STATES)}")
    conn.execute(
        "UPDATE status SET state = ?, updated_at = ? WHERE paper_id = ?", (state, now(), paper_id)
    )


def ensure_question(conn: sqlite3.Connection, name: str, description: str | None = None) -> int:
    name = name.strip()
    if not name:
        raise LatticeError("A question name cannot be empty.")
    conn.execute("INSERT OR IGNORE INTO questions (name) VALUES (?)", (name,))
    if description is not None:
        conn.execute("UPDATE questions SET description = ? WHERE name = ?", (description, name))
    return conn.execute("SELECT id FROM questions WHERE name = ?", (name,)).fetchone()["id"]


def question_id(conn: sqlite3.Connection, name: str) -> int:
    row = conn.execute("SELECT id FROM questions WHERE name = ?", (name.strip(),)).fetchone()
    if row is None:
        raise LatticeError(f"No question named '{name}'. Run `lattice question list`.")
    return row["id"]


def question_names(conn: sqlite3.Connection, paper_id: int) -> list[str]:
    rows = conn.execute(
        "SELECT q.name FROM questions q JOIN paper_questions pq ON pq.question_id = q.id "
        "WHERE pq.paper_id = ? ORDER BY q.name",
        (paper_id,),
    )
    return [r["name"] for r in rows]


def list_papers(
    conn: sqlite3.Connection,
    question: str | None = None,
    state: str | None = None,
    year: int | None = None,
    keyword: str | None = None,
) -> list[sqlite3.Row]:
    where: list[str] = []
    args: list[Any] = []
    if question:
        where.append("p.id IN (SELECT paper_id FROM paper_questions WHERE question_id = ?)")
        args.append(question_id(conn, question))
    if state:
        if state not in STATES:
            raise LatticeError(f"Status must be one of: {', '.join(STATES)}")
        where.append("s.state = ?")
        args.append(state)
    if year is not None:
        where.append("p.year = ?")
        args.append(year)
    if keyword:
        escaped = keyword.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        where.append(
            "(p.title LIKE ? ESCAPE '\\' OR p.authors LIKE ? ESCAPE '\\' "
            "OR p.journal LIKE ? ESCAPE '\\' "
            "OR p.id IN (SELECT paper_id FROM notes WHERE text LIKE ? ESCAPE '\\') "
            "OR p.id IN (SELECT paper_id FROM summaries WHERE "
            "claim || ' ' || method || ' ' || sample || ' ' || limitation LIKE ? ESCAPE '\\'))"
        )
        args += [like] * 5
    sql = "SELECT p.*, s.state FROM papers p JOIN status s ON s.paper_id = p.id"
    if where:
        sql += " WHERE " + " AND ".join(where)
    return conn.execute(sql + " ORDER BY p.id", args).fetchall()
