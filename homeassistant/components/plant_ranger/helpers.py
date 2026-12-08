"""Helpers for the Plant Ranger integration."""

import hashlib
import random

from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import BTHOME_DOMAIN


def get_demo_mac(entry: ConfigEntry) -> str:
    """Return the locally administered MAC address of an entry's demo plant."""
    assert entry.unique_id
    digest = hashlib.sha256(entry.unique_id.encode()).digest()
    return (b"\x02" + digest[:5]).hex(":").upper()


def get_demo_readings() -> dict[str, float]:
    """Return random readings for the demo plant, keyed by sample field."""

    def jitter(base: float, variance: float, low: float, high: float) -> float:
        value = base + random.uniform(-variance / 2, variance / 2)
        return round(min(max(value, low), high), 1)

    return {
        "battery": jitter(85.0, 4.0, 0, 100),
        "conductivity": jitter(900.0, 100.0, 0, 5000),
        "humidity": jitter(65.0, 10.0, 0, 100),
        "light": jitter(500.0, 200.0, 0, 100000),
        "moisture": jitter(45.0, 5.0, 0, 100),
        "rssi": jitter(-62.0, 6.0, -120, 0),
        "temperature": jitter(22.0, 3.0, -50, 60),
    }


def get_bluetooth_mac(device: dr.DeviceEntry) -> str | None:
    """Return the Bluetooth MAC address of a device."""
    return next(
        (
            connection_id
            for connection_type, connection_id in device.connections
            if connection_type == dr.CONNECTION_BLUETOOTH
        ),
        None,
    )


@callback
def async_get_bthome_plant_devices(hass: HomeAssistant) -> dict[str, dr.DeviceEntry]:
    """Return enabled BTHome devices that have a soil moisture sensor, keyed by MAC."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    devices: dict[str, dr.DeviceEntry] = {}

    for entry in hass.config_entries.async_entries(BTHOME_DOMAIN):
        for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            if (
                entity.domain == Platform.SENSOR
                and entity.device_id is not None
                and (entity.device_class or entity.original_device_class)
                == SensorDeviceClass.MOISTURE
                and (
                    device := dev_reg.async_get(
                        entity.device_id, include_child_devices=False
                    )
                )
                and not device.disabled
                and (mac := get_bluetooth_mac(device))
            ):
                devices[mac] = device

    return devices
