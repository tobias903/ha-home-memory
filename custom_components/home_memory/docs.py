"""Search and read PDF manuals in /config/anleitungen for AI assistants."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
import unicodedata

from pypdf import PdfReader

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    DOCS_DIR,
    DOCS_MAX_READ_PAGES,
    DOCS_MAX_RESPONSE_CHARS,
    DOCS_MIN_TEXT_CHARS,
    DOCS_SNIPPET_CHARS,
    DOCS_STORAGE_KEY,
    DOCS_STORAGE_VERSION,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_FOLD_MAP = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "æ": "ae", "œ": "oe", "ø": "o"}
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")
_SPACES = re.compile(r"[ \t\f\v  -   　]+")
_BLANK_LINES = re.compile(r"\n{3,}")
_SAVE_DELAY = 10
# Room kept free in a search response for query, counters and skipped documents.
_SEARCH_RESERVE = 1500


# --- text normalisation -------------------------------------------------------


@lru_cache(maxsize=4096)
def _fold_char(char: str) -> str:
    out = []
    for c in char.lower():
        if c in _FOLD_MAP:
            out.append(_FOLD_MAP[c])
        elif c.isspace():
            out.append(" ")
        else:
            decomposed = unicodedata.normalize("NFKD", c)
            out.append("".join(x for x in decomposed if not unicodedata.combining(x)))
    return "".join(out)


def fold(text: str, with_map: bool = False) -> tuple[str, list[int] | None]:
    """Normalise NFC text for matching: lower case, ä = ae, no accents, single spaces.

    Words split by a hyphen at a line break are joined again. With `with_map`,
    the second value maps every position of the result to its position in `text`.
    """
    out: list[str] = []
    index: list[int] | None = [] if with_map else None
    last_space = True
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "-" and i + 2 < n and text[i + 1] == "\n" and text[i + 2].islower():
            i += 2
            continue
        for f in _fold_char(c):
            if f == " ":
                if last_space:
                    continue
                last_space = True
            else:
                last_space = False
            out.append(f)
            if index is not None:
                index.append(i)
        i += 1
    return "".join(out), index


def fold_query(text: str) -> str:
    return fold(unicodedata.normalize("NFC", text))[0].strip()


def _clean(text: str) -> str:
    """Tidy extracted page text: NFC, no soft hyphens, no runs of spaces or blank lines."""
    text = unicodedata.normalize("NFC", text).replace("­", "")
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = _SPACES.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANK_LINES.sub("\n\n", text).strip()


# --- file access (executor) ---------------------------------------------------


@dataclass(slots=True)
class Doc:
    name: str
    path: Path
    size: int
    mtime: float
    pages: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def has_text(self) -> bool:
        return sum(len(p) - p.count(" ") - p.count("\n") for p in self.pages) >= DOCS_MIN_TEXT_CHARS

    @property
    def folded_name(self) -> str:
        return fold_query(self.name)


def _inside(root: Path, path: Path) -> Path | None:
    """Return the resolved path if it is a file inside root, else None."""
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if not real.is_relative_to(root) or not real.is_file():
        return None
    return real


def _scan(root: Path) -> list[Doc] | None:
    """All PDFs below root. Symlinks that leave root and hidden entries are skipped."""
    if not root.is_dir():
        return None
    root = root.resolve()
    docs = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for filename in sorted(filenames):
            if filename.startswith(".") or not filename.lower().endswith(".pdf"):
                continue
            path = Path(dirpath) / filename
            real = _inside(root, path)
            if real is None:
                _LOGGER.debug("Skipping %s: outside of %s or not a file", path, root)
                continue
            stat = real.stat()
            docs.append(
                Doc(path.relative_to(root).as_posix(), real, stat.st_size, stat.st_mtime)
            )
    return docs


def _extract(root: Path, path: Path) -> dict[str, Any]:
    """Text per page. Any problem with the file is returned as `error`, never raised."""
    if _inside(root.resolve(), path) is None:
        return {"pages": [], "error": "outside of the documents folder"}
    try:
        with path.open("rb") as file:
            reader = PdfReader(file)
            if reader.is_encrypted and not reader.decrypt(""):
                return {"pages": [], "error": "encrypted"}
            pages = []
            for page in reader.pages:
                try:
                    pages.append(_clean(page.extract_text() or ""))
                except Exception:  # noqa: BLE001 - one bad page must not lose the file
                    pages.append("")
            return {"pages": pages, "error": None}
    except Exception as err:  # noqa: BLE001 - broken PDFs are reported per file
        return {"pages": [], "error": f"{type(err).__name__}: {err}"[:200]}


# --- search -------------------------------------------------------------------


def _snippet(text: str, terms: list[str], size: int = DOCS_SNIPPET_CHARS) -> str:
    """About `size` characters around the place where most terms occur close together."""
    folded, index = fold(text, with_map=True)
    assert index is not None
    positions = sorted(
        (m.start(), t) for t in terms for m in re.finditer(re.escape(t), folded)
    )[:500]
    if not positions:
        return ""
    best, center = 0, positions[0][0]
    for i, (start, _) in enumerate(positions):
        found, end = set(), start
        for pos, term in positions[i:]:
            if pos - start > size // 2:
                break
            found.add(term)
            end = pos + len(term)
        if len(found) > best:
            best, center = len(found), (start + end) // 2
    n_start = max(0, center - size // 2)
    n_end = min(len(folded), n_start + size)
    n_start = max(0, n_end - size)
    start, end = index[n_start], index[n_end - 1] + 1
    # Do not cut words: move inwards to the next whitespace.
    if start > 0:
        cut = re.search(r"\s", text[start:end])
        if cut and cut.start() < 40:
            start += cut.end()
    if end < len(text):
        cut = max(text.rfind(" ", start, end), text.rfind("\n", start, end))
        if cut > end - 40:
            end = cut
    snippet = " ".join(text[start:end].split())
    return f"{'… ' if start > 0 else ''}{snippet}{' …' if end < len(text) else ''}"


def _json_len(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _search(
    docs: list[Doc],
    terms: list[str],
    limit: int,
    folded_cache: dict[str, tuple[tuple[float, int], list[str]]],
) -> tuple[list[dict[str, Any]], int, bool]:
    """Ranked hits: pages with all terms first, then more terms, then more occurrences.

    A term found in the file name counts for every page of that document, but a page
    needs at least one term in its own text to be a hit.
    """
    hits = []
    for doc in docs:
        key = (doc.mtime, doc.size)
        cached = folded_cache.get(doc.name)
        if cached is None or cached[0] != key:
            cached = (key, [fold(p)[0] for p in doc.pages])
            folded_cache[doc.name] = cached
        name_terms = {t for t in terms if t in doc.folded_name}
        for number, text in enumerate(cached[1], start=1):
            counts = {t: text.count(t) for t in terms}
            in_text = {t for t, c in counts.items() if c}
            if not in_text:
                continue
            matched = in_text | name_terms
            rank = (
                len(matched) == len(terms),
                len(matched),
                len(in_text),
                sum(min(c, 50) for c in counts.values()),
            )
            hits.append((rank, doc, number, in_text, matched))
    hits.sort(key=lambda h: (tuple(-int(x) for x in h[0]), h[1].name, h[2]))

    results: list[dict[str, Any]] = []
    used, truncated = 0, False
    for rank, doc, number, in_text, matched in hits[:limit]:
        result = {
            "doc": doc.name,
            "page": number,
            "pages": len(doc.pages),
            "all_terms": rank[0],
            "matched_terms": [t for t in terms if t in matched],
            "snippet": _snippet(doc.pages[number - 1], [t for t in terms if t in in_text]),
        }
        size = _json_len(result)
        if used + size > DOCS_MAX_RESPONSE_CHARS - _SEARCH_RESERVE:
            truncated = True
            break
        results.append(result)
        used += size
    return results, len(hits), truncated


# --- library ------------------------------------------------------------------


def _check_doc_arg(doc: str) -> None:
    parts = re.split(r"[\\/]", doc)
    if "\x00" in doc or doc.startswith(("/", "\\")) or ".." in parts:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_doc",
            translation_placeholders={"doc": doc},
        )


def _match(docs: list[Doc], doc: str) -> list[Doc]:
    """Documents whose relative path contains `doc`; exact path, name or stem wins."""
    needle = fold_query(doc)
    if not needle:
        return []
    exact = [
        d
        for d in docs
        if needle
        in (d.folded_name, fold_query(Path(d.name).name), fold_query(Path(d.name).stem))
    ]
    return exact or [d for d in docs if needle in d.folded_name]


class DocLibrary:
    """PDF manuals below /config/anleitungen with a text cache in .storage."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, DOCS_STORAGE_VERSION, DOCS_STORAGE_KEY
        )
        self._cache: dict[str, dict[str, Any]] | None = None
        self._folded: dict[str, tuple[tuple[float, int], list[str]]] = {}
        self._lock = asyncio.Lock()

    @property
    def root(self) -> Path:
        return Path(self.hass.config.path(DOCS_DIR))

    async def _async_docs(
        self, doc: str | None = None, *, single: bool = False, required: bool = True
    ) -> list[Doc] | None:
        """Scan the folder, select documents and load their text (cached).

        Returns None if the folder does not exist and `required` is False.
        """
        if doc is not None:
            _check_doc_arg(doc)
        async with self._lock:
            if self._cache is None:
                self._cache = ((await self._store.async_load()) or {}).get("files", {})
            root = self.root
            docs = await self.hass.async_add_executor_job(_scan, root)
            if docs is None:
                if required:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="docs_folder_missing",
                        translation_placeholders={"folder": DOCS_DIR},
                    )
                return None

            changed = False
            names = {d.name for d in docs}
            for name in [n for n in self._cache if n not in names]:
                del self._cache[name]
                self._folded.pop(name, None)
                changed = True

            if doc is not None:
                docs = _match(docs, doc)
                if not docs:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="unknown_doc",
                        translation_placeholders={"doc": doc},
                    )
                if single and len(docs) > 1:
                    raise ServiceValidationError(
                        translation_domain=DOMAIN,
                        translation_key="ambiguous_doc",
                        translation_placeholders={
                            "doc": doc,
                            "candidates": ", ".join(d.name for d in docs[:10]),
                        },
                    )

            for item in docs:
                entry = self._cache.get(item.name)
                if entry is None or entry["mtime"] != item.mtime or entry["size"] != item.size:
                    extracted = await self.hass.async_add_executor_job(_extract, root, item.path)
                    entry = {"mtime": item.mtime, "size": item.size, **extracted}
                    self._cache[item.name] = entry
                    changed = True
                    if extracted["error"]:
                        _LOGGER.warning(
                            "Home Memory: cannot read %s: %s", item.name, extracted["error"]
                        )
                item.pages = entry["pages"]
                item.error = entry["error"]

            if changed:
                self._store.async_delay_save(self._data_to_save, _SAVE_DELAY)
            return docs

    def _data_to_save(self) -> dict[str, Any]:
        return {"files": self._cache or {}}

    async def async_list(self) -> dict[str, Any]:
        docs = await self._async_docs(required=False)
        if docs is None:
            return {"folder": DOCS_DIR, "folder_exists": False, "count": 0, "docs": []}
        items, used, truncated = [], 0, False
        for doc in docs:
            item: dict[str, Any] = {
                "name": doc.name,
                "pages": len(doc.pages),
                "size": doc.size,
                "modified": dt_util.utc_from_timestamp(doc.mtime).isoformat(),
                "has_text": doc.has_text,
            }
            if doc.error:
                item["error"] = doc.error
            used += _json_len(item)
            if used > DOCS_MAX_RESPONSE_CHARS - 200:
                truncated = True
                break
            items.append(item)
        return {
            "folder": DOCS_DIR,
            "folder_exists": True,
            "count": len(docs),
            "docs": items,
            "truncated": truncated,
        }

    async def async_search(self, query: str, doc: str | None, limit: int) -> dict[str, Any]:
        terms = list(dict.fromkeys(fold_query(query).split()))
        if not terms:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_query"
            )
        docs = await self._async_docs(doc)
        assert docs is not None
        searchable = [d for d in docs if not d.error and d.has_text]
        skipped = [
            {"doc": d.name, "reason": d.error or "no_text"}
            for d in docs
            if d.error or not d.has_text
        ]
        results, total, truncated = await self.hass.async_add_executor_job(
            _search, searchable, terms, limit, self._folded
        )
        response: dict[str, Any] = {
            "query": query,
            "terms": terms,
            "searched_docs": len(searchable),
            "total_hits": total,
            "count": len(results),
            "results": results,
            "truncated": truncated,
        }
        if skipped:
            response["skipped"] = skipped[:20]
            if len(skipped) > 20:
                response["skipped_more"] = len(skipped) - 20
        return response

    async def async_read(self, doc: str, page_from: int, page_to: int | None) -> dict[str, Any]:
        page_to = page_from if page_to is None else page_to
        if page_to < page_from:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_page_range"
            )
        if page_to - page_from + 1 > DOCS_MAX_READ_PAGES:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="page_range_too_large",
                translation_placeholders={"max": str(DOCS_MAX_READ_PAGES)},
            )
        docs = await self._async_docs(doc, single=True)
        assert docs is not None
        item = docs[0]
        if item.error:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="doc_unreadable",
                translation_placeholders={"doc": item.name, "error": item.error},
            )
        total = len(item.pages)
        if page_from > total:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="page_out_of_range",
                translation_placeholders={"page": str(page_from), "pages": str(total)},
            )
        page_to = min(page_to, total)

        content, used, truncated = [], 0, False
        for number in range(page_from, page_to + 1):
            text = item.pages[number - 1]
            room = DOCS_MAX_RESPONSE_CHARS - used
            if len(text) > room:
                text, truncated = text[:room], True
            content.append({"page": number, "text": text})
            used += len(text)
            if truncated:
                break
        last = content[-1]["page"]
        response: dict[str, Any] = {
            "doc": item.name,
            "pages": total,
            "page_from": page_from,
            "page_to": last,
            "has_text": item.has_text,
            "content": content,
            "truncated": truncated,
        }
        if truncated:
            response["truncated_at_page"] = last
        if last < total:
            response["next_page"] = last + 1
        if not item.has_text:
            response["note"] = "This PDF has no text layer (scanned). OCR is not supported."
        return response
