"""Exercise the registered history handler without contacting a panel."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from custom_components.sigma_connect_ha.const import DOMAIN
from custom_components.sigma_connect_ha.history_service import async_register_history, SCHEMA
from custom_components.sigma_connect_ha.tcp_client import HistoryPage, HistoryRecord


@pytest.fixture
def history(mock_hass):
    mock_hass.services.has_service.return_value = False
    async_register_history(mock_hass)
    args, kwargs = mock_hass.services.async_register.call_args
    assert args[:2] == (DOMAIN, "get_history")
    assert kwargs["supports_response"] == SupportsResponse.ONLY
    c = SimpleNamespace(native_tcp=True, async_history=AsyncMock(return_value=HistoryPage(
        (HistoryRecord(1, "2026-11-27T21:37:00", 2, 42, "BYPASS"),), True)))
    mock_hass.data[DOMAIN] = {"tcp": {"coordinator": c}, "http": {"coordinator": SimpleNamespace(native_tcp=False)}}
    return mock_hass, c, args[2]


@pytest.mark.asyncio
async def test_history_response(history):
    _, c, handler = history
    response = await handler(SimpleNamespace(data=SCHEMA({"partition": 2, "kind": "actions"})))
    c.async_history.assert_awaited_once_with(2, "actions", start=1, day=None)
    assert response == {"partition": 2, "kind": "actions", "has_more": True, "records": [
        {"index": 1, "panel_time": "2026-11-27T21:37:00", "partition": 2, "icon": 42, "description": "BYPASS"}
    ]}


@pytest.mark.asyncio
async def test_date_and_selection(history):
    hass, c, handler = history
    data = {"partition": 2, "kind": "events", "config_entry_id": "tcp"}
    await handler(SimpleNamespace(data=SCHEMA({**data, "date": "2026-11-27"})))
    c.async_history.assert_awaited_with(2, "events", start=1, day=date(2026, 11, 27))
    for changes in ({"date": "invalid"}, {"date": "2026-11-27", "start": 2}, {"config_entry_id": "http"}):
        with pytest.raises(HomeAssistantError):
            await handler(SimpleNamespace(data=SCHEMA({**data, **changes})))
    hass.data[DOMAIN]["second"] = {"coordinator": c}
    with pytest.raises(HomeAssistantError):
        await handler(SimpleNamespace(data=SCHEMA({"partition": 1, "kind": "events"})))


def test_register_only_once(history):
    hass, _, _ = history
    hass.services.has_service.return_value = True
    async_register_history(hass)
    hass.services.async_register.assert_called_once()
