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
import time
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
    DOCS_WAIT_SECONDS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

# pypdf warns about every odd font or form in a manual, hundreds of times per file.
# Keep those out of the Home Assistant log unless the user configured the logger.
_PYPDF_LOGGER = logging.getLogger("pypdf")
if _PYPDF_LOGGER.level == logging.NOTSET:
    _PYPDF_LOGGER.setLevel(logging.ERROR)

_FOLD_MAP = {"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss", "æ": "ae", "œ": "oe", "ø": "o"}
_CONTROL = re.compile(r"[\x00-\x08\x0e-\x1f\x7f]")
_SPACES = re.compile(r"[ \t\f\v  -   　]+")
_BLANK_LINES = re.compile(r"\n{3,}")
# A word split at a line break: "vermei-\nden", "Anla -\ngenbetreiber" (some PDFs put
# a space before the hyphen) or with a soft hyphen (U+00AD). The left side must end
# in a letter; group 1 is the optional space, group 2 the word that follows.
_HYPHEN_BREAK = re.compile(r"(?<=[^\W\d_])( ?)[-\u00ad\u2010\u2011]\n(?=([^\W\d_]+))")
# "Einbau-\nund Betriebsanleitung": a hyphen before a conjunction ends a shortened
# compound, it does not split a word.
_NO_JOIN = frozenset("und oder bzw sowie bis".split())
# With a space before it, the hyphen may also be a dash ("Regeln -\nsind
# einzuhalten"). Keep it before words that are hardly ever the end of a split word.
# Articles and prepositions are not listed: they often are ("wer-den", "da-mit").
_NO_JOIN_AFTER_DASH = _NO_JOIN | frozenset(
    "sind ist wird werden wurde kann können muss müssen darf dürfen soll sollen "
    "nicht auch nur es sie wir".split()
)
# Bump when the text extraction changes: the stored text cache is then rebuilt.
EXTRACT_VERSION = 2
# Dot leaders before a page number, as in tables of contents and indexes
# ("Fehlerspeicher ........ 110"). Matched on folded text, where … became "...".
_LEADER = re.compile(r"(?:\. ?){4,}\d")
_INDEX_PAGE_LEADERS = 5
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

    With `with_map`, the second value maps every position of the result to its
    position in `text`.
    """
    out: list[str] = []
    index: list[int] | None = [] if with_map else None
    last_space = True
    for i, c in enumerate(text):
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
    return "".join(out), index


def fold_query(text: str) -> str:
    return fold(unicodedata.normalize("NFC", text))[0].strip()


def _join_split_words(text: str) -> str:
    """Join words split at a line break; keep hyphens before words like "und"."""

    def join(match: re.Match[str]) -> str:
        space, word = match.group(1), match.group(2)
        keep = _NO_JOIN_AFTER_DASH if space else _NO_JOIN
        if word[0].islower() and word not in keep:
            return ""
        return match.group(0)

    return _HYPHEN_BREAK.sub(join, text)


def _clean(text: str) -> str:
    """Tidy extracted page text: NFC, words split at line ends joined, no soft
    hyphens, no runs of spaces or blank lines."""
    text = unicodedata.normalize("NFC", text)
    text = _CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = _SPACES.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    text = _join_split_words(text).replace("\u00ad", "")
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
    ready: bool = False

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


def _is_index_page(folded: str) -> bool:
    """Table of contents or index: many dot leaders followed by page numbers."""
    count = 0
    for _ in _LEADER.finditer(folded):
        count += 1
        if count >= _INDEX_PAGE_LEADERS:
            return True
    return False


def _json_len(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False))


def _fold_docs(
    docs: list[Doc], folded_cache: dict[str, tuple[tuple[float, int], list[str]]]
) -> None:
    """Normalise the page text of documents for searching, unless already done."""
    for doc in docs:
        key = (doc.mtime, doc.size)
        cached = folded_cache.get(doc.name)
        if cached is None or cached[0] != key:
            folded_cache[doc.name] = (key, [fold(p)[0] for p in doc.pages])


def _search(
    docs: list[Doc],
    terms: list[str],
    limit: int,
    folded_cache: dict[str, tuple[tuple[float, int], list[str]]],
) -> tuple[list[dict[str, Any]], int, bool]:
    """Ranked hits: pages with all terms first, then more terms, then content pages
    before tables of contents and indexes, then more occurrences.

    A term found in the file name counts for every page of that document, but a page
    needs at least one term in its own text to be a hit.
    """
    _fold_docs(docs, folded_cache)
    hits = []
    for doc in docs:
        name_terms = {t for t in terms if t in doc.folded_name}
        for number, text in enumerate(folded_cache[doc.name][1], start=1):
            counts = {t: text.count(t) for t in terms}
            in_text = {t for t, c in counts.items() if c}
            if not in_text:
                continue
            matched = in_text | name_terms
            index_page = _is_index_page(text)
            rank = (
                len(matched) == len(terms),
                len(matched),
                not index_page,
                len(in_text),
                sum(min(c, 50) for c in counts.values()),
            )
            hits.append((rank, doc, number, in_text, matched, index_page))
    hits.sort(key=lambda h: (tuple(-int(x) for x in h[0]), h[1].name, h[2]))

    results: list[dict[str, Any]] = []
    used, truncated = 0, False
    for rank, doc, number, in_text, matched, index_page in hits[:limit]:
        result: dict[str, Any] = {
            "doc": doc.name,
            "page": number,
            "pages": len(doc.pages),
            "all_terms": rank[0],
            "matched_terms": [t for t in terms if t in matched],
            "snippet": _snippet(doc.pages[number - 1], [t for t in terms if t in in_text]),
        }
        if index_page:
            # Points to the page that has the content; useful to look it up.
            result["index_page"] = True
        size = _json_len(result)
        if used + size > DOCS_MAX_RESPONSE_CHARS - _SEARCH_RESERVE:
            truncated = True
            break
        results.append(result)
        used += size
    return results, len(hits), truncated


# --- library ------------------------------------------------------------------


def _add_pending(response: dict[str, Any], docs: list[Doc]) -> None:
    """Name the documents that are still being read, so the caller can retry."""
    pending = [d.name for d in docs if not d.ready]
    if pending:
        response["pending"] = pending[:20]
        response["note"] = (
            f"{len(pending)} document(s) are still being read in the background. "
            "Call again in a minute for complete results."
        )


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
    """PDF manuals below /config/anleitungen with a text cache in .storage.

    PDFs are read one at a time in the background. A call waits up to
    DOCS_WAIT_SECONDS for documents that are not read yet and reports the rest as
    pending, so a slow first read never blocks a caller (or its HTTP gateway).
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, Any]] = Store(
            hass, DOCS_STORAGE_VERSION, DOCS_STORAGE_KEY
        )
        self._cache: dict[str, dict[str, Any]] | None = None
        self._folded: dict[str, tuple[tuple[float, int], list[str]]] = {}
        self._load_lock = asyncio.Lock()
        # One PDF at a time keeps the load low on small hosts.
        self._extract_lock = asyncio.Lock()
        self._tasks: dict[tuple[str, float, int], asyncio.Task[None]] = {}

    @property
    def root(self) -> Path:
        return Path(self.hass.config.path(DOCS_DIR))

    async def _async_cache(self) -> dict[str, dict[str, Any]]:
        async with self._load_lock:
            if self._cache is None:
                data = (await self._store.async_load()) or {}
                if data.get("extract_version", 1) == EXTRACT_VERSION:
                    self._cache = data.get("files", {})
                else:
                    # Text was extracted differently before: read everything again.
                    if data.get("files"):
                        _LOGGER.info("Home Memory: text extraction changed, rebuilding cache")
                    self._cache = {}
                    self._store.async_delay_save(self._data_to_save, _SAVE_DELAY)
        return self._cache

    def _fresh(self, item: Doc) -> dict[str, Any] | None:
        entry = (self._cache or {}).get(item.name)
        if entry and entry["mtime"] == item.mtime and entry["size"] == item.size:
            return entry
        return None

    def _ensure_read(self, item: Doc) -> asyncio.Task[None] | None:
        """Start reading a document unless it is cached or already being read."""
        if self._fresh(item):
            return None
        key = (item.name, item.mtime, item.size)
        task = self._tasks.get(key)
        if task is None:
            task = self.hass.async_create_background_task(
                self._async_read_file(item, key), f"{DOMAIN} read {item.name}"
            )
            self._tasks[key] = task
        return task

    async def _async_read_file(self, item: Doc, key: tuple[str, float, int]) -> None:
        try:
            async with self._extract_lock:
                if self._fresh(item):
                    return
                extracted = await self.hass.async_add_executor_job(
                    _extract, self.root, item.path
                )
                assert self._cache is not None
                self._cache[item.name] = {"mtime": item.mtime, "size": item.size, **extracted}
                self._store.async_delay_save(self._data_to_save, _SAVE_DELAY)
                if extracted["error"]:
                    _LOGGER.warning(
                        "Home Memory: cannot read %s: %s", item.name, extracted["error"]
                    )
                    return
                item.pages, item.error = extracted["pages"], None
                await self.hass.async_add_executor_job(_fold_docs, [item], self._folded)
        finally:
            self._tasks.pop(key, None)

    async def _async_docs(
        self,
        doc: str | None = None,
        *,
        single: bool = False,
        required: bool = True,
        wait: float | None = None,
        read: bool = True,
    ) -> list[Doc] | None:
        """Scan the folder, select documents and attach their cached text.

        With `read`, documents that are not cached are read, waiting at most `wait`
        seconds; those not done by then come back with `ready` False.
        Returns None if the folder does not exist and `required` is False.
        """
        if doc is not None:
            _check_doc_arg(doc)
        cache = await self._async_cache()
        docs = await self.hass.async_add_executor_job(_scan, self.root)
        if docs is None:
            if required:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="docs_folder_missing",
                    translation_placeholders={"folder": DOCS_DIR},
                )
            return None

        names = {d.name for d in docs}
        removed = [n for n in cache if n not in names]
        for name in removed:
            del cache[name]
            self._folded.pop(name, None)
        if removed:
            self._store.async_delay_save(self._data_to_save, _SAVE_DELAY)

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

        if read:
            tasks = [task for item in docs if (task := self._ensure_read(item))]
            wait = DOCS_WAIT_SECONDS if wait is None else wait
            if tasks and wait > 0:
                await asyncio.wait(tasks, timeout=wait)
        for item in docs:
            if entry := self._fresh(item):
                item.pages, item.error, item.ready = entry["pages"], entry["error"], True
        return docs

    async def async_warm_up(self) -> None:
        """Read every PDF that is not cached yet and prepare it for searching."""
        started = time.monotonic()
        docs = await self._async_docs(required=False, read=False)
        if docs is None:
            return
        pending = [d for d in docs if not d.ready]
        for item in pending:
            # One after the other, so a caller's document is next in line.
            if task := self._ensure_read(item):
                await task
        await self.hass.async_add_executor_job(
            _fold_docs, [d for d in docs if d.ready and not d.error], self._folded
        )
        _LOGGER.info(
            "Home Memory: %s manuals ready (%s read now) in %.1f s",
            len(docs),
            len(pending),
            time.monotonic() - started,
        )

    def _data_to_save(self) -> dict[str, Any]:
        return {"extract_version": EXTRACT_VERSION, "files": self._cache or {}}

    async def async_list(self) -> dict[str, Any]:
        docs = await self._async_docs(required=False)
        if docs is None:
            return {"folder": DOCS_DIR, "folder_exists": False, "count": 0, "docs": []}
        items, used, truncated = [], 0, False
        for doc in docs:
            item: dict[str, Any] = {
                "name": doc.name,
                "size": doc.size,
                "modified": dt_util.utc_from_timestamp(doc.mtime).isoformat(),
            }
            if doc.ready:
                item["pages"] = len(doc.pages)
                item["has_text"] = doc.has_text
                if doc.error:
                    item["error"] = doc.error
            else:
                item["pending"] = True
            used += _json_len(item)
            if used > DOCS_MAX_RESPONSE_CHARS - 300:
                truncated = True
                break
            items.append(item)
        response: dict[str, Any] = {
            "folder": DOCS_DIR,
            "folder_exists": True,
            "count": len(docs),
            "docs": items,
            "truncated": truncated,
        }
        _add_pending(response, docs)
        return response

    async def async_search(self, query: str, doc: str | None, limit: int) -> dict[str, Any]:
        terms = list(dict.fromkeys(fold_query(query).split()))
        if not terms:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_query"
            )
        docs = await self._async_docs(doc)
        assert docs is not None
        ready = [d for d in docs if d.ready]
        searchable = [d for d in ready if not d.error and d.has_text]
        skipped = [
            {"doc": d.name, "reason": d.error or "no_text"}
            for d in ready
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
        _add_pending(response, docs)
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
        if not item.ready:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="doc_pending",
                translation_placeholders={"doc": item.name},
            )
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
