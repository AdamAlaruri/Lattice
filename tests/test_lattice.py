import json

import anthropic
import httpx
import pytest
from typer.testing import CliRunner

from lattice import db, export, metadata, summarizer
from lattice.cli import app

CROSSREF_JSON = {
    "message": {
        "DOI": "10.1038/S41586-021-03819-2",
        "title": ["Highly accurate protein structure prediction with AlphaFold"],
        "author": [{"given": "John", "family": "Jumper"}, {"given": "Richard", "family": "Evans"}],
        "published-print": {"date-parts": [[2021, 8, 26]]},
        "container-title": ["Nature"],
        "abstract": "<jats:p>Proteins are essential to life.</jats:p>",
    }
}

PUBMED_XML = b"""<?xml version="1.0"?>
<PubmedArticleSet><PubmedArticle>
  <MedlineCitation><Article>
    <Journal><Title>Science</Title><JournalIssue><PubDate><MedlineDate>2012 Aug</MedlineDate></PubDate></JournalIssue></Journal>
    <ArticleTitle>A programmable <i>dual-RNA</i> endonuclease.</ArticleTitle>
    <Abstract>
      <AbstractText Label="METHODS">In vitro assays.</AbstractText>
      <AbstractText Label="RESULTS">Cas9 cuts DNA.</AbstractText>
    </Abstract>
    <AuthorList><Author><LastName>Jinek</LastName><ForeName>Martin</ForeName></Author></AuthorList>
  </Article></MedlineCitation>
  <PubmedData>
    <ArticleIdList><ArticleId IdType="doi">10.1126/science.1225829</ArticleId></ArticleIdList>
    <ReferenceList><Reference><ArticleIdList><ArticleId IdType="doi">10.9999/wrong</ArticleId></ArticleIdList></Reference></ReferenceList>
  </PubmedData>
</PubmedArticle></PubmedArticleSet>"""


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "api.crossref.org":
        if "missing" in request.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json=CROSSREF_JSON)
    if "esearch" in request.url.path:
        return httpx.Response(200, json={"esearchresult": {"idlist": []}})
    return httpx.Response(200, content=PUBMED_XML)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("LATTICE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(
        metadata, "make_client", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    return tmp_path


def run(*args, ok=True, input=None):
    result = CliRunner().invoke(app, list(args), input=input)
    assert result.exit_code == (0 if ok else 1), result.output
    return result.output


def seed(title="Paper one", **kw):
    with db.connect() as conn:
        return db.insert_paper(conn, {"title": title, **kw})


# --- metadata


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("10.1038/s41586-021-03819-2", ("doi", "10.1038/s41586-021-03819-2")),
        ("https://doi.org/10.1038/S41586-021-03819-2", ("doi", "10.1038/s41586-021-03819-2")),
        ("doi:10.1126/science.1225829", ("doi", "10.1126/science.1225829")),
        ("22745249", ("pmid", "22745249")),
        ("PMID: 22745249", ("pmid", "22745249")),
        ("https://pubmed.ncbi.nlm.nih.gov/22745249/", ("pmid", "22745249")),
    ],
)
def test_classify(raw, expected):
    assert metadata.classify(raw) == expected


def test_classify_rejects_garbage():
    with pytest.raises(db.LatticeError):
        metadata.classify("not a paper")


def test_crossref():
    record = metadata.fetch_crossref("10.1038/s41586-021-03819-2", metadata.make_client())
    assert record["authors"] == "John Jumper; Richard Evans"
    assert record["year"] == 2021
    assert record["journal"] == "Nature"
    assert record["abstract"] == "Proteins are essential to life."


def test_pubmed_takes_own_doi_not_a_references():
    record = metadata.fetch_pubmed("22745249", metadata.make_client())
    assert record["doi"] == "10.1126/science.1225829"
    assert record["title"] == "A programmable dual-RNA endonuclease."
    assert record["year"] == 2012
    assert record["abstract"] == "METHODS: In vitro assays. RESULTS: Cas9 cuts DNA."


def test_abstract_falls_back_to_crossref():
    text, source = metadata.abstract_for("10.1038/x", None, metadata.make_client())
    assert source == "Crossref abstract"


def test_network_failure_is_friendly():
    def boom(request):
        raise httpx.ConnectTimeout("slow", request=request)

    with pytest.raises(db.LatticeError, match="Could not reach Crossref"):
        metadata.fetch_crossref("10.1/x", httpx.Client(transport=httpx.MockTransport(boom)))


# --- add


def test_add_by_doi_and_duplicate():
    assert "Added P1" in run("add", "10.1038/s41586-021-03819-2", "--yes", "-q", "folding")
    assert "Already in your library as P1" in run("add", "10.1038/s41586-021-03819-2", "--yes")


def test_add_by_pmid():
    assert "Added P1" in run("add", "22745249", "--yes")


def test_add_declined_saves_nothing():
    assert "Not saved" in run("add", "22745249", input="n\n")
    with db.connect() as conn:
        assert db.list_papers(conn) == []


