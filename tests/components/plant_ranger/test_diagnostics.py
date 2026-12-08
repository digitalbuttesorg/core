"""Test the Plant Ranger diagnostics."""

import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant.typing import ClientSessionGenerator
from syrupy.assertion import SnapshotAssertion
from syrupy.filters import props

from homeassistant.components.plant_ranger.const import (
    CONF_PLANT_ID,
    SUBENTRY_TYPE_PLANT,
)
from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_MAC
from homeassistant.core import HomeAssistant

from . import setup_integration


@pytest.mark.usefixtures("mock_client")
async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    mock_config_entry: MockConfigEntry,
    snapshot: SnapshotAssertion,
) -> None:
    """Test config entry diagnostics."""
    mock_config_entry.add_to_hass(hass)
    hass.config_entries.async_add_subentry(
        mock_config_entry,
        ConfigSubentry(
            data={CONF_MAC: "AA:BB:CC:DD:EE:01", CONF_PLANT_ID: "plant-1"},
            subentry_id="01J0000000000000000000SENSR",
            subentry_type=SUBENTRY_TYPE_PLANT,
            title="Monstera",
            unique_id="plant-1",
        ),
    )
    await setup_integration(hass, mock_config_entry)

    assert await get_diagnostics_for_config_entry(
        hass, hass_client, mock_config_entry
    ) == snapshot(exclude=props("created_at", "modified_at"))
