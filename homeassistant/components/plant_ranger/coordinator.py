"""Coordinator for the Plant Ranger integration."""

from dataclasses import replace
import logging
from typing import override

from plantranger import (
    BridgeSummary,
    PlantRangerAuthError,
    PlantRangerClient,
    PlantRangerError,
    PlantRangerForbiddenError,
    PlantSummary,
)

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import CONF_ENABLE_DEMO, DEMO_PLANT_NAME, DOMAIN, SCAN_INTERVAL
from .helpers import get_demo_mac, get_demo_readings

_LOGGER = logging.getLogger(__name__)

type PlantRangerConfigEntry = ConfigEntry[PlantRangerCoordinator]


class PlantRangerCoordinator(DataUpdateCoordinator[dict[str, PlantSummary]]):
    """Poll every team the account can see and flatten it to plants by id."""

    config_entry: PlantRangerConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PlantRangerConfigEntry,
        client: PlantRangerClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name="Plant Ranger",
            update_interval=SCAN_INTERVAL,
        )
        self.client = client
        self.bridges: dict[str, BridgeSummary] = {}
        self._known_devices: set[str] = set()

    @override
    async def _async_update_data(self) -> dict[str, PlantSummary]:
        """Fetch the current plant and bridge summaries."""
        try:
            teams = await self.client.get_teams()
            details = [await self.client.get_team(team.id) for team in teams]
        except PlantRangerAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except PlantRangerError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err

        plants = {plant.id: plant for team in details for plant in team.plants}
        self.bridges = {
            bridge.id: bridge for team in details for bridge in team.bridges
        }

        if self.config_entry.options.get(CONF_ENABLE_DEMO):
            demo_mac = get_demo_mac(self.config_entry)
            if not any(plant.mac_address == demo_mac for plant in plants.values()):
                if plant := await self._async_create_demo_plant(demo_mac):
                    plants[plant.id] = plant

        self._async_remove_stale_devices(set(plants) | set(self.bridges))
        return plants

    async def _async_create_demo_plant(self, mac: str) -> PlantSummary | None:
        """Build a fake plant so the integration can be exercised without hardware."""
        try:
            plant = await self.client.register_sensor(
                self.config_entry.unique_id, mac, DEMO_PLANT_NAME
            )
        except PlantRangerForbiddenError as err:
            _LOGGER.warning("Could not create the demo plant: %s", err)
        except PlantRangerAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except PlantRangerError as err:
            _LOGGER.warning("Could not create the demo plant: %s", err)
        else:
            readings = get_demo_readings()
            signal_strength = readings.pop("rssi")
            return replace(plant, signal_strength=signal_strength, **readings)
        return None

    def _async_remove_stale_devices(self, current: set[str]) -> None:
        """Drop devices for plants and bridges the account no longer has."""
        if removed := self._known_devices - current:
            device_registry = dr.async_get(self.hass)
            for device_id in removed:
                if device := device_registry.async_get_device_by_identifier(
                    (DOMAIN, device_id), self.config_entry.entry_id
                ):
                    device_registry.async_remove_device(device.id)
        self._known_devices = current
