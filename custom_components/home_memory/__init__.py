"""Home Memory: persistent, topic-based knowledge about a home for AI assistants."""

from __future__ import annotations

import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .const import (
    ATTR_CONTENT,
    ATTR_DOC,
    ATTR_LIMIT,
    ATTR_PAGE_FROM,
    ATTR_PAGE_TO,
    ATTR_QUERY,
    ATTR_REFS,
    ATTR_TEXT,
    ATTR_TITLE,
    ATTR_TOPIC,
    DOCS_SEARCH_LIMIT,
    DOCS_SEARCH_MAX_LIMIT,
    DOMAIN,
    SERVICE_APPEND,
    SERVICE_DELETE,
    SERVICE_LIST_DOCS,
    SERVICE_READ_DOC,
    SERVICE_RESTORE,
    SERVICE_SEARCH_DOCS,
    SERVICE_SET,
)
from .docs import DocLibrary
from .store import MemoryStore

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type HomeMemoryConfigEntry = ConfigEntry[MemoryStore]

SET_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_TOPIC): cv.string,
        vol.Required(ATTR_CONTENT): cv.string,
        vol.Optional(ATTR_REFS): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_TITLE): cv.string,
    }
)
APPEND_SCHEMA = vol.Schema(
    {vol.Required(ATTR_TOPIC): cv.string, vol.Required(ATTR_TEXT): cv.string}
)
TOPIC_SCHEMA = vol.Schema({vol.Required(ATTR_TOPIC): cv.string})

PAGE = vol.All(vol.Coerce(int), vol.Range(min=1))
LIST_DOCS_SCHEMA = vol.Schema({})
SEARCH_DOCS_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_QUERY): cv.string,
        vol.Optional(ATTR_DOC): cv.string,
        vol.Optional(ATTR_LIMIT, default=DOCS_SEARCH_LIMIT): vol.All(
            vol.Coerce(int), vol.Clamp(min=1, max=DOCS_SEARCH_MAX_LIMIT)
        ),
    }
)
READ_DOC_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DOC): cv.string,
        vol.Required(ATTR_PAGE_FROM): PAGE,
        vol.Optional(ATTR_PAGE_TO): PAGE,
    }
)


def _store(hass: HomeAssistant) -> MemoryStore:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise vol.Invalid("Home Memory is not set up")
    return entries[0].runtime_data


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the services once, independent of the config entry."""

    async def handle_set(call: ServiceCall) -> ServiceResponse:
        slug = await _store(hass).async_set(
            call.data[ATTR_TOPIC],
            call.data[ATTR_CONTENT],
            call.data.get(ATTR_REFS),
            call.data.get(ATTR_TITLE),
        )
        return {"topic": slug, "entity_id": f"sensor.{DOMAIN}_{slug}"}

    async def handle_append(call: ServiceCall) -> ServiceResponse:
        slug = await _store(hass).async_append(call.data[ATTR_TOPIC], call.data[ATTR_TEXT])
        return {"topic": slug}

    async def handle_delete(call: ServiceCall) -> ServiceResponse:
        slug = await _store(hass).async_delete(call.data[ATTR_TOPIC])
        return {"topic": slug}

    async def handle_restore(call: ServiceCall) -> ServiceResponse:
        slug = await _store(hass).async_restore(call.data[ATTR_TOPIC])
        return {"topic": slug}

    for name, handler, schema in (
        (SERVICE_SET, handle_set, SET_SCHEMA),
        (SERVICE_APPEND, handle_append, APPEND_SCHEMA),
        (SERVICE_DELETE, handle_delete, TOPIC_SCHEMA),
        (SERVICE_RESTORE, handle_restore, TOPIC_SCHEMA),
    ):
        hass.services.async_register(
            DOMAIN, name, handler, schema=schema, supports_response=SupportsResponse.OPTIONAL
        )

    # Document search works on files only and does not need the config entry's store.
    docs = DocLibrary(hass)

    async def _warm_up(hass: HomeAssistant) -> None:
        # Reading PDFs can take minutes; do it once HA runs, not in the first call.
        hass.async_create_background_task(docs.async_warm_up(), f"{DOMAIN} docs warm-up")

    async_at_started(hass, _warm_up)

    async def handle_list_docs(call: ServiceCall) -> ServiceResponse:
        return await docs.async_list()

    async def handle_search_docs(call: ServiceCall) -> ServiceResponse:
        return await docs.async_search(
            call.data[ATTR_QUERY], call.data.get(ATTR_DOC), call.data[ATTR_LIMIT]
        )

    async def handle_read_doc(call: ServiceCall) -> ServiceResponse:
        return await docs.async_read(
            call.data[ATTR_DOC], call.data[ATTR_PAGE_FROM], call.data.get(ATTR_PAGE_TO)
        )

    for name, handler, schema in (
        (SERVICE_LIST_DOCS, handle_list_docs, LIST_DOCS_SCHEMA),
        (SERVICE_SEARCH_DOCS, handle_search_docs, SEARCH_DOCS_SCHEMA),
        (SERVICE_READ_DOC, handle_read_doc, READ_DOC_SCHEMA),
    ):
        hass.services.async_register(
            DOMAIN, name, handler, schema=schema, supports_response=SupportsResponse.ONLY
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: HomeMemoryConfigEntry) -> bool:
    store = MemoryStore(hass)
    await store.async_load()
    entry.runtime_data = store
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Expose the memory as an LLM API, so Assist and the official MCP server can use it.
    try:
        from .llm_api import async_register_llm_api

        entry.async_on_unload(async_register_llm_api(hass, store))
    except Exception:  # noqa: BLE001 - optional feature, never block setup
        _LOGGER.warning("Home Memory: LLM API could not be registered", exc_info=True)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HomeMemoryConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
