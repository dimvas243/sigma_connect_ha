"""On-demand history retrieval, independent of cached partition history sensors."""
from dataclasses import asdict
from datetime import date

import voluptuous as vol
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN

SERVICE = "get_history"
SCHEMA = vol.Schema({
    vol.Optional("config_entry_id"): cv.string,
    vol.Required("partition"): vol.All(vol.Coerce(int), vol.Range(min=1, max=2)),
    vol.Required("kind"): vol.In(("events", "actions")),
    vol.Optional("start", default=1): vol.All(vol.Coerce(int), vol.Range(min=1, max=100000)),
    vol.Optional("date"): cv.string,
})


def async_register_history(hass):
    if hass.services.has_service(DOMAIN, SERVICE):
        return

    async def handle(call):
        entries = {
            key: value["coordinator"]
            for key, value in hass.data.get(DOMAIN, {}).items()
            if getattr(value.get("coordinator"), "native_tcp", False) is True
        }
        entry_id = call.data.get("config_entry_id")
        if entry_id is None and len(entries) == 1:
            entry_id = next(iter(entries))
        if entry_id not in entries:
            raise HomeAssistantError("Select an active native TCP config entry")
        day = None
        if "date" in call.data:
            try:
                day = date.fromisoformat(call.data["date"])
            except ValueError as exc:
                raise HomeAssistantError("Use date format YYYY-MM-DD") from exc
            if call.data["start"] != 1:
                raise HomeAssistantError("Date queries cannot include a start index")
        page = await entries[entry_id].async_history(
            call.data["partition"], call.data["kind"],
            start=call.data["start"], day=day,
        )
        return {
            "partition": call.data["partition"], "kind": call.data["kind"],
            "has_more": page.has_more,
            "records": [asdict(record) for record in page.records],
        }

    hass.services.async_register(
        DOMAIN, SERVICE, handle, schema=SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
