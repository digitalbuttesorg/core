"""Test forwarding BTHome sensor readings to Plant Ranger."""

from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

from aiohttp import ClientError
from freezegun.api import FrozenDateTimeFactory
from plantranger import (
    REJECT_REASON_INVALID_SAMPLE,
    REJECT_REASON_NOT_IN_TEAM,
    PlantRangerAuthError,
    PlantRangerConnectionError,
    PlantRangerError,
    RejectedSample,
    Sample,
    SubmitResult,
)
import pytest
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant.components.bluetooth import (
    generate_advertisement_data,
    generate_ble_device,
    inject_advertisement_with_time_and_source,
    patch_bluetooth_time,
)

from homeassistant.components.bluetooth import MONOTONIC_TIME, SOURCE_LOCAL
from homeassistant.components.plant_ranger.const import (
    CONF_PLANT_ID,
    DOMAIN,
    FORWARD_INTERVAL,
    SUBENTRY_TYPE_PLANT,
)
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.config_entries import SOURCE_REAUTH, ConfigSubentry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    CONF_MAC,
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfConductivity,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    OAuth2TokenRequestError,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from . import setup_integration
from .conftest import DEMO_MAC, TEAM_ID

MAC = "A4:C1:38:00:00:01"
MOISTURE_ENTITY_ID = "sensor.basil_moisture"


def _add_sensor(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    *,
    mac: str = MAC,
    name: str = "Basil",
    device_classes: tuple[SensorDeviceClass, ...] = (SensorDeviceClass.MOISTURE,),
) -> None:
    """Register a BTHome device with sensor entities and link it to a plant."""
    bthome_entry = MockConfigEntry(domain="bthome", unique_id=mac)
    bthome_entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=bthome_entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, mac)},
        name=name,
    )
    for device_class in device_classes:
        entity_registry.async_get_or_create(
            "sensor",
            "bthome",
            f"{mac}-{device_class}",
            config_entry=bthome_entry,
            device_id=device.id,
            original_device_class=device_class,
            suggested_object_id=f"{name}_{device_class}",
        )
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data={CONF_MAC: mac, CONF_PLANT_ID: f"plant-{mac}"},
            subentry_type=SUBENTRY_TYPE_PLANT,
            title=name,
            unique_id=f"plant-{mac}",
        ),
    )


def _advertise(hass: HomeAssistant, time: float, *, mac: str = MAC) -> None:
    """Inject an advertisement heard from a sensor at a monotonic time."""
    inject_advertisement_with_time_and_source(
        hass,
        generate_ble_device(address=mac, name="b-parasite"),
        generate_advertisement_data(rssi=-60),
        time,
        SOURCE_LOCAL,
    )


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Move time forward to the forwarder's next run."""
    freezer.tick(FORWARD_INTERVAL)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


