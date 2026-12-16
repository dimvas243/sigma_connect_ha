# File: custom_components/sigma_connect_ha/config_flow.py

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.const import CONF_HOST, CONF_USERNAME, CONF_PASSWORD
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import selector

import aiohttp

from .const import (
    DOMAIN,
    CONF_PARTITION_2_PIN,
    MIN_PARTITION_UPDATE_INTERVAL,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    CONF_RETRY_TOTAL,
    DEFAULT_RETRY_TOTAL,
    CONF_RETRY_BACKOFF_FACTOR,
    DEFAULT_RETRY_BACKOFF_FACTOR,
    CONF_RETRY_ATTEMPTS_FOR_HTML,
    DEFAULT_RETRY_ATTEMPTS_FOR_HTML,
    CONF_MAX_TOTAL_ATTEMPTS,
    DEFAULT_MAX_TOTAL_ATTEMPTS,
    CONF_MAX_ACTION_ATTEMPTS,
    DEFAULT_MAX_ACTION_ATTEMPTS,
    CONF_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    CONF_ENABLE_ANALYTICS,
    DEFAULT_ENABLE_ANALYTICS,
    CONF_PIN,
    CONF_TCP_INTERVAL, DEFAULT_TCP_INTERVAL,
    CONF_PARTITION_1_NAME, CONF_PARTITION_2_NAME,
    CONF_CONNECTION_MODE, MODE_CLOUD, CONF_CLOUD_EMAIL, CONF_CLOUD_PANELS,
)
from .tcp_settings import tcp_interval, entry_option



class SigmaAlarmConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Initial configuration flow for Sigma Alarm."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=["local", "cloud"])

    async def async_step_local(self, user_input=None):
        errors = {}
        if user_input:
            try:
                user_input[CONF_TCP_INTERVAL] = tcp_interval(user_input.get(CONF_TCP_INTERVAL, DEFAULT_TCP_INTERVAL))
            except ValueError:
                errors[CONF_TCP_INTERVAL] = "invalid_tcp_interval"
        if user_input and not errors:
            pin = (user_input.get(CONF_PIN) or "").strip()
            user_input[CONF_PIN] = pin
            return self.async_create_entry(
                title="Sigma Alarm",
                data={
                    CONF_HOST: user_input[CONF_HOST],
                    CONF_USERNAME: user_input[CONF_USERNAME],
                    CONF_PASSWORD: user_input[CONF_PASSWORD],
                    CONF_PIN: pin,
                    "native_tcp": user_input.get("native_tcp", False),
                    "tcp_http_power": user_input.get("tcp_http_power", False),
                    CONF_TCP_INTERVAL: user_input.get(CONF_TCP_INTERVAL, DEFAULT_TCP_INTERVAL),
                    CONF_PARTITION_1_NAME: user_input.get(CONF_PARTITION_1_NAME, "").strip(),
                    CONF_PARTITION_2_NAME: user_input.get(CONF_PARTITION_2_NAME, "").strip(),
                    CONF_PARTITION_2_PIN: user_input.get(CONF_PARTITION_2_PIN, "").strip(),
                },
            )

        data_schema = vol.Schema({
            vol.Required(CONF_HOST): str,
            vol.Optional("native_tcp", default=False): bool,
            vol.Optional("tcp_http_power", default=False): bool,
            vol.Optional(CONF_TCP_INTERVAL, default=DEFAULT_TCP_INTERVAL): vol.All(vol.Coerce(float), vol.Range(min=1.0, max=60.0)),
            vol.Optional(CONF_PARTITION_1_NAME, default=""): str,
            vol.Optional(CONF_PARTITION_2_NAME, default=""): str,
            vol.Required(CONF_USERNAME): str,
            vol.Required(CONF_PASSWORD): str,
            vol.Optional(CONF_PIN, default=""): str,
            vol.Optional(CONF_PARTITION_2_PIN, default=""): str,
        })
        return self.async_show_form(step_id="local", data_schema=data_schema, errors=errors)

    def _occupied_cloud_panels(self, exclude_entry=None):
        return {serial for entry in self._async_current_entries()
                if entry.entry_id != exclude_entry and entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD
                for serial in entry.options.get(CONF_CLOUD_PANELS, entry.data.get(CONF_CLOUD_PANELS, ()))}

    async def async_step_cloud(self, user_input=None):
        from .cloud_dependencies import async_ensure_cloud_dependencies, CloudDependencyError

        errors = {}
        if user_input is not None:
            try:
                await async_ensure_cloud_dependencies(self.hass)
            except CloudDependencyError:
                return self.async_abort(reason="cloud_dependencies")
            from .cloud_client import AuthError, CloudError
            from .cloud_state import StateError
            from .cloud_config import async_discover_account, account_unique_id, panel_choices
            email = user_input[CONF_CLOUD_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            try:
                topology = await async_discover_account(email, password)
            except AuthError:
                errors["base"] = "invalid_auth"
            except (CloudError, StateError, aiohttp.ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(account_unique_id(email))
                self._abort_if_unique_id_configured()
                self._cloud_choices = panel_choices(topology, self._occupied_cloud_panels())
                if not self._cloud_choices:
                    return self.async_abort(reason="no_cloud_panels")
                self._cloud_credentials = {CONF_CLOUD_EMAIL: email, CONF_PASSWORD: password}
                return await self.async_step_cloud_panels()
        schema = vol.Schema({
            vol.Required(CONF_CLOUD_EMAIL): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL)),
            vol.Required(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
        })
        return self.async_show_form(step_id="cloud", data_schema=schema, errors=errors)

    async def async_step_cloud_panels(self, user_input=None):
        from .cloud_config import validate_selection

        errors = {}
        choices = self._cloud_choices
        if user_input is not None:
            try:
                selected = validate_selection(user_input.get(CONF_CLOUD_PANELS), choices)
                if set(selected) & self._occupied_cloud_panels():
                    raise ValueError("Panel already configured")
            except ValueError:
                errors["base"] = "invalid_cloud_panels"
            else:
                data = {**self._cloud_credentials, CONF_CONNECTION_MODE: MODE_CLOUD,
                        CONF_CLOUD_PANELS: selected}
                self._cloud_credentials = {}
                return self.async_create_entry(title="Sigma Cloud", data=data)
        return self.async_show_form(step_id="cloud_panels", data_schema=vol.Schema({
            vol.Required(CONF_CLOUD_PANELS, default=list(choices)): cv.multi_select(choices),
        }), errors=errors)

    async def async_step_reauth(self, entry_data):
        if entry_data.get(CONF_CONNECTION_MODE) != MODE_CLOUD:
            return self.async_abort(reason="reauth_not_supported")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        from .cloud_dependencies import async_ensure_cloud_dependencies, CloudDependencyError
        try:
            await async_ensure_cloud_dependencies(self.hass)
        except CloudDependencyError:
            return self.async_abort(reason="cloud_dependencies")
        from .cloud_client import AuthError, CloudError
        from .cloud_state import StateError
        from .cloud_config import async_discover_account, panel_choices

        entry = self._get_reauth_entry()
        errors = {}
        if user_input is not None:
            try:
                topology = await async_discover_account(entry.data[CONF_CLOUD_EMAIL], user_input[CONF_PASSWORD])
            except AuthError:
                errors["base"] = "invalid_auth"
            except (CloudError, StateError, aiohttp.ClientError, TimeoutError):
                errors["base"] = "cannot_connect"
            else:
                if not set(entry.options.get(CONF_CLOUD_PANELS, entry.data[CONF_CLOUD_PANELS])) <= panel_choices(topology).keys():
                    errors["base"] = "invalid_cloud_panels"
                else:
                    return self.async_update_reload_and_abort(entry, data_updates={
                        CONF_PASSWORD: user_input[CONF_PASSWORD]})
        return self.async_show_form(step_id="reauth_confirm", data_schema=vol.Schema({
            vol.Required(CONF_PASSWORD): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)),
        }), errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        """Options flow for advanced settings."""
        if config_entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD:
            return CloudOptionsFlowHandler(config_entry)
        return OptionsFlowHandler(config_entry)


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Handle options flow for Sigma Alarm integration advanced settings."""

    def __init__(self, config_entry):
        self._entry = config_entry

    async def async_step_init(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                user_input[CONF_TCP_INTERVAL] = tcp_interval(user_input.get(CONF_TCP_INTERVAL, DEFAULT_TCP_INTERVAL))
            except ValueError:
                errors[CONF_TCP_INTERVAL] = "invalid_tcp_interval"
        if user_input is not None and not errors:
            pin = (user_input.get(CONF_PIN) or "").strip()
            user_input[CONF_PIN] = pin
            user_input[CONF_PARTITION_2_PIN] = user_input.get(CONF_PARTITION_2_PIN, "").strip()
            if user_input[CONF_PARTITION_2_PIN] and not user_input.get("native_tcp"):
                user_input[CONF_UPDATE_INTERVAL] = max(
                    float(user_input.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)),
                    MIN_PARTITION_UPDATE_INTERVAL,
                )
            for key in (CONF_PARTITION_1_NAME, CONF_PARTITION_2_NAME):
                user_input[key] = user_input.get(key, "").strip()
            return self.async_create_entry(title="", data=user_input)

        opts = self._entry.options
        schema = vol.Schema({
            vol.Optional("native_tcp", default=opts.get("native_tcp", self._entry.data.get("native_tcp", False))): bool,
            vol.Optional("tcp_http_power", default=entry_option(self._entry, "tcp_http_power", False)): bool,
            vol.Optional(CONF_TCP_INTERVAL, default=entry_option(self._entry, CONF_TCP_INTERVAL, DEFAULT_TCP_INTERVAL)): vol.All(vol.Coerce(float), vol.Range(min=1.0, max=60.0)),
            vol.Optional(CONF_PARTITION_1_NAME, default=entry_option(self._entry, CONF_PARTITION_1_NAME, "")): str,
            vol.Optional(CONF_PARTITION_2_NAME, default=entry_option(self._entry, CONF_PARTITION_2_NAME, "")): str,
            vol.Optional(CONF_PIN, default=opts.get(CONF_PIN, self._entry.data.get(CONF_PIN, ""))): str,
            vol.Optional(CONF_PARTITION_2_PIN, default=opts.get(CONF_PARTITION_2_PIN, self._entry.data.get(CONF_PARTITION_2_PIN, ""))): str,
            vol.Optional(
                CONF_UPDATE_INTERVAL,
                default=opts.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL),
            ): vol.All(vol.Coerce(float), vol.Range(min=1.0)),
            vol.Optional(
                CONF_ENABLE_ANALYTICS,
                default=opts.get(CONF_ENABLE_ANALYTICS, DEFAULT_ENABLE_ANALYTICS),
            ): bool,
        })

        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)


class CloudOptionsFlowHandler(config_entries.OptionsFlow):
    """Re-discover registered panels for an existing account."""

    def __init__(self, config_entry):
        self._entry = config_entry
        self._choices = None

    async def async_step_init(self, user_input=None):
        return await self.async_step_cloud_options(user_input)

    async def async_step_cloud_options(self, user_input=None):
        from .cloud_dependencies import async_ensure_cloud_dependencies, CloudDependencyError
        try:
            await async_ensure_cloud_dependencies(self.hass)
        except CloudDependencyError:
            return self.async_abort(reason="cloud_dependencies")
        from .cloud_client import AuthError, CloudError
        from .cloud_state import StateError
        from .cloud_config import async_discover_account, panel_choices, validate_selection

        errors = {}
        if self._choices is None:
            try:
                topology = await async_discover_account(
                    self._entry.data[CONF_CLOUD_EMAIL], self._entry.data[CONF_PASSWORD])
            except (AuthError, CloudError, StateError, aiohttp.ClientError, TimeoutError):
                return self.async_abort(reason="cannot_connect")
            occupied = {serial for entry in self.hass.config_entries.async_entries(DOMAIN)
                        if entry.entry_id != self._entry.entry_id
                        and entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD
                        for serial in entry.options.get(CONF_CLOUD_PANELS, entry.data.get(CONF_CLOUD_PANELS, ()))}
            self._choices = panel_choices(topology, occupied)
            if not self._choices:
                return self.async_abort(reason="no_cloud_panels")
        if user_input is not None:
            try:
                selected = validate_selection(user_input.get(CONF_CLOUD_PANELS), self._choices)
                occupied = {serial for entry in self.hass.config_entries.async_entries(DOMAIN)
                            if entry.entry_id != self._entry.entry_id
                            and entry.data.get(CONF_CONNECTION_MODE) == MODE_CLOUD
                            for serial in entry.options.get(CONF_CLOUD_PANELS, entry.data.get(CONF_CLOUD_PANELS, ()))}
                if set(selected) & occupied:
                    raise ValueError("Panel already configured")
            except ValueError:
                errors["base"] = "invalid_cloud_panels"
            else:
                return self.async_create_entry(title="", data={CONF_CLOUD_PANELS: selected})
        current = self._entry.options.get(CONF_CLOUD_PANELS, self._entry.data[CONF_CLOUD_PANELS])
        return self.async_show_form(step_id="cloud_options", data_schema=vol.Schema({
            vol.Required(CONF_CLOUD_PANELS, default=[s for s in current if s in self._choices]):
                cv.multi_select(self._choices),
        }), errors=errors)
