"""Interface for SMA ennoxOS based devices.

e.g. Tripower X and maybe EV Charger.
"""

import asyncio
import copy
import json
import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Dict, Optional

from aiohttp import ClientSession, ClientTimeout, client_exceptions, hdrs

from .const import SMATagList
from .definitions_ennexos import DEFAULT_TIMEOUT, getSensorForDevice
from .device import Device, DeviceInformation, DiscoveryInformation
from .exceptions import (
    SmaAuthenticationException,
    SmaConnectionException,
    SmaReadException,
    SmaWriteException,
)
from .helpers import splitUrl
from .sensor import Sensor, Sensor_Range, Sensors

_LOGGER = logging.getLogger(__name__)


@dataclass
class EnnexosDebug:
    parameters: dict[str, Any] = field(default_factory=dict)
    parameters_raw: dict[str, Any] = field(default_factory=dict)
    measurements: dict[str, Any] = field(default_factory=dict)
    measurements_raw: dict[str, Any] = field(default_factory=dict)
    last_notfound: dict[str, list] = field(default_factory=dict)
    profilemissing: dict[str, list] = field(default_factory=dict)
    plantInfo: dict[str, Any] = field(default_factory=dict)
    devInfo: dict[str, Any] = field(default_factory=dict)


class SMAennexos(Device):
    """Class to connect to the ennexos based SMA inverters."""

    # pylint: disable=too-many-instance-attributes
    _debug: EnnexosDebug = EnnexosDebug()

    _aio_session: ClientSession
    _new_session_data: Optional[dict[str, Any]]
    _url: str
    _authorization_header: dict[str, str]
    _componentId = "IGULD:SELF"
    _device_list: Dict[str, DeviceInformation] = {}

    def __init__(
        self,
        session: ClientSession,
        url: str,
        password: str | None,
        group: str | None,
    ):
        """Init SMA connection.

        Args:
            session (ClientSession): aiohttp client session
            url (str): Url or IP address of device
            password (str, optional): Password to use during login.
            group (str, optional): Username to use during login.

        """
        destination = splitUrl(url, "https")
        self._url = destination["schema"] + "://" + destination["host"]
        if destination["port"] is not None:
            self._url = self._url + ":" + str(destination["port"])
        _LOGGER.debug(f"Ennexos {url} => {self._url}")
        self._new_session_data = {"user": group, "pass": password}
        self._aio_session = session
        self._token_refresh_handle: asyncio.TimerHandle | None = None
        self._token_refresh_task: asyncio.Task[None] | None = None
        self._token_lock = asyncio.Lock()
        self._closed = True

    def _schedule_token_refresh(self, delay: float) -> None:
        """Schedule another token request while the session is open."""
        if not self._closed:
            if self._token_refresh_handle is not None:
                self._token_refresh_handle.cancel()
            self._token_refresh_handle = asyncio.get_running_loop().call_later(
                delay, self._start_token_refresh
            )

    def _start_token_refresh(self) -> None:
        """Start the scheduled token request."""
        self._token_refresh_handle = None
        if not self._closed:
            self._token_refresh_task = asyncio.create_task(self._auto_refresh_token())

    async def _auto_refresh_token(self) -> None:
        """Refresh the token and retry transient failures."""
        try:
            await self._request_token()
        except Exception:
            _LOGGER.exception("Could not refresh ennexOS token")
            self._schedule_token_refresh(60)
        finally:
            if self._token_refresh_task is asyncio.current_task():
                self._token_refresh_task = None

    async def _request_token(self) -> None:
        """Request an access token with the configured credentials."""
        async with self._token_lock:
            if self._closed:
                return
            assert self._new_session_data is not None
            if self._token_refresh_handle is not None:
                self._token_refresh_handle.cancel()
                self._token_refresh_handle = None

            _LOGGER.debug(
                "Trying to login %s %s", self._url, self._new_session_data["user"]
            )
            loginurl = self._url + "/api/v1/token"
            postdata = {
                "data": {
                    "grant_type": "password",
                    "username": self._new_session_data["user"],
                    "password": self._new_session_data["pass"],
                }
            }
            ret = await self._jsonrequest(loginurl, postdata)
            if "access_token" not in ret:
                _LOGGER.debug("Login failed %s", ret)
                raise SmaAuthenticationException("Login failed!")
            if self._closed:
                return
            self._authorization_header = {
                "Authorization": "Bearer " + ret["access_token"],
                "Content-Type": "application/json",
            }
            expires_in = ret.get("expires_in", 3600)
            if (
                isinstance(expires_in, bool)
                or not isinstance(expires_in, (int, float))
                or expires_in <= 0
            ):
                expires_in = 3600
            self._schedule_token_refresh(max(1, int(expires_in * 0.9)))
            _LOGGER.debug("Login successful")

    async def _jsonrequest(
        self, url: str, parameters: Dict[str, Any], method: str = hdrs.METH_POST
    ) -> Any:
        """Request json data for requests.

        Args:
            url (str): URL to do request to
            parameters (Dict[str, Any]): parameters
            method (str): Post or Get-Request

        Raises:
            SmaConnectionException: Connection to device failed
            SmaAuthenticationException: Authentication failed

        Returns:
            dict: json returned by device
        """
        try:
            async with self._aio_session.request(
                method, url, timeout=ClientTimeout(total=DEFAULT_TIMEOUT), **parameters
            ) as res:
                _LOGGER.debug(f"Request {url} Code {res.status}")
                if res.status == 200:
                    resjson = await res.json()
                    return resjson
                elif res.status == 401 or res.status == 400:
                    resjson = await res.json()
                    _LOGGER.error("Error " + str(res.status))
                    _LOGGER.error(resjson)
                    raise SmaAuthenticationException("Token failed!")
                else:
                    _LOGGER.warning("HTTP-Error %d for %s", res.status, url)
                    return {}
        except SmaAuthenticationException as e:
            raise e
        except (client_exceptions.ContentTypeError, json.decoder.JSONDecodeError):
            _LOGGER.error(
                "Request to %s did not return a valid json. Code %d", url, res.status
            )
            if res.status == 401:
                raise SmaAuthenticationException("Token failed and no json response!")
        except client_exceptions.ServerDisconnectedError as exc:
            _LOGGER.error(
                f"Timeout while requesting {url} {exc}. (Probably wrong ip, wrong hostname or wrong setting for http/https)"
            )
            raise SmaConnectionException(
                f"Server at {self._url} disconnected."
            ) from exc
        except (
            client_exceptions.ClientError,
            asyncio.exceptions.TimeoutError,
        ) as exc:
            if "/api/v1/featuretoggles" not in url:
                _LOGGER.error(f"Error requesting {url} {exc} [Timeout]")
            raise SmaConnectionException(
                f"Could not connect to SMA at {self._url} -- {exc}"
            ) from exc
        return {}

    # @override
    async def new_session(self) -> bool:
        """Establish a new session.

        Returns:
            bool: authentication successful
        """
        if self._new_session_data is None:
            _LOGGER.error("User & Pwd not set!")
            return False
        self._closed = False
        await self._request_token()
        if self._closed:
            return False

        for u in [
            "/api/v1/plants/Plant:1",
            "/api/v1/plants/Plant:1/devices",
            "/api/v1/featuretoggles",
        ]:
            url = self._url + u
            try:
                ret = await self._jsonrequest(
                    url, {"headers": self._authorization_header}, hdrs.METH_GET
                )
            except SmaConnectionException as e:
                # Ignore Error while requesting featuretoogles as not available on all systems
                if u == "/api/v1/featuretoggles":
                    continue
                raise e
            if isinstance(ret, dict):
                ret.pop("_links", None)
            if isinstance(ret, list):
                for i in ret:
                    if isinstance(i, dict):
                        i.pop("_links", None)

            self._debug.plantInfo[u.split("/")[-1]] = ret

        return True

    async def _get_parameter(self, componentId: str) -> Dict[str, Dict[str, Any]]:
        """Get all parameters from the device.

        Returns:
            Dict: Return a dict with all parameters

        """
        liveurl = self._url + "/api/v1/parameters/search"
        postdata = {
            "data": '{"queryItems":[{"componentId":"' + componentId + '"}]}',
            "headers": self._authorization_header,
        }
        ret = await self._jsonrequest(liveurl, postdata)
        data = await self._prepare_parameter(ret, componentId)
        return data

    async def _prepare_parameter(
        self, ret: Any, componentId: str
    ) -> Dict[str, Dict[str, Any]]:
        data: Dict[str, Dict[str, Any]] = {}
        if len(ret) != 1:
            _LOGGER.warning(
                "Uncommon length of array in parameters request: %d", len(ret)
            )

        if len(ret) > 0:
            for d in ret[0]["values"]:
                dname = d["channelId"].replace("Parameter.", "").replace("[]", "")
                sensor_range = self._parameter_range(d)
                if "value" in d:
                    data[dname] = {
                        "name": dname,
                        "value": d["value"],
                        "origname": d["channelId"],
                        "range": sensor_range,
                    }

                elif "values" in d:
                    # Split Value-Arrays. min/max/possibleValues are reported
                    # once per channel and are valid for every element.
                    for idx in range(0, len(d["values"])):
                        v = d["values"][idx]
                        idxname = dname + "." + str(idx + 1)
                        data[idxname] = {
                            "name": idxname,
                            "value": v,
                            "origname": d["channelId"],
                            "range": sensor_range,
                            # Needed to write a single element of the array
                            "index": idx,
                            "values": list(d["values"]),
                        }
                else:
                    # Value current not available // night?
                    pass
        self._debug.parameters_raw[componentId] = ret
        self._debug.parameters[componentId] = data
        return data

    @staticmethod
    def _parameter_range(d: Dict[str, Any]) -> Sensor_Range:
        """Build the range of a parameter channel (scalar or array)."""
        editable = d.get("editable", False)
        if "possibleValues" in d:
            return Sensor_Range("selection", d["possibleValues"], editable)
        if "min" in d and "max" in d:
            return Sensor_Range("min/max", [d["min"], d["max"]], editable)
        return Sensor_Range("", [], editable)

    async def _get_all_readings(self, deviceID: str) -> Dict[str, Dict[str, Any]]:
        readings = await self._get_livedata(deviceID)
        readings.update(await self._get_parameter(deviceID))
        return readings

    async def _get_livedata(self, componentId: str) -> Dict[str, Dict[str, Any]]:
        """Get the sensors reading from the device.

        Returns:
            Dict: Return a dict with all measurements

        """
        liveurl = self._url + "/api/v1/measurements/live"
        postdata = {
            "data": '[{"componentId":"' + componentId + '"}]',
            "headers": self._authorization_header,
        }
        ret = await self._jsonrequest(liveurl, postdata)
        out = await self._prepare_livedata(ret, componentId)
        return out

    async def _prepare_livedata(
        self, ret: Any, componentId: str
    ) -> Dict[str, Dict[str, Any]]:
        """Convert the raw data from the inverter to a dict"""
        data: Dict[str, Any] = {}
        for d in ret:
            dname = d["channelId"].replace("Measurement.", "").replace("[]", "")
            if "value" in d["values"][0]:
                v = d["values"][0]["value"]
                if self._isfloat(v):
                    v = round(v, 2)
                data[dname] = {"name": dname, "value": v, "origname": d["channelId"]}
            elif "values" in d["values"][0]:
                # Split Value-Arrays
                for idx in range(0, len(d["values"][0]["values"])):
                    v = d["values"][0]["values"][idx]
                    if self._isfloat(v):
                        v = round(v, 2)
                    idxname = dname + "." + str(idx + 1)
                    data[idxname] = {
                        "name": idxname,
                        "value": v,
                        "origname": d["channelId"],
                    }
            else:
                # Value current not available // night?
                pass
        self._debug.measurements_raw[componentId] = ret
        self._debug.measurements[componentId] = data
        return data

    # @override
    async def get_sensors(self, deviceID: str | None = None) -> Sensors:
        """Get the sensors that are present on the device.

        Returns:
            Sensors: Sensors object containing Sensor objects
        """
        if not self._device_list:
            raise SmaReadException("device_info() not called!")
        deviceID = self.deviceIDFallback(deviceID)

        # Mark sure this function get called at least once
        ret = await self._get_all_readings(deviceID)
        _LOGGER.debug("Found Sensors for %s: %d", deviceID, len(ret))
        profile = await self._get_sensor_profile(deviceID)
        return profile

    async def _get_sensor_profile(self, deviceID: str) -> Sensors:
        device_sensors = Sensors()

        # Search for matiching profile
        dev = self._device_list[deviceID]
        productTagId = int(dev.additional.get("productTagId", 0))
        profile = getSensorForDevice(productTagId)
        if not profile:
            _LOGGER.error(
                f"Unknown Device: {productTagId} N:{dev.name} T:{dev.type} ID:{deviceID}. Please report to the author of pysmaplus."
            )
            return device_sensors
        expected_sensors, unknown = profile
        if len(unknown) > 0:
            _LOGGER.debug(f"Missing Sensors in Profile {productTagId}: {unknown}")
            self._debug.profilemissing[deviceID] = unknown
        # Add Sensors from profile
        for s in expected_sensors:
            if s.name:
                device_sensors.add(copy.copy(s))
        return device_sensors

    def known_sensors(self) -> list[Sensor]:
        """Return the sensors currently known to the live session, without I/O."""
        return list(self._sensors.values())

    async def close_session(self) -> None:
        """Closes the session."""
        self._closed = True
        if self._token_refresh_handle is not None:
            self._token_refresh_handle.cancel()
            self._token_refresh_handle = None
        if self._token_refresh_task is not None:
            self._token_refresh_task.cancel()
            try:
                await self._token_refresh_task
            except asyncio.CancelledError:
                pass

    def _isfloat(self, num: Any) -> bool:
        """Test if num is a float.

            Tests for type float or a string with a dot is is float

        Args:
            num: number to check

        Returns:
            bool: true, if num is from type float or a string with a dot
        """
        if isinstance(num, float):
            return True
        if isinstance(num, int):
            return False
        if not isinstance(num, str):
            raise TypeError("Value is not a string, float or int!")
        if "." not in num:
            return False
        try:
            float(num)
            return True
        except ValueError:
            return False

    def deviceIDFallback(self, deviceID: str | None) -> str:
        if not deviceID:
            return self._componentId
        return deviceID

    # @override
    async def read(self, sensors: Sensors, deviceID: str | None = None) -> bool:
        """Read a set of keys.

        Args:
            sensors (Sensors): Sensors object containing Sensor objects to read

        Returns:
            bool: reading was successful
        """
        notfound = []
        deviceID = self.deviceIDFallback(deviceID)
        data = None
        try:
            data = await self._get_all_readings(deviceID)
        except SmaAuthenticationException:
            # Relogin
            _LOGGER.debug("Re-login .. Starting new Session")
            await self.new_session()
            data = await self._get_all_readings(deviceID)
        for sen in sensors:
            if sen.enabled:
                if sen.key in data:
                    value = data[sen.key]["value"]
                    if sen.mapper:
                        tag = value
                        if isinstance(value, str) and value.isdigit():
                            # Parameters are reported as strings ("303")
                            tag = int(value)
                        sen.mapped_value = sen.mapper.get(tag, str(value))
                    if sen.factor and sen.factor != 1:
                        try:
                            value = round(value / sen.factor, 4)
                        except TypeError:
                            pass
                    sen.value = value
                    if "range" in data[sen.key]:
                        sen.range = copy.copy(data[sen.key]["range"])
                        if sen.mapper and sen.range.typ == "selection":
                            sen.range.mapper = sen.mapper
                    continue
                notfound.append(f"{sen.name} [{sen.key}]")

        if deviceID not in self._debug.last_notfound:
            self._debug.last_notfound[deviceID] = []

        notfound = [x for x in notfound if x not in self._debug.last_notfound[deviceID]]
        if len(notfound) > 0:
            _LOGGER.info(
                "No values for sensors: %s",
                ",".join(notfound),
            )
            self._debug.last_notfound[deviceID].extend(notfound)
        return True

    # @override
    async def device_info(self) -> dict:
        """Read device info and return the results.

        Returns:
            dict: dict containing serial, name, type, manufacturer and sw_version
        """
        data = await self.device_list()
        if self._componentId in data:
            return data[self._componentId].asDict()
        else:
            return {}

    # @override
    async def device_list(self) -> dict[str, DeviceInformation]:

        devices = await self._jsonrequest(
            self._url + "/api/v1/plants/Plant:1/devices",
            {"headers": self._authorization_header},
            hdrs.METH_GET,
        )
        deviceID = {"IGULD:SELF"}
        for d in devices:
            deviceID.add(d["deviceId"])
        self._device_list = {}
        for d in deviceID:
            di = await self._device_info_by_componentId(d)
            if di:
                self._device_list[di.id] = di

        # TO DO move to device info by commpeontID TO DO
        # Adding Device-Placeholder for the whole plant
        pi = self._debug.plantInfo["Plant:1"]
        serial = "P" + self._device_list["IGULD:SELF"].serial
        self._device_list["Plant:1"] = DeviceInformation(
            "Plant:1", serial, pi["name"], pi["plantId"], "SMA", ""
        )
        self._device_list["Plant:1"].additional["productTagId"] = -47114711
        return self._device_list

    async def _device_info_by_componentId(
        self, componentId: str
    ) -> DeviceInformation | None:
        url = self._url + "/api/v1/plants/Plant:1/devices/" + componentId
        devInfo = await self._jsonrequest(
            url, {"headers": self._authorization_header}, hdrs.METH_GET
        )
        self._debug.devInfo[componentId] = devInfo
        if not devInfo:
            return None
        di = DeviceInformation(
            componentId,
            devInfo["serial"],
            devInfo["product"],
            devInfo["name"],
            devInfo["vendor"],
            devInfo.get("firmwareVersion", "0.0"),
        )
        para = await self._get_parameter(componentId)
        di.parameterCount = len(para)
        data = await self._get_livedata(componentId)
        di.measurementsCount = len(data)
        for key, value in devInfo.items():
            if key in [
                "serial",
                "product",
                "name",
                "vendor",
                "firmwareVersion",
                "_links",
            ]:
                continue
            if type(value) not in [str, int, float]:
                continue
            di.additional[key] = value
        return di

    # @override
    async def get_debug(self) -> Dict:
        """Returns all Debug Information."""
        x = asdict(self._debug)
        x["device_list"] = self._device_list
        return x

    # @override
    async def detect(self, ip: str) -> list[DiscoveryInformation]:
        """Tries to detect a ennexos-based Device on this ip-address."""
        rets = []
        for prefix in ["https", "http"]:
            di = DiscoveryInformation()
            rets.append(di)
            url = f"{prefix}://{ip}/api/v1/system/info"
            di.tested_endpoints = url
            di.remark = prefix
            try:
                dev = await self._jsonrequest(url, {}, hdrs.METH_GET)
                if "productFriendlyNameTagId" in dev:
                    fallback = "Unknown: " + str(dev["productFriendlyNameTagId"])
                    di.device = SMATagList.get(
                        dev["productFriendlyNameTagId"], fallback
                    )
                    di.status = "found"
                    break
                di.status = "failed"
                di.exception = None
            except Exception as e:  # pylint: disable=broad-exception-caught
                di.status = "failed"
                di.exception = e
        return rets

    # @override
    def set_options(self, options: Dict[str, Any]) -> None:
        """Set low-level options."""
        for key, value in options.items():
            if key == "componentId":
                print(f"Option {key}: {self._componentId} => {value}")
                self._componentId = value
            else:
                _LOGGER.error("Unknown Options: %s %s", key, value)

    async def _get_timestamp(self) -> str:
        """Returns the time in a format as required by the put instruction."""
        return (
            f"{datetime.now(tz=UTC).isoformat(timespec='milliseconds').split('+')[0]}Z"
        )

    @staticmethod
    def _format_value(value: int | float | str) -> str:
        """Format a value the way the device reports it (always a string)."""
        if isinstance(value, bool):
            raise SmaWriteException("Boolean values are not supported.")
        if isinstance(value, float) and value.is_integer():
            # 30.0 => "30"; keeps integer and enum channels clean
            return str(int(value))
        return str(value)

    @staticmethod
    def _validate_value(name: str, value: str, sensor_range: Sensor_Range) -> None:
        """Check a value against the range reported by the device."""
        if not sensor_range.editable:
            raise SmaWriteException(f"{name} is not editable.")
        if sensor_range.typ == "selection":
            allowed = [str(v) for v in sensor_range.values]
            if value not in allowed:
                raise SmaWriteException(
                    f"{value} is not allowed for {name}. Allowed: {allowed}"
                )
        elif sensor_range.typ == "min/max":
            try:
                number = float(value)
            except ValueError as exc:
                raise SmaWriteException(f"{value} is not a number.") from exc
            low, high = float(sensor_range.values[0]), float(sensor_range.values[1])
            if not low <= number <= high:
                raise SmaWriteException(
                    f"{value} is out of range for {name} ({low} - {high})."
                )

    # @override
    async def set_parameter(
        self, sensor: Sensor, value: int | float, deviceID: str | None = None
    ) -> None:
        """Set a parameter.

        Scalar channels are written as {"channelId", "timestamp", "value"}.
        Array channels (channelId ends with "[]", sensor key ends with
        ".<n>") are written as {"channelId", "timestamp", "values"}: the
        complete array as just read from the device, with only the addressed
        element replaced, so the other elements are preserved.
        """
        if deviceID not in self._device_list:
            raise RuntimeError("DeviceID %s unknown.", deviceID)
        timestamp = await self._get_timestamp()
        parameters = await self._get_parameter(deviceID)
        if sensor.key not in parameters:
            raise SmaWriteException(f"Parameter {sensor.key} not found on device.")
        parameter = parameters[sensor.key]
        newValue = self._format_value(value)
        self._validate_value(sensor.key, newValue, parameter["range"])
        entry: Dict[str, Any] = {
            "channelId": parameter["origname"],
            "timestamp": timestamp,
        }
        if "index" in parameter:
            values = [str(v) for v in parameter["values"]]
            values[parameter["index"]] = newValue
            entry["values"] = values
        else:
            entry["value"] = newValue
        putdata = {
            "data": json.dumps({"values": [entry]}, separators=(",", ":")),
            "headers": self._authorization_header,
        }
        url = self._url + "/api/v1/parameters/" + deviceID
        dev = await self._jsonrequest(url, putdata, hdrs.METH_PUT)  # noqa: F841
