"""Forward BTHome sensor readings to Plant Ranger."""

from datetime import datetime, timedelta
from itertools import batched
import logging
from typing import Final

from aiohttp import ClientError
from plantranger import (
    REJECT_REASON_NOT_IN_TEAM,
    PlantRangerAuthError,
    PlantRangerClient,
    PlantRangerError,
    Sample,
)

from homeassistant.components import bluetooth
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_MAC,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    Platform,
    UnitOfConductivity,
    UnitOfTemperature,
)
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import (
    OAuth2TokenRequestError,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    ConductivityConverter,
    TemperatureConverter,
)

from .const import BTHOME_DOMAIN, CONF_ENABLE_DEMO, FORWARD_INTERVAL, MAX_SAMPLES
from .coordinator import PlantRangerConfigEntry
from .helpers import get_demo_mac, get_demo_readings

_LOGGER = logging.getLogger(__name__)

SAMPLE_FIELDS: Final[dict[str | None, str]] = {
    SensorDeviceClass.BATTERY: "battery",
    SensorDeviceClass.CONDUCTIVITY: "conductivity",
    SensorDeviceClass.HUMIDITY: "humidity",
    SensorDeviceClass.ILLUMINANCE: "light",
    SensorDeviceClass.MOISTURE: "moisture",
    SensorDeviceClass.TEMPERATURE: "temperature",
}

SAMPLE_UNITS: Final[dict[str, tuple[type[BaseUnitConverter], str]]] = {
    "conductivity": (ConductivityConverter, UnitOfConductivity.MICROSIEMENS_PER_CM),
    "temperature": (TemperatureConverter, UnitOfTemperature.CELSIUS),
}


class PlantRangerForwarder:
    """Send the latest reading of each linked BTHome sensor to Plant Ranger."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: PlantRangerConfigEntry,
        client: PlantRangerClient,
    ) -> None:
        """Initialize the forwarder."""
        self.hass = hass
        self.config_entry = config_entry
        self.client = client
        self._last_heard: dict[str, float] = {}
        self._rejected: dict[str, str] = {}
        self._unavailable_logged = False

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start sending readings heard from now on."""
        for subentry in self.config_entry.subentries.values():
            mac = subentry.data[CONF_MAC]
            if info := self._async_last_service_info(mac):
                self._last_heard[mac] = info.time

        return async_track_time_interval(self.hass, self._async_send, FORWARD_INTERVAL)

    @callback
    def _async_last_service_info(
        self, mac: str
    ) -> bluetooth.BluetoothServiceInfoBleak | None:
        """Return the last advertisement heard from a sensor."""
        if bluetooth.DOMAIN not in self.hass.config.components:
            return None
        return bluetooth.async_last_service_info(self.hass, mac, connectable=False)

    @callback
    def _async_readings(self, mac: str) -> dict[str, float]:
        """Return a sensor's current values, keyed by sample field."""
        readings: dict[str, float] = {}
        if (
            entry := self.hass.config_entries.async_entry_for_domain_unique_id(
                BTHOME_DOMAIN, mac
            )
        ) is None or (
            device := dr.async_get(self.hass).async_get_device_by_connection(
                (dr.CONNECTION_BLUETOOTH, mac), entry.entry_id
            )
        ) is None:
            return readings
        for entity in er.async_entries_for_device(er.async_get(self.hass), device.id):
            if (
                entity.domain != Platform.SENSOR
                or (
                    field := SAMPLE_FIELDS.get(
                        entity.device_class or entity.original_device_class
                    )
                )
                is None
            ):
                continue
            state = self.hass.states.get(entity.entity_id)
            if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                continue
            try:
                value = float(state.state)
            except ValueError:
                continue
            if field in SAMPLE_UNITS:
                converter, unit = SAMPLE_UNITS[field]
                state_unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
                if state_unit not in converter.VALID_UNITS:
                    continue
                value = converter.convert(value, state_unit, unit)
            readings[field] = value
        return readings

    async def _async_send(self, _: datetime) -> None:
        """Send a reading for each sensor heard since its last one, and a demo one."""
        now = dt_util.utcnow()
        monotonic_now = bluetooth.MONOTONIC_TIME()
        heard: dict[str, float] = {}
        names: dict[str, str] = {}
        samples: list[Sample] = []
        for subentry in self.config_entry.subentries.values():
            mac = subentry.data[CONF_MAC]
            if self._rejected.get(mac) == REJECT_REASON_NOT_IN_TEAM:
                continue
            info = self._async_last_service_info(mac)
            if info is None or info.time <= self._last_heard.get(mac, 0):
                continue
            if not (readings := self._async_readings(mac)):
                continue
            heard[mac] = info.time
            names[mac] = subentry.title
            samples.append(
                Sample(
                    mac=mac,
                    time=now - timedelta(seconds=monotonic_now - info.time),
                    rssi=info.rssi,
                    **readings,
                )
            )

        demo_mac: str | None = None
        if self.config_entry.options.get(CONF_ENABLE_DEMO):
            demo_mac = get_demo_mac(self.config_entry)
            if any(
                plant.mac_address == demo_mac
                for plant in self.config_entry.runtime_data.data.values()
            ):
                samples.append(Sample(mac=demo_mac, time=now, **get_demo_readings()))

        for batch in batched(samples, MAX_SAMPLES, strict=False):
            try:
                result = await self.client.submit_samples(
                    self.config_entry.unique_id, list(batch)
                )
            except PlantRangerAuthError, OAuth2TokenRequestReauthError:
                self.config_entry.async_start_reauth(self.hass)
                return
            except (PlantRangerError, OAuth2TokenRequestError, ClientError) as err:
                if not self._unavailable_logged:
                    _LOGGER.warning("Could not send readings to Plant Ranger: %s", err)
                    self._unavailable_logged = True
                return

            if self._unavailable_logged:
                _LOGGER.info("Resumed sending readings to Plant Ranger")
                self._unavailable_logged = False

            for sample in batch:
                if sample.mac in heard:
                    self._last_heard[sample.mac] = heard[sample.mac]

            # Log each sensor's rejection once (the demo plant's are ignored)
            for rejected in result.rejected:
                if rejected.mac in self._rejected or rejected.mac == demo_mac:
                    continue
                self._rejected[rejected.mac] = rejected.reason
                if rejected.reason == REJECT_REASON_NOT_IN_TEAM:
                    _LOGGER.warning(
                        "Plant Ranger no longer has a plant for %s. Remove it and add it again",
                        names.get(rejected.mac, rejected.mac),
                    )
                else:
                    _LOGGER.warning(
                        "Plant Ranger rejected a reading from %s: %s",
                        names.get(rejected.mac, rejected.mac),
                        rejected.reason,
                    )
