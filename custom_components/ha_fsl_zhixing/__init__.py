"""The FSL integration."""

from collections.abc import Callable
import logging

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_ENTITY_ID,
    CONF_HOST,
    CONF_PORT,
    Platform,
)
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .const import (
    CONF_CLIENT_MAC,
    CONF_GATEWAY_MAC,
    DEFAULT_CLIENT_MAC,
    DEFAULT_UDP_PORT,
    DOMAIN,
    GROUP_ACTION_TURN_OFF,
    GROUP_ACTION_TURN_ON,
    MAX_KELVIN,
    MIN_KELVIN,
    SERVICE_GROUP_CONTROL,
    SERVICE_RELOAD_DEVICES,
)
from .coordinator import FSLDataUpdateCoordinator
from .llm_api import async_execute_group_control, async_register_llm_api
from .transport import FSLTransportError

_LOGGER = logging.getLogger(__name__)

type FSLConfigEntry = ConfigEntry[FSLDataUpdateCoordinator]

PLATFORMS = [Platform.LIGHT, Platform.SCENE]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
ATTR_ENTRY_ID = "entry_id"
ATTR_ACTION = "action"
ATTR_SHORT_ADDRS = "short_addrs"
ATTR_BRIGHTNESS = "brightness"
ATTR_BRIGHTNESS_PCT = "brightness_pct"
ATTR_COLOR_TEMP_KELVIN = "color_temp_kelvin"
ATTR_RGB_COLOR = "rgb_color"
ATTR_TRANSITION = "transition"
_DATA_LLM_UNSUB = "llm_unsub"

RELOAD_DEVICES_SCHEMA = vol.Schema({vol.Optional(ATTR_ENTRY_ID): str})
GROUP_CONTROL_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ACTION): vol.In(
            [GROUP_ACTION_TURN_ON, GROUP_ACTION_TURN_OFF]
        ),
        vol.Optional(ATTR_ENTITY_ID): cv.entity_ids,
        vol.Optional(ATTR_AREA_ID): vol.All(cv.ensure_list, [cv.string]),
        vol.Optional(ATTR_SHORT_ADDRS): vol.All(
            cv.ensure_list,
            [vol.All(vol.Coerce(int), vol.Range(min=1, max=0xFFFF))],
        ),
        vol.Optional(ATTR_BRIGHTNESS): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=255)
        ),
        vol.Optional(ATTR_BRIGHTNESS_PCT): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=100)
        ),
        vol.Optional(ATTR_COLOR_TEMP_KELVIN): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_KELVIN, max=MAX_KELVIN)
        ),
        vol.Optional(ATTR_RGB_COLOR): vol.All(
            [vol.All(vol.Coerce(int), vol.Range(min=0, max=255))],
            vol.Length(min=3, max=3),
        ),
        vol.Optional(ATTR_TRANSITION): vol.All(vol.Coerce(float), vol.Range(min=0)),
        vol.Optional(ATTR_ENTRY_ID): str,
    }
)


