# Home Memory

A topic-based memory for AI assistants in Home Assistant.

Home Assistant knows your entities, areas and automations. It does not know *why* things are set up the way they are: that the heat pump runs on its own meter, that the pool light changes colour by toggling, that a sensor is offline every winter on purpose. Home Memory stores this kind of knowledge inside Home Assistant, so any assistant can read it and keep it current without touching your YAML files.

## How it works

- After setup the memory is empty. Topics are created when something writes to them.
- Each topic becomes a sensor, `sensor.home_memory_<topic>`. The state is the time of the last change, the attribute `content` holds the knowledge, `refs` links entities, devices or areas.
- `sensor.home_memory` lists all topics (title, last change, size, refs) without their content, so an assistant can find the right topic cheaply.
- Data lives in `.storage/home_memory` and is excluded from the recorder database.
- Every change fires the event `home_memory_changed` and shows up in the logbook. The previous version of a topic is kept and can be restored.

## Installation

1. HACS → three-dot menu → *Custom repositories* → add `https://github.com/tobias903/ha-home-memory`, type *Integration*.
2. Install *Home Memory*, restart Home Assistant.
3. Settings → Devices & services → *Add integration* → *Home Memory*.

## Actions

| Action | Fields | Effect |
|---|---|---|
| `home_memory.set` | `topic`, `content`, optional `refs`, `title` | Create or replace a topic |
| `home_memory.append` | `topic`, `text` | Add text at the end, creates the topic if needed |
| `home_memory.delete` | `topic` | Remove topic and sensor |
| `home_memory.restore` | `topic` | Undo the last change |

All actions optionally return the topic key.

## Manuals (PDF search)

Put PDF manuals into `/config/anleitungen/` (subfolders are fine). Name each file after the device, for example `Weishaupt Biblock WBB 12-20 Innengeraet.pdf`: the file name is what assistants see first, and words from it count when searching.

| Action | Fields | Returns |
|---|---|---|
| `home_memory.list_docs` | – | Every PDF with `name`, `pages`, `size`, `modified`, `has_text` (and `error` if it cannot be read) |
| `home_memory.search_docs` | `query`, optional `doc` (part of the file name), `limit` (default 5, max. 15) | Matching pages with `doc`, `page` (PDF page number), `matched_terms` and a `snippet` of about 600 characters |
| `home_memory.read_doc` | `doc`, `page_from`, optional `page_to` (max. 5 pages) | The text of these pages, plus `next_page` if the document goes on |

These actions only return data (call them with response, e.g. from an MCP server or *Developer tools → Actions*).

- **Search:** case does not matter, umlauts and their spelled-out forms are equal (`Störung` = `Stoerung`, `ß` = `ss`), parts of words match (`speicher` finds `Fehlerspeicher`), and words split at a line break (`vermei-` / `den`, also with a space before the hyphen or a soft hyphen) are joined when the text is extracted. Pages containing all words come first; tables of contents and indexes come after content pages and are marked with `index_page: true`.
- **Text only:** the text is extracted with `pypdf`. Scanned PDFs without a text layer are listed with `has_text: false` and skipped by the search; there is no OCR. Encrypted or broken PDFs are reported per file and never stop a search.
- **Cache:** the extracted text is kept in `.storage/home_memory_docs`, keyed by path, modification time and size, so each file is read only once. It never goes into entity attributes or the recorder database. Changed files are read again, deleted ones are dropped.
- **Background reading:** after Home Assistant has started, all PDFs that are not cached yet are read in the background, one at a time. A call waits at most 20 seconds for documents that are still being read; the response then lists them under `pending` (and `list_docs` marks them with `pending: true`), so a slow first read never runs into an HTTP gateway timeout. A document someone asks for is read next.
- **Limits:** one response holds at most about 15,000 characters; when something is left out, the response says `truncated: true`.
- **Safety:** only files inside `/config/anleitungen/` are read. Paths with `..`, absolute paths and symlinks pointing outside the folder are refused.

## Use with AI assistants

- **Any MCP server that can read states and call actions** (for example the community *MCP Server* integration): read `sensor.home_memory`, then the topic sensor you need; write with the actions above. Manuals are read with `home_memory.search_docs` and `home_memory.read_doc`.
- **Official Model Context Protocol Server / Assist:** Home Memory registers an LLM API named *Home Memory* with the tools `home_memory_list`, `home_memory_read`, `home_memory_write` and `home_memory_append`. Enable it in the MCP server or conversation agent options.

See [docs/AI_GUIDE.md](docs/AI_GUIDE.md) for instructions you can give your assistant.

## Limits

- One topic holds up to 16,000 characters. Split larger knowledge into several topics.
- Do not store secrets. The content is visible to everyone who can see the entity.
- Manuals: up to 5 pages per `read_doc` call, up to 15 hits per search, about 15,000 characters per response.

## Development

```bash
pip install -r requirements_test.txt
pytest
```

Releases are created automatically: when `version` in `custom_components/home_memory/manifest.json` changes on `main`, the *Release* workflow tags that commit (e.g. `0.2.1`) and publishes a GitHub release with the commit messages as notes. HACS offers it as an update.
