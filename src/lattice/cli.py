"""The `lattice` command-line interface."""

from __future__ import annotations

import functools
import shutil
import sys
from importlib import resources
from pathlib import Path
from typing import Annotated, Callable, Optional

import typer

from . import db, export as exporter, metadata, summarizer

for _stream in (sys.stdout, sys.stderr):  # paper titles are often not cp1252-safe
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

app = typer.Typer(
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,
    help="A local memory of the research papers you read.",
)
question_app = typer.Typer(no_args_is_help=True, help="Manage research questions.")
conflict_app = typer.Typer(no_args_is_help=True, help="Record where two papers disagree.")
gap_app = typer.Typer(no_args_is_help=True, help="Record what a question still lacks.")
skill_app = typer.Typer(no_args_is_help=True, help="Manage the Claude Code skill.")
app.add_typer(question_app, name="question")
app.add_typer(conflict_app, name="conflict")
app.add_typer(gap_app, name="gap")
app.add_typer(skill_app, name="skill")


def command(group: typer.Typer, name: str, refresh: bool = False) -> Callable:
    """Register a command with friendly errors; optionally refresh the context file after."""

    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                fn(*args, **kwargs)
            except db.LatticeError as exc:
                typer.secho(f"Error: {exc}", fg="red", err=True)
                raise typer.Exit(1)
            if refresh:  # the change is already saved, so a failure here is only a warning
                try:
                    with db.connect() as conn:
                        exporter.write(conn)
                except db.LatticeError as exc:
                    typer.secho(
                        f"Warning: saved, but could not refresh the context file ({exc}). "
                        "Run `lattice export` to retry.", fg="yellow", err=True,
                    )

        return group.command(name)(wrapper)

    return decorate


@command(app, "add", refresh=True)
def add(
    identifier: Annotated[str, typer.Argument(help="A DOI, a PubMed ID, or a path to a PDF.")],
    question: Annotated[Optional[list[str]], typer.Option("--question", "-q", help="Tag to a question (repeatable).")] = None,
    doi: Annotated[Optional[str], typer.Option(help="DOI to use for a PDF, instead of detecting one.")] = None,
    title: Annotated[Optional[str], typer.Option(help="Title for a PDF that has no DOI (skips lookup).")] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Save without asking for confirmation.")] = False,
):
    """Look up a paper, show the record, and save it once confirmed."""
    kind, value = metadata.classify(identifier)
    pdf_hash = None
    with metadata.make_client() as client:
        if kind == "pdf":
            path = Path(value)
            pdf_hash = metadata.hash_file(path)
            found = metadata.normalize_doi(doi) if doi else (None if title else metadata.doi_from_pdf(path))
            if found:
                record = metadata.fetch_crossref(found, client)
            elif title:
                record = {"title": title}
            else:
                raise db.LatticeError(
                    "No DOI found in the first two pages. Pass --doi DOI, or --title TITLE to add it manually."
                )
        elif kind == "doi":
            record = metadata.fetch_crossref(value, client)
        else:
            record = metadata.fetch_pubmed(value, client)
    record["pdf_hash"] = pdf_hash

    with db.connect() as conn:
        existing = db.find_duplicate(
            conn, doi=record.get("doi"), pmid=record.get("pmid"), pdf_hash=pdf_hash
        )
    if existing:
        typer.echo(f"Already in your library as P{existing}.")
        with db.connect() as conn:
            filled = db.fill_missing(conn, existing, record)
        if filled:
            labels = {"doi": "DOI", "pmid": "PMID", "pdf_hash": "PDF hash"}
            typer.echo(f"Added to P{existing}: {', '.join(labels[f] for f in filled)}")
        if question:
            with db.connect() as conn:
                for name in question:
                    conn.execute(
                        "INSERT OR IGNORE INTO paper_questions VALUES (?,?)",
                        (existing, db.ensure_question(conn, name)),
                    )
            typer.echo(f"Tagged P{existing}: {', '.join(question)}")
        return

    typer.echo(f"  Title:   {record['title']}")
    typer.echo(f"  Authors: {record.get('authors') or '-'}")
    typer.echo(f"  Year:    {record.get('year') or '-'}")
    typer.echo(f"  Journal: {record.get('journal') or '-'}")
    typer.echo(f"  DOI:     {record.get('doi') or '-'}")
    typer.echo(f"  PMID:    {record.get('pmid') or '-'}")
    if not yes and not typer.confirm("Save this paper?", default=True):
        typer.echo("Not saved.")
        return

    with db.connect() as conn:
        paper_id = db.insert_paper(conn, record)
        for name in question or []:
            conn.execute(
                "INSERT OR IGNORE INTO paper_questions VALUES (?,?)",
                (paper_id, db.ensure_question(conn, name)),
            )
    typer.secho(f"Added P{paper_id}.", fg="green")


