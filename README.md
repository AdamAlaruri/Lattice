# Lattice

A local command-line tool that records the research papers you read, the question each one serves,
and what each claims. It exports that record as `LATTICE_CONTEXT.md`, which a Claude Code skill
loads so Claude knows which papers you already have, where they disagree, and which gaps remain.

## Install

Needs Python 3.11+ and [uv](https://docs.astral.sh/uv/). From this folder:

```sh
uv tool install .
lattice skill install
```

The second command copies the Claude Code skill to `~/.claude/skills/lattice/`.

## Five-minute guide

```sh
# 1. Add papers. You see the fetched record and confirm before it is saved.
lattice add 10.1038/s41586-021-03819-2 -q "protein structure"   # DOI
lattice add 22745249 -q crispr                                  # PubMed ID
lattice add ~/papers/some-paper.pdf                             # PDF (DOI read from pages 1-2)
lattice add ~/papers/old.pdf --title "A paper with no DOI"      # PDF with no DOI

# 2. Organize them.
lattice question add crispr "How specific is Cas9 cleavage in vivo?"
lattice tag 2 crispr "gene therapy"
lattice status 2 read          # unread, skimming, read, key-reference
lattice note 2 "Check the off-target assay in fig. 4"

# 3. Record disagreements and gaps.
lattice conflict add 2 5 "Disagree on off-target frequency"
lattice gap add crispr "No long-term in vivo data"

# 4. Summarize, then check the summary against the paper.
lattice summarize 2                      # from the abstract
lattice summarize 2 --pdf ~/papers/x.pdf # or from your local full text
lattice verify 2                         # after you have checked it

# 5. Find things.
lattice list --question crispr --status read
lattice list --year 2012 --keyword cas9
lattice show 2
```

Then ask Claude Code something like *"What have I already read on crispr, and where do the papers
disagree?"*

## Commands

| Command | What it does |
|---|---|
| `add <doi \| pmid \| file.pdf>` | Fetch metadata from Crossref or PubMed and save after confirmation (`-y` skips the prompt) |
| `tag <id> <question>...` | Link a paper to questions (`--remove` to unlink) |
| `status <id> <state>` | Set reading status |
| `summarize <id>` | Claim, method, sample size, main limitation. Cached; `--force` regenerates |
| `verify <id>` | Mark a summary as checked (`--undo` reverses it) |
| `note <id> <text>` | Attach your own note |
| `list` | Filter by `--question`, `--status`, `--year`, `--keyword` |
| `show <id>` | Everything recorded about one paper |
| `remove <id>` | Delete a paper record (asks first) |
| `question add \| list \| remove` | Manage research questions |
| `conflict add \| list \| remove` | Record where two papers disagree |
| `gap add \| list \| remove` | Record what a question still lacks |
| `export` | Rewrite `LATTICE_CONTEXT.md` (`-o PATH` to write it elsewhere) |
| `skill install` | Install the Claude Code skill |

`~/.lattice/LATTICE_CONTEXT.md` is refreshed automatically after every command that changes the library.

## Loading it at every session start (optional)

The skill loads the context when you ask a research question. If you want it in *every* Claude Code
session, add this line to the `CLAUDE.md` of your research project:

```
@~/.lattice/LATTICE_CONTEXT.md
```

## Summaries

`summarize` is the only command that calls the Anthropic API, and only when you run it. It needs
`ANTHROPIC_API_KEY` set, or a sign-in from `ant auth login`; API usage is billed to that account.
The default model is `claude-opus-5-5`; override it with `--model` or `LATTICE_MODEL`.

Every summary is stored with its model, date and source, and is marked **UNVERIFIED** until you run
`lattice verify`. The proposal's plan is to hand-check the first 10: summarize a paper, compare
`lattice show <id>` with the paper (claim and sample size especially), then verify it.

## Privacy

- The library is one SQLite file at `~/.lattice/lattice.db`. Set `LATTICE_HOME` to move it.
- PDFs are never copied or stored. Only a SHA-256 hash is kept, and hashes are left out of exports.
- Network traffic: DOIs and PMIDs go to Crossref and PubMed. `summarize` sends the title and abstract
  to the Anthropic API, or the PDF's extracted text if (and only if) you pass `--pdf`.

## Development

```sh
uv sync
uv run pytest
```

Tests run offline; Crossref, PubMed and the Anthropic API are mocked.