def _async_register_services(hass: HomeAssistant) -> None:
    """Register FSL domain services once."""
    if not hass.services.has_service(DOMAIN, SERVICE_RELOAD_DEVICES):

        async def _async_handle_reload_devices(call: ServiceCall) -> None:
            entry_id: str | None = call.data.get(ATTR_ENTRY_ID)
            if entry_id is not None:
                entry = hass.config_entries.async_get_entry(entry_id)
                if (
                    entry is None
                    or entry.domain != DOMAIN
                    or entry.state is not ConfigEntryState.LOADED
                ):
                    raise ServiceValidationError(
                        f"FSL config entry {entry_id} is not loaded"
                    )
                entries = [entry]
            else:
                entries = hass.config_entries.async_loaded_entries(DOMAIN)

            for entry in entries:
                coordinator: FSLDataUpdateCoordinator = entry.runtime_data
                try:
                    await coordinator.async_sync_manifest()
                except FSLTransportError as err:
                    raise HomeAssistantError(
                        f"Failed to reload FSL devices for {entry.title}: {err}"
                    ) from err
                try:
                    await coordinator.async_poll_device_statuses(schedule_retry=True)
                except FSLTransportError as err:
                    _LOGGER.debug("Post-reload Type 17 poll failed: %s", err)

        hass.services.async_register(
            DOMAIN,
            SERVICE_RELOAD_DEVICES,
            _async_handle_reload_devices,
            schema=RELOAD_DEVICES_SCHEMA,
        )

    if not hass.services.has_service(DOMAIN, SERVICE_GROUP_CONTROL):

        async def _async_handle_group_control(call: ServiceCall) -> ServiceResponse:
            return await async_execute_group_control(
                hass,
                action=call.data[ATTR_ACTION],
                entity_ids=call.data.get(ATTR_ENTITY_ID),
                area_ids=call.data.get(ATTR_AREA_ID),
                short_addrs=call.data.get(ATTR_SHORT_ADDRS),
                brightness=call.data.get(ATTR_BRIGHTNESS),
                brightness_pct=call.data.get(ATTR_BRIGHTNESS_PCT),
                color_temp_kelvin=call.data.get(ATTR_COLOR_TEMP_KELVIN),
                rgb_color=call.data.get(ATTR_RGB_COLOR),
                transition=call.data.get(ATTR_TRANSITION),
                entry_id=call.data.get(ATTR_ENTRY_ID),
            )

        hass.services.async_register(
            DOMAIN,
            SERVICE_GROUP_CONTROL,
            _async_handle_group_control,
            schema=GROUP_CONTROL_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )


def _async_ensure_llm_api(hass: HomeAssistant) -> None:
    """Register the FSL LLM API once while at least one FSL entry is loaded."""
    domain_data: dict[str, Callable[[], None]] = hass.data.setdefault(DOMAIN, {})
    if _DATA_LLM_UNSUB not in domain_data:
        domain_data[_DATA_LLM_UNSUB] = async_register_llm_api(hass)


def _async_maybe_unregister_llm_api(hass: HomeAssistant, unloading_entry_id: str) -> None:
    """Unregister the FSL LLM API when the last FSL entry unloads."""
    remaining = [
        entry
        for entry in hass.config_entries.async_loaded_entries(DOMAIN)
        if entry.entry_id != unloading_entry_id
    ]
    if remaining:
        return
    domain_data: dict[str, Callable[[], None]] | None = hass.data.get(DOMAIN)
    if domain_data and (unsub := domain_data.pop(_DATA_LLM_UNSUB, None)) is not None:
        unsub()


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up FSL domain services."""
    _async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: FSLConfigEntry) -> bool:
    """Set up FSL from a config entry."""
    _async_register_services(hass)
    coordinator = FSLDataUpdateCoordinator(
        hass,
        entry,
        async_get_clientsession(hass),
    )
    await coordinator.async_start()
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.async_refresh_area_groups()
    _async_ensure_llm_api(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: FSLConfigEntry) -> bool:
    """Unload an FSL config entry and shut down its UDP session."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        await entry.runtime_data.async_shutdown()
        _async_maybe_unregister_llm_api(hass, entry.entry_id)
    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate FSL config entries to version 2 (local UDP gateway)."""
    if config_entry.version > 2:
        return False
    if config_entry.version == 1:
        if CONF_HOST not in config_entry.data:
            _LOGGER.warning(
                "Legacy v1 FSL cloud config entry %s cannot be migrated automatically "
                "without a local gateway host; please remove and re-add FSL",
                config_entry.entry_id,
            )
            return False
        new_data = {
            CONF_HOST: config_entry.data[CONF_HOST],
            CONF_PORT: int(config_entry.data.get(CONF_PORT, DEFAULT_UDP_PORT)),
            CONF_CLIENT_MAC: config_entry.data.get(CONF_CLIENT_MAC, DEFAULT_CLIENT_MAC),
            CONF_GATEWAY_MAC: config_entry.data.get(CONF_GATEWAY_MAC, ""),
        }
        hass.config_entries.async_update_entry(config_entry, data=new_data, version=2)
    return True
