"""Exercise bootstrap routing with simulated coordinators and device registry."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from custom_components.sigma_connect_ha import async_setup, async_setup_entry, async_unload_entry
from custom_components.sigma_connect_ha.const import DOMAIN


@pytest.fixture
def bootstrap(mock_hass, mock_config_entry):
    mock_hass.config_entries.async_forward_entry_setups = AsyncMock()
    mock_hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
    with patch("homeassistant.loader.async_get_integration", new=AsyncMock(return_value=SimpleNamespace(manifest={"version": "1.1.3"}))), \
         patch("custom_components.sigma_connect_ha.dr.async_get") as registry, \
         patch("custom_components.sigma_connect_ha.tcp_coordinator.SigmaTcpCoordinator") as tcp, \
         patch("custom_components.sigma_connect_ha.SigmaCoordinator") as http:
        c = tcp.return_value
        c.native_tcp = True
        c.partition_ids = ("1", "2")
        c.client.version = "10.3"
        c.async_start = AsyncMock()
        c.async_stop = AsyncMock()
        http.return_value.native_tcp = False
        http.return_value.client._config = {}
        http.return_value.async_config_entry_first_refresh = AsyncMock()
        http.return_value.async_stop = AsyncMock()
        yield mock_hass, mock_config_entry, c, http.return_value, registry.return_value


@pytest.mark.asyncio
async def test_setup_and_unload_tcp(bootstrap):
    hass, entry, c, _, registry = bootstrap
    entry.options["native_tcp"] = True
    assert await async_setup_entry(hass, entry)
    c.async_start.assert_awaited_once()
    c.async_begin_polling.assert_called_once()
    entry.add_update_listener.assert_called_once()
    entry.async_on_unload.assert_called_once()
    assert registry.async_get_or_create.call_count == 3
    assert registry.async_get_or_create.call_args_list[0].kwargs["sw_version"] == "10.3"
    assert hass.data[DOMAIN][entry.entry_id]["coordinator"] is c
    platforms = ["sensor", "alarm_control_panel", "switch", "binary_sensor"]
    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(entry, platforms)
    hass.config_entries.async_unload_platforms.return_value = False
    assert not await async_unload_entry(hass, entry)
    c.async_stop.assert_not_awaited()
    hass.config_entries.async_unload_platforms.return_value = True
    assert await async_unload_entry(hass, entry)
    c.async_stop.assert_awaited_once()
    assert entry.entry_id not in hass.data[DOMAIN]


@pytest.mark.asyncio
async def test_setup_http_default(bootstrap):
    hass, entry, c, http, registry = bootstrap
    assert await async_setup_entry(hass, entry)
    http.async_config_entry_first_refresh.assert_awaited_once()
    assert http.client._config["version"] == "1.1.3"
    c.async_start.assert_not_awaited()
    registry.async_get_or_create.assert_called_once()
    hass.config_entries.async_forward_entry_setups.assert_awaited_once_with(entry, ["sensor", "alarm_control_panel"])
    assert await async_unload_entry(hass, entry)
    http.async_stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_forward_failure_stops_tcp(bootstrap):
    hass, entry, c, _, _ = bootstrap
    entry.data["native_tcp"] = True
    hass.config_entries.async_forward_entry_setups.side_effect = RuntimeError("platform failure")
    with pytest.raises(RuntimeError):
        await async_setup_entry(hass, entry)
    c.async_stop.assert_awaited_once()
    c.async_begin_polling.assert_not_called()
    assert entry.entry_id not in hass.data[DOMAIN]


@pytest.mark.asyncio
async def test_domain_setup_registers_history(mock_hass):
    mock_hass.services.has_service.return_value = False
    assert await async_setup(mock_hass, {})
    mock_hass.services.async_register.assert_called_once()


@pytest.mark.asyncio
async def test_options_listener_reloads_entry(bootstrap):
    hass, entry, c, _, _ = bootstrap
    entry.options["native_tcp"] = True
    hass.config_entries.async_reload = AsyncMock(return_value=True)
    assert await async_setup_entry(hass, entry)
    listener = entry.add_update_listener.call_args.args[0]
    await listener(hass, entry)
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)
    await async_unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_modern_parent_device_link(bootstrap, monkeypatch):
    from homeassistant.helpers import device_registry as dr
    hass, entry, c, _, registry = bootstrap
    monkeypatch.setattr(dr.DeviceInfo, "__annotations__", {"via_device_id": str})
    registry.async_get_or_create.return_value.id = "parent-registry-id"
    entry.options["native_tcp"] = True
    assert await async_setup_entry(hass, entry)
    try:
        assert c.parent_device_id == "parent-registry-id"
        for call in registry.async_get_or_create.call_args_list[1:]:
            assert call.kwargs["via_device_id"] == "parent-registry-id"
            assert "via_device" not in call.kwargs
    finally:
        await async_unload_entry(hass, entry)
