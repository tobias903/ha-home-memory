"""Constants for Home Memory."""

DOMAIN = "home_memory"

STORAGE_KEY = "home_memory"
STORAGE_VERSION = 1

SIGNAL_TOPIC_ADDED = f"{DOMAIN}_topic_added"
SIGNAL_TOPIC_UPDATED = f"{DOMAIN}_topic_updated_{{}}"
SIGNAL_TOPIC_REMOVED = f"{DOMAIN}_topic_removed_{{}}"
SIGNAL_INDEX_UPDATED = f"{DOMAIN}_index_updated"

EVENT_MEMORY_CHANGED = f"{DOMAIN}_changed"

SERVICE_SET = "set"
SERVICE_APPEND = "append"
SERVICE_DELETE = "delete"
SERVICE_RESTORE = "restore"
SERVICE_LIST_DOCS = "list_docs"
SERVICE_SEARCH_DOCS = "search_docs"
SERVICE_READ_DOC = "read_doc"

ATTR_TOPIC = "topic"
ATTR_CONTENT = "content"
ATTR_TEXT = "text"
ATTR_REFS = "refs"
ATTR_TITLE = "title"
ATTR_QUERY = "query"
ATTR_DOC = "doc"
ATTR_LIMIT = "limit"
ATTR_PAGE_FROM = "page_from"
ATTR_PAGE_TO = "page_to"

# Upper bound for one topic. Keeps state attributes and LLM context small.
MAX_CONTENT_LENGTH = 16000

# Document search: PDF manuals below /config/<DOCS_DIR>.
DOCS_DIR = "anleitungen"
DOCS_STORAGE_KEY = "home_memory_docs"
DOCS_STORAGE_VERSION = 1
DOCS_SEARCH_LIMIT = 5
DOCS_SEARCH_MAX_LIMIT = 15
DOCS_MAX_READ_PAGES = 5
DOCS_SNIPPET_CHARS = 600
# Upper bound for one action response, so it fits into an assistant's context.
DOCS_MAX_RESPONSE_CHARS = 15000
# A call waits this long for PDFs that are still being read, then answers with
# what is ready. Keeps responses well below typical HTTP gateway timeouts.
DOCS_WAIT_SECONDS = 20
# Fewer visible characters than this in the whole PDF means: no text layer.
DOCS_MIN_TEXT_CHARS = 20
