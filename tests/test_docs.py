"""Tests for the document search of Home Memory."""

from datetime import timedelta
import os
from pathlib import Path
from unittest.mock import patch

from pypdf import PdfReader, PdfWriter
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.home_memory import docs as docs_module
from custom_components.home_memory.const import DOCS_MAX_RESPONSE_CHARS, DOMAIN
from custom_components.home_memory.docs import fold, fold_query

HEATER = "Weishaupt Biblock WBB 12-20 Innengeraet.pdf"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


def make_pdf(path: Path, pages: list[list[str] | None]) -> None:
    """One PDF page per entry: a list of text lines, or None for a page without text."""
    path.parent.mkdir(parents=True, exist_ok=True)
    pdf = canvas.Canvas(str(path), pagesize=A4)
    for lines in pages:
        if lines is None:
            pdf.rect(50, 50, 400, 600, fill=1)
        else:
            text = pdf.beginText(30, 800)
            text.setFont("Helvetica", 6)
            for line in lines:
                text.textLine(line)
            pdf.drawText(text)
        pdf.showPage()
    pdf.save()


@pytest.fixture
def library(tmp_path: Path) -> Path:
    """/config with an anleitungen folder: a heater manual, a pool manual in a subfolder,
    a scanned PDF, a broken PDF, and a manual outside the folder."""
    root = tmp_path / "config" / "anleitungen"
    make_pdf(
        root / HEATER,
        [
            ["Inhaltsverzeichnis", "Fehlerspeicher Seite 3"],
            ["Sicherheitshinweise", "Arbeiten nur durch Fachpersonal."],
            [
                "Bedienung",
                "Der Fehlerspeicher enthält die letzten 16 Störungen.",
                "Zum Löschen des Fehlerspeichers die Taste OK 5 Sekunden halten.",
            ],
            ["Wartung", "Filter jährlich prüfen."],
        ],
    )
    make_pdf(
        root / "pool" / "Poolpumpe Bedienungsanleitung.pdf",
        [["Stoerung E1: Pumpe trocken gelaufen.", "Groesse des Filters: 500 mm."]],
    )
    make_pdf(root / "Scan Gartentor.pdf", [None, None])
    (root / "Defekt.pdf").write_bytes(b"%PDF-1.4\nthis is not really a pdf\n%%EOF")
    make_pdf(tmp_path / "geheim" / "Geheim.pdf", [["Geheimer Fehlerspeicher Inhalt"]])
    return tmp_path / "config"


async def _setup(hass: HomeAssistant, config_dir: Path) -> MockConfigEntry:
    hass.config.config_dir = str(config_dir)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _call(hass: HomeAssistant, service: str, data: dict | None = None) -> dict:
    return await hass.services.async_call(
        DOMAIN, service, data or {}, blocking=True, return_response=True
    )


def test_fold() -> None:
    assert fold_query("Größe") == fold_query("GROESSE") == "groesse"
    assert fold_query("Störung") == fold_query("stoerung")
    assert fold_query("Café  ﬁlter") == "cafe filter"
    text, index = fold("Fehler-\nspeicher löschen", with_map=True)
    assert text == "fehlerspeicher loeschen"
    assert len(index) == len(text)
    assert "Fehler-\nspeicher löschen"[index[text.index("loeschen")]] == "l"


async def test_list_docs(hass: HomeAssistant, library: Path) -> None:
    await _setup(hass, library)
    resp = await _call(hass, "list_docs")
    docs = {d["name"]: d for d in resp["docs"]}
    assert set(docs) == {
        HEATER,
        "pool/Poolpumpe Bedienungsanleitung.pdf",
        "Scan Gartentor.pdf",
        "Defekt.pdf",
    }
    assert resp["count"] == 4
    assert resp["truncated"] is False
    heater = docs[HEATER]
    assert heater["pages"] == 4
    assert heater["has_text"] is True
    assert heater["size"] == (library / "anleitungen" / HEATER).stat().st_size
    assert heater["modified"].endswith("+00:00")
    assert docs["Scan Gartentor.pdf"] == docs["Scan Gartentor.pdf"] | {
        "pages": 2,
        "has_text": False,
    }
    assert docs["Defekt.pdf"]["has_text"] is False
    assert "error" in docs["Defekt.pdf"]


async def test_list_docs_without_folder(hass: HomeAssistant, tmp_path: Path) -> None:
    await _setup(hass, tmp_path)
    resp = await _call(hass, "list_docs")
    assert resp["folder_exists"] is False
    assert resp["docs"] == []
    with pytest.raises(ServiceValidationError):
        await _call(hass, "search_docs", {"query": "filter"})


