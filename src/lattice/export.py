"""Render the library as a compact Markdown file for Claude Code."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from . import db


def default_path() -> Path:
    return db.home() / "LATTICE_CONTEXT.md"


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _paper_block(conn: sqlite3.Connection, p: sqlite3.Row) -> list[str]:
    head = f"- **[P{p['id']}] {_one_line(p['title'])}**"
    bits = []
    if p["authors"]:
        names = p["authors"].split("; ")
        bits.append(names[0] + (" et al." if len(names) > 1 else ""))
    if p["year"]:
        bits.append(str(p["year"]))
    if p["journal"]:
        bits.append(_one_line(p["journal"]))
    if p["doi"]:
        bits.append(f"doi:{p['doi']}")
    elif p["pmid"]:
        bits.append(f"pmid:{p['pmid']}")
    lines = [f"{head} ({', '.join(bits)}) `{p['state']}`" if bits else f"{head} `{p['state']}`"]
    s = conn.execute("SELECT * FROM summaries WHERE paper_id = ?", (p["id"],)).fetchone()
    if s:
        check = f"verified {s['verified_at'][:10]}" if s["verified_at"] else "UNVERIFIED"
        lines.append(
            f"  - Summary ({check}; {s['model']}, {s['created_at'][:10]}, from {_one_line(s['source'])})"
        )
        for label, key in (
            ("Claim", "claim"), ("Method", "method"),
            ("Sample", "sample"), ("Limitation", "limitation"),
        ):
            lines.append(f"    - {label}: {_one_line(s[key])}")
    for n in conn.execute("SELECT text FROM notes WHERE paper_id = ? ORDER BY id", (p["id"],)):
        lines.append(f"  - Note: {_one_line(n['text'])}")
    return lines


def render(conn: sqlite3.Connection) -> str:
    papers = db.list_papers(conn)
    questions = conn.execute("SELECT * FROM questions ORDER BY name").fetchall()
    out = [
        "# Lattice context",
        "",
        f"Generated {db.now()}. {len(papers)} paper(s), {len(questions)} research question(s).",
        "Summaries marked UNVERIFIED have not been checked against the paper.",
    ]
    shown: set[int] = set()
    for q in questions:
        out += ["", f"## Question: {_one_line(q['name'])}"]
        if q["description"]:
            out.append(_one_line(q["description"]))
        members = db.list_papers(conn, question=q["name"])
        ids = {p["id"] for p in members}
        out += ["", "### Papers"]
        if not members:
            out.append("- None yet.")
        for p in members:
            if p["id"] in shown:
                out.append(f"- **[P{p['id']}] {_one_line(p['title'])}** `{p['state']}` (details above)")
            else:
                out += _paper_block(conn, p)
                shown.add(p["id"])
        conflicts = [
            c for c in conn.execute("SELECT * FROM conflicts ORDER BY id")
            if c["paper_a"] in ids or c["paper_b"] in ids
        ]
        if conflicts:
            out += ["", "### Where papers disagree"]
            out += [f"- P{c['paper_a']} vs P{c['paper_b']}: {_one_line(c['text'])}" for c in conflicts]
        gaps = conn.execute(
            "SELECT text FROM gaps WHERE question_id = ? ORDER BY id", (q["id"],)
        ).fetchall()
        if gaps:
            out += ["", "### Open gaps"]
            out += [f"- {_one_line(g['text'])}" for g in gaps]

    loose = [p for p in papers if not db.question_names(conn, p["id"])]
    if loose:
        out += ["", "## Papers not tagged to a question", ""]
        for p in loose:
            out += _paper_block(conn, p)
        loose_ids = {p["id"] for p in loose}
        conflicts = [
            c for c in conn.execute("SELECT * FROM conflicts ORDER BY id")
            if c["paper_a"] in loose_ids and c["paper_b"] in loose_ids
        ]
        if conflicts:
            out += ["", "### Where papers disagree"]
            out += [f"- P{c['paper_a']} vs P{c['paper_b']}: {_one_line(c['text'])}" for c in conflicts]
    return "\n".join(out) + "\n"


def write(conn: sqlite3.Connection, path: Path | None = None) -> Path:
    path = path or default_path()
    if path.is_dir():
        raise db.LatticeError(f"Could not write {path}: it is a folder. Give a file name.")
    text = render(conn)
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        raise db.LatticeError(f"Could not write {path}: {exc}") from exc
    return path