def test_add_not_found():
    assert "no record" in run("add", "10.1234/missing", "--yes", ok=False)


def test_add_pdf_detects_doi_and_stores_only_hash(isolated, monkeypatch):
    pdf = isolated / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 SECRET-BODY")
    monkeypatch.setattr(
        metadata, "read_pdf_text", lambda p, max_pages=None: "see https://doi.org/10.1038/s41586-021-03819-2."
    )
    run("add", str(pdf), "--yes")
    with db.connect() as conn:
        assert db.get_paper(conn, 1)["pdf_hash"] == metadata.hash_file(pdf)
    assert b"SECRET-BODY" not in (db.home() / "lattice.db").read_bytes()


def test_add_pdf_without_doi(isolated, monkeypatch):
    pdf = isolated / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(metadata, "read_pdf_text", lambda p, max_pages=None: "nothing here")
    assert "No DOI found" in run("add", str(pdf), "--yes", ok=False)
    assert "Added P1" in run("add", str(pdf), "--yes", "--title", "Manual title")


def test_unreadable_pdf_is_friendly(isolated):
    pdf = isolated / "broken.pdf"
    pdf.write_bytes(b"not a pdf at all")
    assert "Could not read" in run("add", str(pdf), "--yes", ok=False)


# --- tags, status, search


def test_tag_and_untag():
    seed()
    assert "alpha, beta" in run("tag", "1", "alpha", "beta")
    assert "questions: beta" in run("tag", "1", "alpha", "--remove")


def test_status():
    seed()
    run("status", "1", "key-reference")
    assert "key-reference" in run("list")
    assert "must be one of" in run("status", "1", "finished", ok=False)


def test_unknown_paper():
    assert "No paper with id 99" in run("status", "99", "read", ok=False)


def test_list_filters():
    seed("Gut microbiome study", year=2020)
    seed("Organoid growth", year=2023)
    run("tag", "2", "organoids")
    run("status", "2", "read")
    run("note", "1", "used 16S sequencing")
    assert "Organoid" not in run("list", "--year", "2020")
    assert "microbiome" not in run("list", "-q", "organoids")
    assert "microbiome" not in run("list", "-s", "read")
    assert "microbiome" in run("list", "-k", "16S")
    assert "No matching" in run("list", "-k", "100%")


def test_remove_cascades():
    seed("A")
    seed("B")
    run("note", "1", "hello")
    run("conflict", "add", "1", "2", "effect size")
    run("remove", "1", "--yes")
    with db.connect() as conn:
        for table in ("notes", "conflicts"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


# --- summarizer


def fake_client(payload=None, stop_reason="end_turn", calls=None):
    """A real Anthropic client over a mock transport, so the SDK call itself is exercised."""

    def respond(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(json.loads(request.content))
        content = [] if payload is None else [{"type": "text", "text": json.dumps(payload)}]
        return httpx.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
            "content": content, "stop_reason": stop_reason, "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        })

    try:  # anthropic 1.x is built on httpx2
        import httpx2 as h
    except ImportError:
        h = httpx

    def respond2(request):
        r = respond(request)
        return h.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})

    return anthropic.Anthropic(
        api_key="test", max_retries=0, http_client=h.Client(transport=h.MockTransport(respond2))
    )


GOOD = {"claim": "X improves Y.", "method": "RCT", "sample": "n=42", "limitation": "Single site"}


def test_summarizer_request_and_parse():
    calls = []
    result = summarizer.summarize("T", "abstract", "PubMed abstract", client=fake_client(GOOD, calls=calls))
    assert result == {**GOOD, "model": "claude-opus-5-5"}
    assert calls[0]["output_config"]["format"]["type"] == "json_schema"
    assert calls[0]["fallbacks"] == "default"


@pytest.mark.parametrize("stop,message", [("refusal", "declined"), ("max_tokens", "cut off")])
def test_summarizer_bad_stop(stop, message):
    with pytest.raises(db.LatticeError, match=message):
        summarizer.summarize("T", "a", "s", client=fake_client(None, stop_reason=stop))


def test_summarizer_bad_shape():
    with pytest.raises(db.LatticeError, match="unexpected format"):
        summarizer.summarize("T", "a", "s", client=fake_client({"claim": "only"}))


def test_summary_is_cached_then_verified(monkeypatch):
    seed(doi="10.1038/s41586-021-03819-2")
    calls = []

    def fake(title, text, source, model=None):
        calls.append(source)
        return {**GOOD, "model": "claude-opus-5-5"}

    monkeypatch.setattr(summarizer, "summarize", fake)
    assert "UNVERIFIED" in run("summarize", "1")
    assert "cached" in run("summarize", "1")
    assert len(calls) == 1
    run("verify", "1")
    assert "verified" in export.default_path().read_text(encoding="utf-8")
    run("summarize", "1", "--force")
    assert len(calls) == 2
    assert "Summary (UNVERIFIED" in export.default_path().read_text(encoding="utf-8")


def test_summarize_rejects_wrong_pdf(isolated):
    seed(pdf_hash="not-the-hash")
    pdf = isolated / "other.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    assert "hash mismatch" in run("summarize", "1", "--pdf", str(pdf), ok=False)


