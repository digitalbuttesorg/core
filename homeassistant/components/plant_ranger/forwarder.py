"""Forward BTHome sensor readings to Plant Ranger."""

import asyncio
from datetime import datetime, timedelta
import logging
from typing import Final

from aiohttp import ClientError
from plantranger import (
    REJECT_REASON_NOT_IN_TEAM,
    PlantRangerAccountActionError,
    PlantRangerAuthError,
    PlantRangerClient,
    PlantRangerConnectionError,
    PlantRangerError,
    PlantRangerForbiddenError,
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
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    ConductivityConverter,
    TemperatureConverter,
)

from .const import (
    BTHOME_DOMAIN,
    CONF_ENABLE_DEMO,
    DOMAIN,
    FORWARD_INTERVAL,
    MAX_BATCHES,
    MAX_RETRY_INTERVAL,
    MAX_SAMPLES,
    PENDING_RETENTION,
)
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

PENDING_STORAGE_VERSION: Final = 1

type PendingData = dict[str, list[dict[str, str | float]]]


def pending_store(hass: HomeAssistant, entry_id: str) -> Store[PendingData]:
    """Return the store of unsent samples."""
    return Store(hass, PENDING_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.pending_samples")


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
        self._store = pending_store(hass, config_entry.entry_id)
        self._pending: list[Sample] = []
        self._saved: list[Sample] = []
        self._last_heard: dict[str, float] = {}
        self._rejected: dict[str, str] = {}
        self._unavailable_logged = False
        self._refused_logged = False
        self._retry_ticks = 0
        self._ticks_until_retry = 0
        self._send_task: asyncio.Task[None] | None = None

    async def async_load(self) -> None:
        """Load the samples not sent before the last unload."""
        if data := await self._store.async_load():
            self._pending = [Sample.from_dict(sample) for sample in data["samples"]]
            self._saved = list(self._pending)

    @callback
    def async_start(self) -> CALLBACK_TYPE:
        """Start sending readings heard from now on."""
        for subentry in self.config_entry.subentries.values():
            mac = subentry.data[CONF_MAC]
            if info := self._async_last_service_info(mac):
                self._last_heard[mac] = info.time

        return async_track_time_interval(self.hass, self._async_tick, FORWARD_INTERVAL)

    @callback
    def _async_tick(self, _: datetime) -> None:
        """Queue new readings, then send them unless a send is still running."""
        names, demo_mac = self._async_queue()

        # Leave new samples to the running send (it sends or saves them too)
        if self._send_task is not None and not self._send_task.done():
            return

        # Send in an entry task (unload waits up to 10 seconds for it)
        self._send_task = self.config_entry.async_create_task(
            self.hass, self._async_send(names, demo_mac), "plant_ranger_send"
        )

    @callback
    def _async_queue(self) -> tuple[dict[str, str], str | None]:
        """Queue new readings, and return sensor names and the demo MAC."""
        now = dt_util.utcnow()
        monotonic_now = bluetooth.MONOTONIC_TIME()
        names: dict[str, str] = {}
        for subentry in self.config_entry.subentries.values():
            mac = subentry.data[CONF_MAC]
            names[mac] = subentry.title
            if self._rejected.get(mac) == REJECT_REASON_NOT_IN_TEAM:
                continue
            info = self._async_last_service_info(mac)
            if info is None or info.time <= self._last_heard.get(mac, 0):
                continue
            if not (readings := self._async_readings(mac)):
                continue
            self._last_heard[mac] = info.time
            self._pending.append(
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
                self._pending.append(
                    Sample(mac=demo_mac, time=now, **get_demo_readings())
                )

        return names, demo_mac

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

    async def _async_send(self, names: dict[str, str], demo_mac: str | None) -> None:
        """Send queued samples, then save the ones still unsent."""
        now = dt_util.utcnow()

        # Drop samples past retention or for sensors no longer linked
        self._pending = [
            sample
            for sample in self._pending
            if sample.time >= now - PENDING_RETENTION
            and (sample.mac in names or sample.mac == demo_mac)
        ]

        # Send unless backing off
        if self._ticks_until_retry:
            self._ticks_until_retry -= 1
        if not self._ticks_until_retry:
            await self._async_send_pending(names, demo_mac)

        # Save the queue if it changed (readings can be queued while it saves)
        while self._pending != self._saved:
            saved = list(self._pending)
            await self._store.async_save(
                {"samples": [sample.as_dict() for sample in saved]}
            )
            self._saved = saved

    async def _async_send_pending(
        self, names: dict[str, str], demo_mac: str | None
    ) -> None:
        """Send pending samples oldest first until a send fails (dropping refused ones)."""
        for _ in range(MAX_BATCHES):
            if not (batch := self._pending[:MAX_SAMPLES]):
                break
            try:
                result = await self.client.submit_samples(
                    self.config_entry.unique_id, batch
                )
            except PlantRangerForbiddenError as err:
                # Retry without reauth (a 403 needs a team role change)
                self._async_retry_later(err)
                break
            except (PlantRangerAuthError, OAuth2TokenRequestReauthError) as err:
                # Start reauth for a rejected token
                self.config_entry.async_start_reauth(self.hass)
                self._async_retry_later(err)
                break
            except (
                PlantRangerAccountActionError,
                PlantRangerConnectionError,
                OAuth2TokenRequestError,
                ClientError,
            ) as err:
                self._async_retry_later(err)
                break
            except PlantRangerError as err:
                # Drop the batch (resending a refused request can't succeed)
                if not self._refused_logged:
                    _LOGGER.warning(
                        "Plant Ranger refused readings, which were dropped: %s", err
                    )
                    self._refused_logged = True
                del self._pending[: len(batch)]
                continue

            del self._pending[: len(batch)]
            self._retry_ticks = 0
            self._refused_logged = False
            if self._unavailable_logged:
                _LOGGER.info("Resumed sending readings to Plant Ranger")
                self._unavailable_logged = False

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
                    # Drop its other samples (sending them would be rejected too)
                    self._pending = [
                        sample for sample in self._pending if sample.mac != rejected.mac
                    ]
                else:
                    _LOGGER.warning(
                        "Plant Ranger rejected a reading from %s: %s",
                        names.get(rejected.mac, rejected.mac),
                        rejected.reason,
                    )

    @callback
    def _async_retry_later(self, err: Exception) -> None:
        """Log a failed send once and back off before retrying."""
        if not self._unavailable_logged:
            _LOGGER.warning("Could not send readings to Plant Ranger: %s", err)
            self._unavailable_logged = True
        self._retry_ticks = min(
            self._retry_ticks * 2 or 1, MAX_RETRY_INTERVAL // FORWARD_INTERVAL
        )
        self._ticks_until_retry = self._retry_ticks