async def test_search_ranking_and_umlauts(hass: HomeAssistant, library: Path) -> None:
    await _setup(hass, library)
    resp = await _call(hass, "search_docs", {"query": "Fehlerspeicher loeschen"})
    assert resp["terms"] == ["fehlerspeicher", "loeschen"]
    first, second = resp["results"][:2]
    # Page 3 has both words (Löschen written with umlaut), page 1 only one.
    assert (first["doc"], first["page"], first["all_terms"]) == (HEATER, 3, True)
    assert "Löschen des Fehlerspeichers" in first["snippet"]
    assert (second["doc"], second["page"], second["all_terms"]) == (HEATER, 1, False)
    assert resp["count"] == resp["total_hits"] == 2
    # Nothing from the file outside the folder.
    assert all(r["doc"] != "Geheim.pdf" for r in resp["results"])

    # Umlaut in the query, ae/oe/ue in the text, any case.
    resp = await _call(hass, "search_docs", {"query": "STÖRUNG größe"})
    assert resp["results"][0]["doc"] == "pool/Poolpumpe Bedienungsanleitung.pdf"
    assert resp["results"][0]["all_terms"] is True

    # A word from the file name counts for the pages of that document.
    resp = await _call(hass, "search_docs", {"query": "Weishaupt Störungen"})
    assert resp["results"][0]["page"] == 3
    assert resp["results"][0]["all_terms"] is True
    assert resp["results"][0]["matched_terms"] == ["weishaupt", "stoerungen"]

    # Scanned and broken documents are reported, not searched.
    skipped = {s["doc"]: s["reason"] for s in resp["skipped"]}
    assert skipped["Scan Gartentor.pdf"] == "no_text"
    assert skipped["Defekt.pdf"] != "no_text"
    assert resp["searched_docs"] == 2


async def test_search_filter_and_limit(hass: HomeAssistant, library: Path) -> None:
    await _setup(hass, library)
    resp = await _call(hass, "search_docs", {"query": "filter", "doc": "biblock"})
    assert [(r["doc"], r["page"]) for r in resp["results"]] == [(HEATER, 4)]

    resp = await _call(hass, "search_docs", {"query": "e", "limit": 1})
    assert resp["count"] == 1
    assert resp["total_hits"] > 1

    # More than 15 is clamped to 15.
    make_pdf(library / "anleitungen" / "Viele.pdf", [["Ventil"]] * 20)
    resp = await _call(hass, "search_docs", {"query": "ventil", "limit": 50})
    assert resp["count"] == 15
    assert resp["total_hits"] == 20

    with pytest.raises(ServiceValidationError):
        await _call(hass, "search_docs", {"query": "filter", "doc": "gibtsnicht"})
    with pytest.raises(ServiceValidationError):
        await _call(hass, "search_docs", {"query": "  "})


async def test_read_doc_page_limit(hass: HomeAssistant, library: Path) -> None:
    make_pdf(
        library / "anleitungen" / "Lang.pdf",
        [[f"Seite {n} Inhalt"] for n in range(1, 9)],
    )
    await _setup(hass, library)

    resp = await _call(hass, "read_doc", {"doc": "Innengeraet", "page_from": 3})
    assert resp["doc"] == HEATER
    assert resp["pages"] == 4
    assert [c["page"] for c in resp["content"]] == [3]
    assert "Löschen des Fehlerspeichers" in resp["content"][0]["text"]
    assert resp["next_page"] == 4

    resp = await _call(hass, "read_doc", {"doc": "lang", "page_from": 2, "page_to": 6})
    assert [c["page"] for c in resp["content"]] == [2, 3, 4, 5, 6]
    assert resp["content"][4]["text"] == "Seite 6 Inhalt"
    assert resp["truncated"] is False
    assert resp["next_page"] == 7

    with pytest.raises(ServiceValidationError):
        await _call(hass, "read_doc", {"doc": "lang", "page_from": 1, "page_to": 6})
    with pytest.raises(ServiceValidationError):
        await _call(hass, "read_doc", {"doc": "lang", "page_from": 4, "page_to": 3})
    with pytest.raises(ServiceValidationError):
        await _call(hass, "read_doc", {"doc": "lang", "page_from": 9})

    # page_to beyond the end is cut to the last page.
    resp = await _call(hass, "read_doc", {"doc": "lang", "page_from": 7, "page_to": 10})
    assert [c["page"] for c in resp["content"]] == [7, 8]
    assert "next_page" not in resp

    # Ambiguous name.
    with pytest.raises(ServiceValidationError, match="Defekt.pdf|ambiguous"):
        await _call(hass, "read_doc", {"doc": ".pdf", "page_from": 1})