@command(app, "tag", refresh=True)
def tag(
    paper_id: int,
    questions: Annotated[list[str], typer.Argument(help="One or more question names.")],
    remove: Annotated[bool, typer.Option("--remove", help="Remove these tags instead.")] = False,
):
    """Link a paper to one or more research questions."""
    with db.connect() as conn:
        db.get_paper(conn, paper_id)
        for name in questions:
            if remove:
                conn.execute(
                    "DELETE FROM paper_questions WHERE paper_id = ? AND question_id = ?",
                    (paper_id, db.question_id(conn, name)),
                )
            else:
                conn.execute(
                    "INSERT OR IGNORE INTO paper_questions VALUES (?,?)",
                    (paper_id, db.ensure_question(conn, name)),
                )
        names = db.question_names(conn, paper_id)
    typer.echo(f"P{paper_id} questions: {', '.join(names) or '(none)'}")


@command(app, "status", refresh=True)
def status(
    paper_id: int,
    state: Annotated[str, typer.Argument(help="unread, skimming, read, or key-reference")],
):
    """Set a paper's reading status."""
    with db.connect() as conn:
        db.set_status(conn, paper_id, state)
    typer.echo(f"P{paper_id} is now {state}.")


@command(app, "list")
def list_(
    question: Annotated[Optional[str], typer.Option("--question", "-q")] = None,
    status: Annotated[Optional[str], typer.Option("--status", "-s")] = None,
    year: Annotated[Optional[int], typer.Option("--year", "-y")] = None,
    keyword: Annotated[Optional[str], typer.Option("--keyword", "-k", help="Matches title, authors, journal, notes and summaries.")] = None,
):
    """List and search the library."""
    with db.connect() as conn:
        rows = db.list_papers(conn, question, status, year, keyword)
        if not rows:
            typer.echo("No matching papers.")
        for p in rows:
            tags = ", ".join(db.question_names(conn, p["id"]))
            line = f"P{p['id']:<4} {p['state']:<13} {p['year'] or '----'}  {p['title']}"
            typer.echo(line + (f"  [{tags}]" if tags else ""))


@command(app, "show")
def show(paper_id: int):
    """Show everything recorded about one paper."""
    with db.connect() as conn:
        p = db.get_paper(conn, paper_id)
        typer.echo(f"P{p['id']}  {p['title']}")
        for label, val in (
            ("Authors", p["authors"]), ("Year", p["year"]), ("Journal", p["journal"]),
            ("DOI", p["doi"]), ("PMID", p["pmid"]), ("PDF sha256", p["pdf_hash"]),
            ("Status", p["state"]), ("Questions", ", ".join(db.question_names(conn, paper_id))),
        ):
            typer.echo(f"  {label + ':':<12}{val or '-'}")
        s = conn.execute("SELECT * FROM summaries WHERE paper_id = ?", (paper_id,)).fetchone()
        if s:
            _print_summary(s)
        for n in conn.execute("SELECT * FROM notes WHERE paper_id = ? ORDER BY id", (paper_id,)):
            typer.echo(f"  Note ({n['created_at'][:10]}): {n['text']}")


def _print_summary(s) -> None:
    check = f"verified {s['verified_at'][:10]}" if s["verified_at"] else "UNVERIFIED"
    typer.echo(f"  Summary [{check}] {s['model']}, {s['created_at'][:10]}, from {s['source']}")
    for field in summarizer.FIELDS:
        typer.echo(f"    {field.capitalize() + ':':<12}{s[field]}")


