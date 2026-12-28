"""Long-term statistics of deleted systems and planes.

Home Assistant keeps the statistics of deleted entities, and its delete dialog
cannot show a text of ours. So deleting a system or plane raises a warning under
Repairs; the statistics are deleted when the user confirms it there. If a new
system or plane gets the same entity ids before that, they are deleted at that
moment, so that old and new values never mix.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import get_metadata
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.helpers.singleton import singleton
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.ulid import ulid_now

from .const import DOMAIN

ISSUE_PREFIX = "deleted_"


class DeletedStatistics:
    """Remembers which statistics are left and deletes them."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store[dict[str, dict[str, Any]]] = Store(hass, 1, f"{DOMAIN}.deleted")
        # id → name, statistic ids, time of deletion, confirmed by the user
        self.items: dict[str, dict[str, Any]] = {}

    async def async_load(self) -> None:
        self.items = await self._store.async_load() or {}
        for key, item in list(self.items.items()):
            if item["confirmed"]:
                # Again: the last minutes were compiled after the user confirmed.
                self._clear(item["ids"])
                del self.items[key]
            else:
                self._warn(key)
        await self._store.async_save(self.items)

    async def async_add(self, name: str, entity_ids: list[str]) -> None:
        """A system or plane with these entities was deleted."""
        if not entity_ids or "recorder" not in self.hass.config.components:
            return
        found = await get_instance(self.hass).async_add_executor_job(
            lambda: get_metadata(self.hass, statistic_ids=set(entity_ids))
        )
        if not found:
            return
        key = ulid_now()
        self.items[key] = {
            "name": name, "ids": sorted(found), "deleted": dt_util.utcnow().timestamp(), "confirmed": False,
        }
        self._warn(key)
        await self._store.async_save(self.items)

    async def async_confirm(self, key: str) -> None:
        """The user wants the statistics deleted."""
        if (item := self.items.get(key)) is None:
            return
        self._clear(item["ids"])
        item["confirmed"] = True
        await self._store.async_save(self.items)

    async def async_claim(self, entry: ConfigEntry) -> None:
        """This entry's entities are set up: old statistics under their ids go."""
        own = {
            e.entity_id: e.created_at.timestamp()
            for e in er.async_entries_for_config_entry(er.async_get(self.hass), entry.entry_id)
            # entities of a plane deleted just now can still be registered
            if e.config_subentry_id is None or e.config_subentry_id in entry.subentries
        }
        changed = False
        for key, item in list(self.items.items()):
            if not (taken := own.keys() & set(item["ids"])):
                continue
            changed = True
            old = [i for i in taken if own[i] >= item["deleted"]]
            if old and "recorder" in self.hass.config.components:
                get_instance(self.hass).async_clear_statistics(old)
            item["ids"] = [i for i in item["ids"] if i not in taken]
            if not item["ids"]:
                del self.items[key]
                ir.async_delete_issue(self.hass, DOMAIN, f"{ISSUE_PREFIX}{key}")
            elif not item["confirmed"]:
                self._warn(key)  # with the new number of sensors
        if changed:
            await self._store.async_save(self.items)

    @callback
    def _clear(self, statistic_ids: list[str]) -> None:
        """Delete statistics, except of ids that another entity uses by now."""
        if "recorder" not in self.hass.config.components:
            return
        reg = er.async_get(self.hass)
        if free := [i for i in statistic_ids if reg.async_get(i) is None and self.hass.states.get(i) is None]:
            get_instance(self.hass).async_clear_statistics(free)

    @callback
    def _warn(self, key: str) -> None:
        item = self.items[key]
        ir.async_create_issue(
            self.hass, DOMAIN, f"{ISSUE_PREFIX}{key}",
            data={"key": key},
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="deleted_statistics",
            translation_placeholders={"name": item["name"], "count": str(len(item["ids"]))},
        )


@singleton(f"{DOMAIN}_deleted")
async def async_get_deleted(hass: HomeAssistant) -> DeletedStatistics:
    deleted = DeletedStatistics(hass)
    await deleted.async_load()
    return deleted