@pytest.fixture
def moisture_sensor(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Link a BTHome moisture sensor with a reading to a plant."""
    mock_config_entry.add_to_hass(hass)
    _add_sensor(hass, mock_config_entry, device_registry, entity_registry)
    hass.states.async_set(
        MOISTURE_ENTITY_ID, "41.5", {ATTR_UNIT_OF_MEASUREMENT: PERCENTAGE}
    )


@pytest.mark.usefixtures("enable_bluetooth")
async def test_forward_readings(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a heard sensor's readings are sent in Plant Ranger's units."""
    mock_config_entry.add_to_hass(hass)
    _add_sensor(
        hass,
        mock_config_entry,
        device_registry,
        entity_registry,
        device_classes=(
            SensorDeviceClass.BATTERY,
            SensorDeviceClass.CONDUCTIVITY,
            SensorDeviceClass.HUMIDITY,
            SensorDeviceClass.ILLUMINANCE,
            SensorDeviceClass.MOISTURE,
            SensorDeviceClass.PRESSURE,
            SensorDeviceClass.TEMPERATURE,
        ),
    )
    await setup_integration(hass, mock_config_entry)

    hass.states.async_set("sensor.basil_battery", "88")
    hass.states.async_set(
        "sensor.basil_conductivity",
        "0.35",
        {ATTR_UNIT_OF_MEASUREMENT: UnitOfConductivity.MILLISIEMENS_PER_CM},
    )
    hass.states.async_set("sensor.basil_humidity", STATE_UNAVAILABLE)
    hass.states.async_set("sensor.basil_illuminance", STATE_UNKNOWN)
    hass.states.async_set(MOISTURE_ENTITY_ID, "41.5")
    hass.states.async_set("sensor.basil_pressure", "1013")
    hass.states.async_set(
        "sensor.basil_temperature",
        "71.6",
        {ATTR_UNIT_OF_MEASUREMENT: UnitOfTemperature.FAHRENHEIT},
    )
    heard = float(int(MONOTONIC_TIME()))
    _advertise(hass, heard)
    with patch_bluetooth_time(heard + 30):
        await _tick(hass, freezer)

    mock_client.submit_samples.assert_awaited_once_with(
        TEAM_ID,
        [
            Sample(
                mac=MAC,
                time=dt_util.utcnow() - timedelta(seconds=30),
                battery=88.0,
                conductivity=pytest.approx(350.0),
                moisture=41.5,
                rssi=-60,
                temperature=pytest.approx(22.0),
            )
        ],
    )


@pytest.mark.usefixtures("enable_bluetooth")
async def test_unusable_readings(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a reading that is not a number or has no known unit is left out."""
    mock_config_entry.add_to_hass(hass)
    _add_sensor(
        hass,
        mock_config_entry,
        device_registry,
        entity_registry,
        device_classes=(
            SensorDeviceClass.CONDUCTIVITY,
            SensorDeviceClass.MOISTURE,
            SensorDeviceClass.TEMPERATURE,
        ),
    )
    await setup_integration(hass, mock_config_entry)

    hass.states.async_set("sensor.basil_conductivity", "n/a")
    hass.states.async_set(MOISTURE_ENTITY_ID, "41.5")
    hass.states.async_set("sensor.basil_temperature", "21.5")
    heard = float(int(MONOTONIC_TIME()))
    _advertise(hass, heard)
    with patch_bluetooth_time(heard + 30):
        await _tick(hass, freezer)

    mock_client.submit_samples.assert_awaited_once_with(
        TEAM_ID,
        [
            Sample(
                mac=MAC,
                time=dt_util.utcnow() - timedelta(seconds=30),
                moisture=41.5,
                rssi=-60,
            )
        ],
    )


@pytest.mark.usefixtures("enable_bluetooth", "moisture_sensor")
async def test_last_heard_gate(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a reading is sent only when the sensor was heard since the last one."""
    heard = MONOTONIC_TIME()
    _advertise(hass, heard)
    await setup_integration(hass, mock_config_entry)

    # Heard before the forwarder started
    await _tick(hass, freezer)
    mock_client.submit_samples.assert_not_awaited()

    _advertise(hass, heard + 1)
    await _tick(hass, freezer)
    assert mock_client.submit_samples.await_count == 1

    # Not heard again
    await _tick(hass, freezer)
    assert mock_client.submit_samples.await_count == 1

    # Heard again with the same value
    _advertise(hass, heard + 2)
    await _tick(hass, freezer)
    assert mock_client.submit_samples.await_count == 2


@pytest.mark.usefixtures("enable_bluetooth", "moisture_sensor")
async def test_sensor_never_heard(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test nothing is sent for a sensor Bluetooth has not heard."""
    await setup_integration(hass, mock_config_entry)

    await _tick(hass, freezer)

    mock_client.submit_samples.assert_not_awaited()


@pytest.mark.usefixtures("moisture_sensor")
async def test_bluetooth_not_loaded(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test nothing is sent while the Bluetooth integration is not set up."""
    await setup_integration(hass, mock_config_entry)

    await _tick(hass, freezer)

    mock_client.submit_samples.assert_not_awaited()


@pytest.mark.usefixtures("enable_bluetooth")
async def test_no_readings(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test nothing is sent for a heard sensor without a usable value."""
    mock_config_entry.add_to_hass(hass)
    _add_sensor(hass, mock_config_entry, device_registry, entity_registry)
    await setup_integration(hass, mock_config_entry)

    _advertise(hass, MONOTONIC_TIME())
    await _tick(hass, freezer)

    mock_client.submit_samples.assert_not_awaited()


@pytest.mark.usefixtures("enable_bluetooth")
async def test_device_added_again(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test readings resume when a removed BTHome device is added again."""
    mock_config_entry.add_to_hass(hass)
    _add_sensor(hass, mock_config_entry, device_registry, entity_registry)
    await setup_integration(hass, mock_config_entry)
    bthome_entry = hass.config_entries.async_entries("bthome")[0]
    device = device_registry.async_get_device_by_connection(
        (dr.CONNECTION_BLUETOOTH, MAC), bthome_entry.entry_id
    )
    assert device
    device_registry.async_remove_device(device.id)
    await hass.async_block_till_done()

    _advertise(hass, MONOTONIC_TIME())
    await _tick(hass, freezer)
    mock_client.submit_samples.assert_not_awaited()

    device = device_registry.async_get_or_create(
        config_entry_id=bthome_entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, MAC)},
        name="Basil",
    )
    entity_registry.async_get_or_create(
        "sensor",
        "bthome",
        f"{MAC}-{SensorDeviceClass.MOISTURE}",
        config_entry=bthome_entry,
        device_id=device.id,
        original_device_class=SensorDeviceClass.MOISTURE,
        suggested_object_id=f"Basil_{SensorDeviceClass.MOISTURE}",
    )
    hass.states.async_set(MOISTURE_ENTITY_ID, "41.5")
    await _tick(hass, freezer)

    assert mock_client.submit_samples.await_count == 1


@pytest.mark.usefixtures("enable_bluetooth")
async def test_batches(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test readings are split into requests of at most 100 samples."""
    mock_config_entry.add_to_hass(hass)
    macs = [f"A4:C1:38:00:01:{index:02X}" for index in range(101)]
    for index, mac in enumerate(macs):
        _add_sensor(
            hass,
            mock_config_entry,
            device_registry,
            entity_registry,
            mac=mac,
            name=f"Plant {index}",
        )
        hass.states.async_set(
            f"sensor.plant_{index}_moisture",
            "41.5",
            {ATTR_UNIT_OF_MEASUREMENT: PERCENTAGE},
        )
    await setup_integration(hass, mock_config_entry)

    heard = MONOTONIC_TIME()
    for mac in macs:
        _advertise(hass, heard, mac=mac)
    await _tick(hass, freezer)

    assert [
        [sample.mac for sample in call.args[1]]
        for call in mock_client.submit_samples.await_args_list
    ] == [macs[:100], macs[100:]]


@pytest.mark.usefixtures("enable_bluetooth", "moisture_sensor")
@pytest.mark.parametrize(
    ("reason", "message", "expected_calls"),
    [
        pytest.param(
            REJECT_REASON_NOT_IN_TEAM,
            "Plant Ranger no longer has a plant for Basil",
            1,
            id="not_in_team",
        ),
        pytest.param(
            REJECT_REASON_INVALID_SAMPLE,
            "Plant Ranger rejected a reading from Basil: invalid_sample",
            2,
            id="invalid_sample",
        ),
    ],
)
async def test_rejected_sample(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    reason: str,
    message: str,
    expected_calls: int,
) -> None:
    """Test a rejection is logged once, and a missing plant stops its sensor."""
    await setup_integration(hass, mock_config_entry)
    mock_client.submit_samples.return_value = SubmitResult(
        rejected=[RejectedSample(mac=MAC, reason=reason)]
    )

    heard = MONOTONIC_TIME()
    for offset in (0, 1):
        _advertise(hass, heard + offset)
        await _tick(hass, freezer)

    assert caplog.text.count(message) == 1
    assert mock_client.submit_samples.await_count == expected_calls


@pytest.mark.usefixtures("enable_bluetooth", "moisture_sensor")
@pytest.mark.parametrize(
    "side_effect",
    [
        pytest.param(PlantRangerAuthError, id="auth_error"),
        pytest.param(
            OAuth2TokenRequestReauthError(request_info=Mock(), domain=DOMAIN),
            id="token_reauth",
        ),
    ],
)
async def test_auth_error_starts_reauth(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    side_effect: Exception | type[Exception],
) -> None:
    """Test a rejected token starts reauth."""
    await setup_integration(hass, mock_config_entry)
    mock_client.submit_samples.side_effect = side_effect

    _advertise(hass, MONOTONIC_TIME())
    await _tick(hass, freezer)

    flows = hass.config_entries.flow.async_progress()
    assert len(flows) == 1
    assert flows[0]["context"]["source"] == SOURCE_REAUTH


@pytest.mark.usefixtures("enable_bluetooth", "moisture_sensor")
@pytest.mark.parametrize(
    "side_effect",
    [
        pytest.param(PlantRangerConnectionError, id="connection_error"),
        pytest.param(PlantRangerError, id="other_error"),
        pytest.param(ClientError, id="token_connection"),
        pytest.param(
            OAuth2TokenRequestError(request_info=Mock(), domain=DOMAIN),
            id="token_refresh",
        ),
    ],
)
async def test_send_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
    side_effect: Exception | type[Exception],
) -> None:
    """Test a failed request is logged once and its reading is sent again."""
    await setup_integration(hass, mock_config_entry)
    mock_client.submit_samples.side_effect = side_effect

    _advertise(hass, MONOTONIC_TIME())
    await _tick(hass, freezer)
    await _tick(hass, freezer)

    assert caplog.text.count("Could not send readings to Plant Ranger") == 1
    assert mock_client.submit_samples.await_count == 2
    assert len(hass.config_entries.flow.async_progress()) == 0

    mock_client.submit_samples.side_effect = None
    await _tick(hass, freezer)

    assert "Resumed sending readings to Plant Ranger" in caplog.text
    assert mock_client.submit_samples.await_count == 3

    # Not heard again
    await _tick(hass, freezer)
    assert mock_client.submit_samples.await_count == 3


async def test_demo_sample(
    hass: HomeAssistant,
    mock_demo_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test the demo toggle sends a reading for the demo plant."""
    await setup_integration(hass, mock_demo_config_entry)

    with patch(
        "homeassistant.components.plant_ranger.helpers.random.uniform",
        return_value=0,
    ):
        await _tick(hass, freezer)

    mock_client.submit_samples.assert_awaited_once_with(
        TEAM_ID,
        [
            Sample(
                mac=DEMO_MAC,
                time=dt_util.utcnow(),
                battery=85.0,
                conductivity=900.0,
                humidity=65.0,
                light=500.0,
                moisture=45.0,
                rssi=-62.0,
                temperature=22.0,
            )
        ],
    )


@pytest.mark.usefixtures("enable_bluetooth", "moisture_sensor")
async def test_demo_sample_with_sensor(
    hass: HomeAssistant,
    mock_demo_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test a sensor's rejection is logged and stops it while the demo plant goes on."""
    await setup_integration(hass, mock_demo_config_entry)
    mock_client.submit_samples.return_value = SubmitResult(
        rejected=[
            RejectedSample(mac=MAC, reason=REJECT_REASON_NOT_IN_TEAM),
            RejectedSample(mac=DEMO_MAC, reason=REJECT_REASON_NOT_IN_TEAM),
        ]
    )

    heard = MONOTONIC_TIME()
    for offset in (0, 1):
        _advertise(hass, heard + offset)
        await _tick(hass, freezer)

    assert [
        [sample.mac for sample in call.args[1]]
        for call in mock_client.submit_samples.await_args_list
    ] == [[MAC, DEMO_MAC], [DEMO_MAC]]
    assert caplog.text.count("Plant Ranger no longer has a plant") == 1
    assert "Plant Ranger no longer has a plant for Basil" in caplog.text


async def test_demo_plant_missing(
    hass: HomeAssistant,
    mock_demo_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test no demo reading is sent while the demo plant could not be created."""
    mock_client.register_sensor.side_effect = PlantRangerError
    await setup_integration(hass, mock_demo_config_entry)

    await _tick(hass, freezer)

    mock_client.submit_samples.assert_not_awaited()


async def test_demo_disabled(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test nothing is created or sent for the demo plant while the toggle is off."""
    await setup_integration(hass, mock_config_entry)

    await _tick(hass, freezer)

    mock_client.register_sensor.assert_not_awaited()
    mock_client.submit_samples.assert_not_awaited()
