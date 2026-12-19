"""Tests for ennexOS array parameters (channelId ends with "[]")."""

import json
from unittest.mock import patch

import aiohttp
import pytest
from aiohttp import hdrs

from pysma.const import Identifier, SMATagList
from pysma.definitions_ennexos import getSensorForDevice
from pysma.device import DeviceInformation
from pysma.device_ennexos import SMAennexos
from pysma.exceptions import SmaWriteException
from pysma.sensor import Sensor, Sensors

DEVICE = "IGULD:SELF"


def load_parameters():
    with open("tests/testdata/SBSE50-parameters-array.json", "r") as file:
        return json.load(file)


class FakeDevice:
    """Answers the two requests used by read() and set_parameter()."""

    def __init__(self):
        self.puts = []

    async def request(self, url, parameters, method=hdrs.METH_POST):
        if url.endswith("/api/v1/parameters/search"):
            return load_parameters()
        if url.endswith("/api/v1/measurements/live"):
            return []
        if method == hdrs.METH_PUT:
            self.puts.append((url, json.loads(parameters["data"])))
            return {}
        raise AssertionError(f"Unexpected request {method} {url}")


@pytest.fixture
async def sma():
    async with aiohttp.ClientSession() as session:
        device = SMAennexos(session, "localhost", "pass", "user")
        device._authorization_header = {"Authorization": "Bearer x"}
        device._device_list = {
            DEVICE: DeviceInformation(DEVICE, "1", "SBSE5.0", "SBSE", "SMA", "1.0")
        }
        fake = FakeDevice()
        with patch.object(device, "_jsonrequest", side_effect=fake.request):
            yield device, fake


async def test_array_parameters_get_a_range(sma):
    device, _ = sma
    data = await device._get_parameter(DEVICE)

    assert data["Inverter.WMax"]["range"].typ == "min/max"
    assert "index" not in data["Inverter.WMax"]

    assert data["Bat.TarSoc.1"]["value"] == "30"
    assert data["Bat.TarSoc.1"]["origname"] == "Parameter.Bat.TarSoc[]"
    assert data["Bat.TarSoc.1"]["range"].typ == "min/max"
    assert data["Bat.TarSoc.1"]["range"].values == [0, 100]
    assert data["Bat.TarSoc.1"]["range"].editable is True

    assert data["Bat.TarSocMod.1"]["range"].typ == "selection"
    assert data["Bat.TarSocMod.1"]["range"].values == ["303", "40426", "2612"]

    assert data["Bat.TarSocMaxPwr.1"]["range"].values == [1, 100]

    # every element of a multi-element array gets the range and its index
    for idx in (1, 2, 3):
        entry = data[f"Inverter.OffGri.WCtlHzModCfg.WCtlHzCfg.HzOv.{idx}"]
        assert entry["range"].values == [50, 66]
        assert entry["index"] == idx - 1

    assert data["Nameplate.SerNum.1"]["range"].editable is False


async def test_profile_and_read(sma):
    device, _ = sma
    profile, _unknown = getSensorForDevice(19129)
    sensors = Sensors()
    for s in profile:
        if s.name in (
            Identifier.battery_target_soc,
            Identifier.battery_target_soc_mode,
            Identifier.battery_target_soc_max_power,
        ):
            sensors.add(s)
    assert len(sensors) == 3

    assert await device.read(sensors)
    assert sensors[Identifier.battery_target_soc].value == "30"
    assert sensors[Identifier.battery_target_soc].range.typ == "min/max"
    mode = sensors[Identifier.battery_target_soc_mode]
    assert mode.value == "303"
    assert mode.mapped_value == "Off"
    assert mode.range.names() == {
        303: "Off",
        40426: "Maximum battery power",
        2612: "Further operation",
    }
    assert sensors[Identifier.battery_target_soc_max_power].value == "10.0"


def test_tags_for_target_soc_mode():
    assert SMATagList[303] == "Off"
    assert SMATagList[40426] == "Maximum battery power"
    assert SMATagList[2612] == "Further operation"


async def test_set_scalar_parameter_is_unchanged(sma):
    device, fake = sma
    await device.set_parameter(Sensor("Inverter.WMax", "x"), 4000, DEVICE)
    url, body = fake.puts[0]
    assert url == "https://localhost/api/v1/parameters/IGULD:SELF"
    entry = body["values"][0]
    assert set(entry) == {"channelId", "timestamp", "value"}
    assert entry["channelId"] == "Parameter.Inverter.WMax"
    assert entry["value"] == "4000"


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("Bat.TarSoc.1", 45, ["45"]),
        ("Bat.TarSoc.1", 45.0, ["45"]),
        ("Bat.TarSocMod.1", 2612, ["2612"]),
        ("Bat.TarSocMaxPwr.1", 2.5, ["2.5"]),
    ],
)
async def test_set_array_parameter(sma, key, value, expected):
    device, fake = sma
    await device.set_parameter(Sensor(key, "x"), value, DEVICE)
    assert len(fake.puts) == 1
    entry = fake.puts[0][1]["values"][0]
    assert set(entry) == {"channelId", "timestamp", "values"}
    assert entry["channelId"] == "Parameter." + key[:-2] + "[]"
    assert entry["values"] == expected


async def test_set_array_parameter_preserves_other_elements(sma):
    device, fake = sma
    key = "Inverter.OffGri.WCtlHzModCfg.WCtlHzCfg.HzOv.2"
    await device.set_parameter(Sensor(key, "x"), 65.5, DEVICE)
    entry = fake.puts[0][1]["values"][0]
    assert entry["values"] == ["51.000", "65.5", "66.000"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("Bat.TarSoc.1", 101),  # above max
        ("Bat.TarSocMaxPwr.1", 0),  # below min
        ("Bat.TarSocMod.1", 308),  # "On" is not a possible value
        ("Nameplate.SerNum.1", 2),  # not editable
        ("Does.Not.Exist", 1),
    ],
)
async def test_set_parameter_rejects_invalid_values(sma, key, value):
    device, fake = sma
    with pytest.raises(SmaWriteException):
        await device.set_parameter(Sensor(key, "x"), value, DEVICE)
    assert fake.puts == []
