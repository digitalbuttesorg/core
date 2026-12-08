"""The Plant Ranger integration."""

from aiohttp import ClientError
from plantranger import PlantRangerClient

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    OAuth2TokenRequestError,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    OAuth2Session,
    async_get_config_entry_implementation,
)
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .api import AsyncConfigEntryAuth, async_import_built_in_credential
from .const import DOMAIN
from .coordinator import PlantRangerConfigEntry, PlantRangerCoordinator
from .forwarder import PlantRangerForwarder, pending_store

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Plant Ranger component."""
    await async_import_built_in_credential(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PlantRangerConfigEntry) -> None:
    """Set up Plant Ranger from a config entry."""
    implementation = await async_get_config_entry_implementation(hass, entry)
    auth = AsyncConfigEntryAuth(
        async_get_clientsession(hass), OAuth2Session(hass, entry, implementation)
    )

    try:
        await auth.async_get_access_token()
    except OAuth2TokenRequestReauthError as err:
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="auth_failed"
        ) from err
    except (OAuth2TokenRequestError, ClientError) as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="cannot_connect",
            translation_placeholders={"error": str(err)},
        ) from err

    coordinator = PlantRangerCoordinator(hass, entry, PlantRangerClient(auth))
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator

    forwarder = PlantRangerForwarder(hass, entry, coordinator.client)
    await forwarder.async_load()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    @callback
    def _async_start_forwarder(_: HomeAssistant) -> None:
        """Start forwarding sensor readings."""
        entry.async_on_unload(forwarder.async_start())

    entry.async_on_unload(async_at_started(hass, _async_start_forwarder))


async def _async_update_listener(
    hass: HomeAssistant, entry: PlantRangerConfigEntry
) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(
    hass: HomeAssistant, entry: PlantRangerConfigEntry
) -> None:
    """Unload a config entry."""
    await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)


async def async_remove_entry(
    hass: HomeAssistant, entry: PlantRangerConfigEntry
) -> None:
    """Remove the samples not yet sent."""
    await pending_store(hass, entry.entry_id).async_remove()