@command(app, "summarize", refresh=True)
def summarize(
    paper_id: int,
    pdf: Annotated[Optional[Path], typer.Option(help="Summarize from the full text of your local PDF (its text is sent to the Anthropic API).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Regenerate even if a summary is cached.")] = False,
    model: Annotated[Optional[str], typer.Option(help="Model ID to use.")] = None,
):
    """Generate a structured summary. Cached: the API is called once per paper."""
    with db.connect() as conn:
        p = db.get_paper(conn, paper_id)
        cached = conn.execute("SELECT * FROM summaries WHERE paper_id = ?", (paper_id,)).fetchone()
    if cached and not force and (pdf is None or cached["source"] == "full text"):
        typer.echo("Using the cached summary (pass --force to regenerate).")
        _print_summary(cached)
        return

    if pdf:
        if not pdf.is_file():
            raise db.LatticeError(f"File not found: {pdf}")
        if p["pdf_hash"] and metadata.hash_file(pdf) != p["pdf_hash"]:
            raise db.LatticeError(f"That file is not the PDF recorded for P{paper_id} (hash mismatch).")
        text = metadata.read_pdf_text(pdf).strip()
        if not text:
            raise db.LatticeError("That PDF has no extractable text (it may be a scan).")
        source = "full text"
    else:
        with metadata.make_client() as client:
            text, source = metadata.abstract_for(p["doi"], p["pmid"], client)

    result = summarizer.summarize(p["title"], text, source, model=model)
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO summaries VALUES (?,?,?,?,?,?,?,?,NULL)",
            (paper_id, result["claim"], result["method"], result["sample"],
             result["limitation"], result["model"], db.now(), source),
        )
        saved = conn.execute("SELECT * FROM summaries WHERE paper_id = ?", (paper_id,)).fetchone()
    _print_summary(saved)


@command(app, "verify", refresh=True)
def verify(
    paper_id: int,
    undo: Annotated[bool, typer.Option("--undo", help="Mark the summary unverified again.")] = False,
):
    """Mark a summary as checked against the paper."""
    with db.connect() as conn:
        cur = conn.execute(
            "UPDATE summaries SET verified_at = ? WHERE paper_id = ?",
            (None if undo else db.now(), paper_id),
        )
        if cur.rowcount == 0:
            raise db.LatticeError(f"P{paper_id} has no summary. Run `lattice summarize {paper_id}` first.")
    typer.echo(f"P{paper_id} summary marked {'unverified' if undo else 'verified'}.")


@command(app, "note", refresh=True)
def note(paper_id: int, text: str):
    """Attach your own note to a paper."""
    with db.connect() as conn:
        db.get_paper(conn, paper_id)
        conn.execute(
            "INSERT INTO notes (paper_id, text, created_at) VALUES (?,?,?)", (paper_id, text, db.now())
        )
    typer.echo(f"Note added to P{paper_id}.")


@command(app, "remove", refresh=True)
def remove(
    paper_id: int,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
):
    """Delete a paper record with its tags, summary, notes and conflicts."""
    with db.connect() as conn:
        p = db.get_paper(conn, paper_id)
    if not yes and not typer.confirm(f"Delete P{paper_id} '{p['title']}' and everything attached to it?"):
        typer.echo("Nothing deleted.")
        return
    with db.connect() as conn:
        conn.execute("DELETE FROM papers WHERE id = ?", (paper_id,))
    typer.echo(f"Deleted P{paper_id}.")


@command(app, "export")
def export_(
    output: Annotated[Optional[Path], typer.Option("--output", "-o", help="Write here instead of ~/.lattice/.")] = None,
):
    """Write LATTICE_CONTEXT.md for Claude Code to read."""
    with db.connect() as conn:
        typer.echo(f"Wrote {exporter.write(conn, output)}")


@command(question_app, "add", refresh=True)
def question_add(name: str, description: Annotated[str, typer.Argument()] = ""):
    """Create a question, or update its description."""
    with db.connect() as conn:
        db.ensure_question(conn, name, description or None)
    typer.echo(f"Question '{name}' saved.")


