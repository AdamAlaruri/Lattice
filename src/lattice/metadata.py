"""Metadata lookups: Crossref, PubMed E-utilities, and local PDF inspection."""

from __future__ import annotations

import hashlib
import html
import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

import httpx

from .db import LatticeError

CROSSREF = "https://api.crossref.org/works/"
EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
ESEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
HEADERS = {"User-Agent": "lattice-papers/0.1"}

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.I)


def make_client() -> httpx.Client:
    return httpx.Client(timeout=8.0, headers=HEADERS, follow_redirects=True)


def normalize_doi(value: str) -> str:
    value = unquote(value.strip())
    value = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", value, flags=re.I)
    return value.rstrip(".,;").lower()


def classify(identifier: str) -> tuple[str, str]:
    """Return ('pdf' | 'pmid' | 'doi', normalized value)."""
    raw = identifier.strip()
    if raw.lower().endswith(".pdf") and Path(raw).expanduser().is_file():
        return "pdf", str(Path(raw).expanduser())
    m = re.fullmatch(
        r"(?:pmid:\s*|https?://pubmed\.ncbi\.nlm\.nih\.gov/)?(\d{1,9})/?", raw, re.I
    )
    if m:
        return "pmid", m.group(1)
    doi = normalize_doi(raw)
    if DOI_RE.fullmatch(doi):
        return "doi", doi
    if raw.lower().endswith(".pdf"):
        raise LatticeError(f"File not found: {raw}")
    raise LatticeError(f"'{raw}' is not a DOI, a PubMed ID, or a path to a PDF.")


def _clean(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).split())


def _get(client: httpx.Client, url: str, service: str, **kwargs: Any) -> httpx.Response:
    try:
        response = client.get(url, **kwargs)
    except httpx.HTTPError as exc:
        raise LatticeError(f"Could not reach {service}: {exc}") from exc
    if response.status_code == 404:
        raise LatticeError(f"{service} has no record for that identifier.")
    if response.status_code != 200:
        raise LatticeError(f"{service} returned HTTP {response.status_code}. Try again shortly.")
    return response


def _json(response: httpx.Response, service: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise LatticeError(f"{service} returned an unreadable response. Try again shortly.") from exc


def fetch_crossref(doi: str, client: httpx.Client) -> dict[str, Any]:
    response = _get(client, CROSSREF + quote(doi, safe="/"), "Crossref")
    msg = _json(response, "Crossref")["message"]
    title = _clean(" ".join(msg.get("title") or []))
    if not title:
        raise LatticeError(f"Crossref's record for {doi} has no title.")
    authors = []
    for a in msg.get("author") or []:
        name = " ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", "")
        if name:
            authors.append(_clean(name))
    year = None
    for key in ("published-print", "published-online", "published", "issued"):
        parts = (msg.get(key) or {}).get("date-parts") or [[None]]
        if parts[0] and parts[0][0]:
            year = int(parts[0][0])
            break
    return {
        "doi": normalize_doi(msg.get("DOI") or doi),
        "pmid": None,
        "title": title,
        "authors": "; ".join(authors),
        "year": year,
        "journal": _clean((msg.get("container-title") or [""])[0]),
        "abstract": _clean(msg.get("abstract")),
    }


def fetch_pubmed(pmid: str, client: httpx.Client) -> dict[str, Any]:
    response = _get(
        client, EFETCH, "PubMed", params={"db": "pubmed", "id": pmid, "retmode": "xml"}
    )
    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise LatticeError("PubMed returned a response that could not be parsed.") from exc
    article = root.find(".//PubmedArticle/MedlineCitation/Article")
    if article is None:
        raise LatticeError(f"PubMed has no journal article with ID {pmid}.")

    def text(node: ET.Element | None) -> str:
        return " ".join("".join(node.itertext()).split()) if node is not None else ""

    authors = []
    for a in article.findall("./AuthorList/Author"):
        name = " ".join(x for x in (a.findtext("ForeName"), a.findtext("LastName")) if x)
        name = name or a.findtext("CollectiveName") or ""
        if name:
            authors.append(name)
    pub = article.find("./Journal/JournalIssue/PubDate")
    year_text = ""
    if pub is not None:
        year_text = pub.findtext("Year") or pub.findtext("MedlineDate") or ""
    year_match = re.search(r"\d{4}", year_text)
    doi = root.findtext(".//PubmedArticle/PubmedData/ArticleIdList/ArticleId[@IdType='doi']")
    sections = []
    for part in article.findall("./Abstract/AbstractText"):
        label = part.get("Label")
        sections.append(f"{label}: {text(part)}" if label else text(part))
    return {
        "doi": normalize_doi(doi) if doi else None,
        "pmid": pmid,
        "title": text(article.find("./ArticleTitle")),
        "authors": "; ".join(authors),
        "year": int(year_match.group()) if year_match else None,
        "journal": text(article.find("./Journal/Title")),
        "abstract": " ".join(sections),
    }


def pmid_for_doi(doi: str, client: httpx.Client) -> str | None:
    response = _get(
        client,
        ESEARCH,
        "PubMed",
        params={"db": "pubmed", "term": f'"{doi}"[AID]', "retmode": "json"},
    )
    ids = _json(response, "PubMed").get("esearchresult", {}).get("idlist", [])
    return ids[0] if len(ids) == 1 else None


def hash_file(path: Path) -> str:
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def read_pdf_text(path: Path, max_pages: int | None = None) -> str:
    from pypdf import PdfReader

    try:
        reader = PdfReader(path)
        pages = reader.pages if max_pages is None else reader.pages[:max_pages]
        return "\n".join(page.extract_text() or "" for page in pages)
    except Exception as exc:  # pypdf raises many unrelated types on bad files
        raise LatticeError(f"Could not read {path.name}: {exc}") from exc


def doi_from_pdf(path: Path) -> str | None:
    match = DOI_RE.search(read_pdf_text(path, max_pages=2))
    if not match:
        return None
    doi = match.group().rstrip(".,;")
    pairs = {")": "(", "]": "[", "}": "{"}
    while doi[-1] in pairs and doi.count(pairs[doi[-1]]) < doi.count(doi[-1]):
        doi = doi[:-1].rstrip(".,;")
    return normalize_doi(doi)


def abstract_for(doi: str | None, pmid: str | None, client: httpx.Client) -> tuple[str, str]:
    """Return (abstract, source), trying PubMed first and Crossref second."""
    errors = []
    try:
        found = pmid or (pmid_for_doi(doi, client) if doi else None)
        if found:
            abstract = fetch_pubmed(found, client)["abstract"]
            if abstract:
                return abstract, "PubMed abstract"
    except LatticeError as exc:
        errors.append(str(exc))
    if doi:
        try:
            abstract = fetch_crossref(doi, client)["abstract"]
            if abstract:
                return abstract, "Crossref abstract"
        except LatticeError as exc:
            errors.append(str(exc))
    detail = (" " + " ".join(errors)) if errors else ""
    raise LatticeError(
        "No abstract is available for this paper." + detail
        + " You can summarize from your local copy with --pdf PATH."
    )