async def test_read_doc_truncates(hass: HomeAssistant, library: Path) -> None:
    line = "Wärmepumpe " * 14
    make_pdf(library / "anleitungen" / "Dick.pdf", [[line] * 45] * 5)
    await _setup(hass, library)
    resp = await _call(hass, "read_doc", {"doc": "Dick", "page_from": 1, "page_to": 5})
    assert resp["truncated"] is True
    assert sum(len(c["text"]) for c in resp["content"]) <= DOCS_MAX_RESPONSE_CHARS
    assert resp["truncated_at_page"] == resp["content"][-1]["page"] < 5


async def test_path_traversal(hass: HomeAssistant, library: Path) -> None:
    root = library / "anleitungen"
    outside = library.parent / "geheim"
    os.symlink(outside / "Geheim.pdf", root / "Link.pdf")
    os.symlink(outside, root / "linkdir")
    await _setup(hass, library)

    names = {d["name"] for d in (await _call(hass, "list_docs"))["docs"]}
    assert "Link.pdf" not in names
    assert not any(n.startswith("linkdir") for n in names)

    for doc in ("../geheim/Geheim.pdf", "/etc/passwd", "pool/../../geheim/Geheim", "..\\x"):
        with pytest.raises(ServiceValidationError):
            await _call(hass, "read_doc", {"doc": doc, "page_from": 1})
    for doc in ("Link", "Geheim", "linkdir"):
        with pytest.raises(ServiceValidationError):
            await _call(hass, "read_doc", {"doc": doc, "page_from": 1})

    resp = await _call(hass, "search_docs", {"query": "geheimer"})
    assert resp["results"] == []


async def test_broken_and_encrypted_pdfs(hass: HomeAssistant, library: Path) -> None:
    root = library / "anleitungen"
    # Encrypted with a user password: cannot be opened.
    writer = PdfWriter(clone_from=PdfReader(root / HEATER))
    writer.encrypt(user_password="geheim", owner_password="owner")
    writer.write(root / "Verschluesselt.pdf")
    # Only an owner password (empty user password): readable.
    writer = PdfWriter(clone_from=PdfReader(root / HEATER))
    writer.encrypt(user_password="", owner_password="owner")
    writer.write(root / "Geschuetzt.pdf")
    # Truncated half of a valid PDF.
    data = (root / HEATER).read_bytes()
    (root / "Abgeschnitten.pdf").write_bytes(data[: len(data) // 2])
    await _setup(hass, library)

    resp = await _call(hass, "search_docs", {"query": "fehlerspeicher", "limit": 15})
    found = {r["doc"] for r in resp["results"]}
    assert HEATER in found
    assert "Geschuetzt.pdf" in found
    skipped = {s["doc"]: s["reason"] for s in resp["skipped"]}
    assert skipped["Verschluesselt.pdf"] == "encrypted"
    assert skipped["Defekt.pdf"] not in ("no_text", "encrypted")
    assert "Stream has ended" in skipped["Abgeschnitten.pdf"]

    with pytest.raises(ServiceValidationError):
        await _call(hass, "read_doc", {"doc": "Defekt", "page_from": 1})
    with pytest.raises(ServiceValidationError):
        await _call(hass, "read_doc", {"doc": "Verschluesselt", "page_from": 1})


async def test_cache(hass: HomeAssistant, library: Path, hass_storage: dict) -> None:
    await _setup(hass, library)
    await _call(hass, "list_docs")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()
    files = hass_storage["home_memory_docs"]["data"]["files"]
    assert set(files) == {
        HEATER,
        "pool/Poolpumpe Bedienungsanleitung.pdf",
        "Scan Gartentor.pdf",
        "Defekt.pdf",
    }
    assert "Fehlerspeicher" in files[HEATER]["pages"][2]

    # Unchanged files are not extracted again.
    with patch.object(docs_module, "_extract", wraps=docs_module._extract) as extract:
        await _call(hass, "search_docs", {"query": "filter"})
        assert extract.call_count == 0

        # A changed file (mtime/size) is extracted again, a removed one leaves the cache.
        path = library / "anleitungen" / HEATER
        make_pdf(path, [["Neuer Inhalt Kesseltemperatur"]])
        os.utime(path, (path.stat().st_atime, path.stat().st_mtime + 5))
        (library / "anleitungen" / "Defekt.pdf").unlink()
        resp = await _call(hass, "search_docs", {"query": "kesseltemperatur"})
        assert extract.call_count == 1
        assert resp["results"][0]["doc"] == HEATER

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=30))
    await hass.async_block_till_done()
    files = hass_storage["home_memory_docs"]["data"]["files"]
    assert "Defekt.pdf" not in files
    assert files[HEATER]["pages"] == ["Neuer Inhalt Kesseltemperatur"]
    # The text never reaches entity attributes.
    for state in hass.states.async_all():
        assert "Kesseltemperatur" not in str(state.attributes)