@command(question_app, "list")
def question_list():
    """List research questions with paper counts."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT q.name, q.description, COUNT(pq.paper_id) AS n FROM questions q "
            "LEFT JOIN paper_questions pq ON pq.question_id = q.id GROUP BY q.id ORDER BY q.name"
        ).fetchall()
    if not rows:
        typer.echo("No questions yet.")
    for r in rows:
        typer.echo(f"{r['name']} ({r['n']})" + (f"  {r['description']}" if r["description"] else ""))


@command(question_app, "remove", refresh=True)
def question_remove(name: str, yes: Annotated[bool, typer.Option("--yes", "-y")] = False):
    """Delete a question and its gaps. Papers are kept."""
    with db.connect() as conn:
        qid = db.question_id(conn, name)
    if not yes and not typer.confirm(f"Delete question '{name}' and its gaps?"):
        typer.echo("Nothing deleted.")
        return
    with db.connect() as conn:
        conn.execute("DELETE FROM questions WHERE id = ?", (qid,))
    typer.echo(f"Deleted question '{name}'.")


@command(conflict_app, "add", refresh=True)
def conflict_add(paper_a: int, paper_b: int, text: str):
    """Record that two papers disagree."""
    if paper_a == paper_b:
        raise db.LatticeError("A conflict needs two different papers.")
    with db.connect() as conn:
        db.get_paper(conn, paper_a)
        db.get_paper(conn, paper_b)
        cur = conn.execute(
            "INSERT INTO conflicts (paper_a, paper_b, text, created_at) VALUES (?,?,?,?)",
            (paper_a, paper_b, text, db.now()),
        )
    typer.echo(f"Conflict {cur.lastrowid} recorded.")


@command(conflict_app, "list")
def conflict_list():
    """List recorded disagreements."""
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM conflicts ORDER BY id").fetchall()
    if not rows:
        typer.echo("No conflicts recorded.")
    for c in rows:
        typer.echo(f"{c['id']}. P{c['paper_a']} vs P{c['paper_b']}: {c['text']}")


@command(conflict_app, "remove", refresh=True)
def conflict_remove(conflict_id: int):
    """Remove a disagreement, e.g. once resolved."""
    with db.connect() as conn:
        if conn.execute("DELETE FROM conflicts WHERE id = ?", (conflict_id,)).rowcount == 0:
            raise db.LatticeError(f"No conflict with id {conflict_id}.")
    typer.echo(f"Removed conflict {conflict_id}.")


@command(gap_app, "add", refresh=True)
def gap_add(question: str, text: str):
    """Record something a question still lacks."""
    with db.connect() as conn:
        cur = conn.execute(
            "INSERT INTO gaps (question_id, text, created_at) VALUES (?,?,?)",
            (db.question_id(conn, question), text, db.now()),
        )
    typer.echo(f"Gap {cur.lastrowid} recorded.")


@command(gap_app, "list")
def gap_list():
    """List open gaps."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT g.id, g.text, q.name FROM gaps g JOIN questions q ON q.id = g.question_id ORDER BY g.id"
        ).fetchall()
    if not rows:
        typer.echo("No gaps recorded.")
    for g in rows:
        typer.echo(f"{g['id']}. [{g['name']}] {g['text']}")


@command(gap_app, "remove", refresh=True)
def gap_remove(gap_id: int):
    """Remove a gap, e.g. once filled."""
    with db.connect() as conn:
        if conn.execute("DELETE FROM gaps WHERE id = ?", (gap_id,)).rowcount == 0:
            raise db.LatticeError(f"No gap with id {gap_id}.")
    typer.echo(f"Removed gap {gap_id}.")


@command(skill_app, "install")
def skill_install(
    target: Annotated[Optional[Path], typer.Option(help="Skills directory (default ~/.claude/skills).")] = None,
    force: Annotated[bool, typer.Option("--force", help="Overwrite an existing lattice skill.")] = False,
):
    """Copy the Claude Code skill into ~/.claude/skills/lattice/."""
    dest = (target or Path.home() / ".claude" / "skills") / "lattice" / "SKILL.md"
    if dest.exists() and not force:
        raise db.LatticeError(f"{dest} already exists. Pass --force to overwrite it.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with resources.as_file(resources.files("lattice") / "skill" / "SKILL.md") as src:
        shutil.copyfile(src, dest)
    typer.echo(f"Installed {dest}")


if __name__ == "__main__":
    app()