# --- export and skill


def test_export_has_questions_conflicts_gaps_and_loose_papers():
    seed("Supports", authors="Ann Lee; Bo Kim", year=2021, pdf_hash="deadbeefhash")
    seed("Contradicts", year=2022)
    seed("Untagged one")
    run("question", "add", "sleep", "Does sleep loss impair memory?")
    run("tag", "1", "sleep")
    run("tag", "2", "sleep")
    run("conflict", "add", "1", "2", "direction of effect")
    run("gap", "add", "sleep", "no adolescent cohorts")
    text = export.default_path().read_text(encoding="utf-8")
    assert "## Question: sleep" in text
    assert "Ann Lee et al., 2021" in text
    assert "P1 vs P2: direction of effect" in text
    assert "no adolescent cohorts" in text
    assert "## Papers not tagged to a question" in text
    assert "deadbeefhash" not in text


def test_export_custom_path(isolated):
    out = isolated / "ctx.md"
    run("export", "-o", str(out))
    assert out.read_text(encoding="utf-8").startswith("# Lattice context")


def test_skill_install(isolated):
    target = isolated / "skills"
    run("skill", "install", "--target", str(target))
    assert "LATTICE_CONTEXT.md" in (target / "lattice" / "SKILL.md").read_text(encoding="utf-8")
    assert "already exists" in run("skill", "install", "--target", str(target), ok=False)


# --- regressions


def test_pdf_flag_is_not_ignored_when_an_abstract_summary_is_cached(isolated, monkeypatch):
    seed(doi="10.1038/s41586-021-03819-2")
    sources = []

    def fake(title, text, source, model=None):
        sources.append(source)
        return {**GOOD, "model": "claude-opus-5-5"}

    monkeypatch.setattr(summarizer, "summarize", fake)
    monkeypatch.setattr(metadata, "read_pdf_text", lambda p, max_pages=None: "full paper text")
    pdf = isolated / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    run("summarize", "1")
    run("summarize", "1", "--pdf", str(pdf))
    assert sources == ["Crossref abstract", "full text"]
    assert "cached" in run("summarize", "1", "--pdf", str(pdf))


def test_adding_pdf_of_an_existing_paper_records_its_hash(isolated, monkeypatch):
    run("add", "10.1038/s41586-021-03819-2", "--yes")
    pdf = isolated / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    run("add", str(pdf), "--doi", "10.1038/s41586-021-03819-2", "--yes")
    with db.connect() as conn:
        assert db.get_paper(conn, 1)["pdf_hash"] == metadata.hash_file(pdf)


def test_adding_by_pmid_fills_in_pmid_of_an_existing_doi_record():
    seed(doi="10.1126/science.1225829")
    run("add", "22745249", "--yes")
    with db.connect() as conn:
        assert db.get_paper(conn, 1)["pmid"] == "22745249"


@pytest.mark.parametrize("call", [
    lambda c: metadata.fetch_crossref("10.1234/x", c),
    lambda c: metadata.pmid_for_doi("10.1234/x", c),
])
def test_non_json_response_is_friendly(call):
    client = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, text="<html>maintenance</html>")
    ))
    with pytest.raises(db.LatticeError):
        call(client)


def test_export_to_a_directory_is_friendly(isolated):
    assert "Could not write" in run("export", "-o", str(isolated), ok=False)


def test_failed_context_refresh_does_not_report_a_saved_change_as_failed(monkeypatch):
    seed()

    def locked(*a, **k):
        raise PermissionError("file is in use")

    monkeypatch.setattr(export.os, "replace", locked)
    out = run("note", "1", "keep me")
    assert "Note added" in out and "could not refresh" in out


def test_corrupt_database_is_friendly():
    db.home().mkdir(parents=True)
    (db.home() / "lattice.db").write_bytes(b"this is not sqlite" * 200)
    assert "database" in run("list", ok=False).lower()


@pytest.mark.parametrize("text", [
    "[https://doi.org/10.1038/s41586-021-03819-2]",
    "{doi:10.1038/s41586-021-03819-2}",
    "(see 10.1038/s41586-021-03819-2).",
])
def test_doi_from_pdf_drops_surrounding_punctuation(monkeypatch, text):
    monkeypatch.setattr(metadata, "read_pdf_text", lambda p, max_pages=None: text)
    assert metadata.doi_from_pdf(None) == "10.1038/s41586-021-03819-2"


def test_percent_encoded_doi_url():
    assert metadata.classify("https://doi.org/10.1038%2Fs41586-021-03819-2") == (
        "doi", "10.1038/s41586-021-03819-2"
    )


@pytest.mark.parametrize("model,expected", [("claude-opus-5-5", True), ("claude-haiku-5-5", False)])
def test_fallbacks_only_sent_to_models_that_support_them(model, expected):
    calls = []
    summarizer.summarize("T", "a", "s", client=fake_client(GOOD, calls=calls), model=model)
    assert ("fallbacks" in calls[0]) is expected
