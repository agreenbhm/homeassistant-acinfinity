import hashlib
import json
import logging
import time
from urllib.parse import urlencode

import aiohttp
import async_timeout
from homeassistant.exceptions import HomeAssistantError

from custom_components.ac_infinity.const import AdvancedSettingsKey, AtType, DeviceControlKey, ModeAndSettingKeys

_LOGGER = logging.getLogger(__name__)

API_URL_LOGIN = "/api/user/appUserLogin"
API_URL_GET_DEVICE_INFO_LIST_ALL = "/api/user/devInfoListAll"
API_URL_GET_DEV_MODE_SETTING = "/api/dev/getdevModeSettingList"
API_URL_ADD_DEV_MODE = "/api/dev/addDevMode"
API_URL_MODE_AND_SETTINGS = "/api/dev/modeAndSetting"
API_URL_GET_DEV_SETTING = "/api/dev/getDevSetting"
API_URL_UPDATE_ADV_SETTING = "/api/dev/updateAdvSetting"

# Android app build whose request-signing scheme addDevMode writes must reproduce.
APP_VERSION = "2.0.8"
# The cloud answers writes with this code even when the controller applied them.
CODE_WRITE_ACCEPTED_UNCONFIRMED = 100001

ADD_DEV_MODE_KEYS: tuple[str, ...] = (
    "acitveTimerOff", "acitveTimerOn", "activeCycleOff", "activeCycleOn",
    "activeHh", "activeHt", "activeHtVpd", "activeHtVpdNums",
    "activeLh", "activeLt", "activeLtVpd", "activeLtVpdNums",
    "atType", "co2FanHighSwitch", "co2FanHighValue", "co2LowSwitch",
    "co2LowValue", "devHh", "devHt", "devHtf",
    "devId", "devLh", "devLt", "devLtf",
    "devMacAddr",
    "ecOrTds", "ecTdsLowSwitchEc", "ecTdsLowSwitchTds", "ecTdsLowValueEcMs",
    "ecTdsLowValueEcUs", "ecTdsLowValueTdsPpm", "ecTdsLowValueTdsPpt", "ecUnit",
    "externalPort", "hTrend", "humidity", "insidePort",
    "insidePortAi", "insideType", "insideTypeAi", "isOpenAutomation",
    "leafTempInside", "masterPort", "modeType", "moistureLowSwitch",
    "moistureLowValue", "offSpead", "onSelfSpead", "onSpead",
    "onlyUpdateSpeed", "outsidePort", "outsidePortAi", "outsideType",
    "outsideTypeAi", "phHighSwitch", "phHighValue", "phLowSwitch",
    "phLowValue", "schedEndtTime", "schedStartTime", "settingMode",
    "settingModeAi", "speak", "surplus", "tTrend",
    "targetHumi", "targetHumiAi", "targetHumiSwitch", "targetHumiSwitchAi",
    "targetTSwitch", "targetTSwitchAi", "targetTemp", "targetTempAi",
    "targetTempF", "targetTempFAi", "targetVpd", "targetVpdAi",
    "targetVpdSwitch", "targetVpdSwitchAi", "tdsUnit", "temperature",
    "temperatureF", "trend", "unit", "vpdSettingMode",
    "vpdSettingModeAi", "waterLevelLowSwitch", "waterTempHighSwitch", "waterTempHighValue",
    "waterTempHighValueF", "waterTempLowSwitch", "waterTempLowValue", "waterTempLowValueF",
    "waterTempSettingMode", "waterTempTargetSwitch", "waterTempTargetValue", "waterTempTargetValueF",
)

# Fields the app sends that read responses omit; 255/15 mean "no sensor bound".
ADD_DEV_MODE_DEFAULTS: dict[str, int | str] = {
    "insidePort": 255, "insidePortAi": 255, "outsidePort": 255, "outsidePortAi": 255,
    "insideType": 15, "insideTypeAi": 15, "outsideType": 15, "outsideTypeAi": 15,
    "settingModeAi": 1, "vpdSettingModeAi": 1, "targetTempFAi": 32, "devMacAddr": "",
}


def build_sign(access_token: str, app_version: str, secret_id: str, request_app: str, request_id: str) -> str:
    """Sign a request the way the AC Infinity app does (the body is not covered)."""

    def md5(value: str) -> str:
        return hashlib.md5(value.encode("utf-8"), usedforsecurity=False).hexdigest()

    return md5(md5(access_token + app_version) + md5(secret_id + request_app + request_id))


class ACInfinityClient:
    """Encapsulates http calls to the AC Infinity API"""

    def __init__(self, host: str, email: str, password: str) -> None:
        """
        Args:
            host: The base host of the AC Infinity API
            email: The e-mail to log in as, as configured by the user via config_flow
            password: The password to log in with, as configured by the user via config_flow
        """
        self._host = host
        self._email = email
        self._password = password
        self._user_id: str | None = None
        self._secret_id: str | None = None
        self._request_app: str | None = None
        self._session: aiohttp.ClientSession | None = None

    async def login(self):
        """Call the log in endpoint with the configured email and password, and obtain the user id to use for subsequent calls"""
        headers = self.__create_headers(use_auth_token=False)

        # AC Infinity API does not accept passwords greater than 25 characters.
        # The Android/iOS app truncates passwords to accommodate for this.  We must do the same.
        normalized_password: str = self._password[0:25]

        response = await self.__post(
            API_URL_LOGIN,
            {"appEmail": self._email, "appPasswordl": normalized_password},
            headers,
        )
        self._user_id = response["data"]["appId"]
        self._secret_id = response["data"].get("secretId")
        self._request_app = response["data"].get("requestApp")

    def is_logged_in(self):
        """returns true if the user id is set, false otherwise"""
        return True if self._user_id else False

    def __ensure_logged_in(self) -> None:
        """Raise when a request requires an authenticated client."""
        if not self.is_logged_in():
            raise ACInfinityClientCannotConnect("AC Infinity client is not logged in.")

    async def get_account_controllers(self):
        """Obtains a list of controllers, including metadata and some sensor values.
        Does not include information related to settings.
        """
        self.__ensure_logged_in()

        headers = self.__create_headers(use_auth_token=True)
        body = await self.__post(
            API_URL_GET_DEVICE_INFO_LIST_ALL, {"userId": self._user_id}, headers
        )
        return body["data"]

    async def get_device_mode_settings(self, controller_id: str | int, device_port: int):
        """Obtains the settings for a particular port on a controller, which includes information
        like speed, sensor triggers, mode timers, etc...

        Args:
            controller_id: The parent controller id of the port
            device_port: The port on the controller of the settings list to grab
        """
        self.__ensure_logged_in()

        headers = self.__create_headers(use_auth_token=True)
        body = await self.__post(
            API_URL_GET_DEV_MODE_SETTING, {"devId": controller_id, "port": device_port}, headers
        )
        return body["data"]

    @staticmethod
    def __transfer_values(
        device_control_keys: list[str], new_values: dict, existing_values: dict,
        defaults: dict | None = None,
    ):
        defaults = defaults or {}
        updated: dict[str, str | int | bool] = {}
        for key in device_control_keys:
            value = new_values.get(key, existing_values.get(key, defaults.get(key, 0)))
            if value is None:
                updated[key] = defaults.get(key, 0)
            elif isinstance(value, (dict, list)):
                updated[key] = json.dumps(value)
            elif isinstance(value, bool):
                updated[key] = str(value).lower()
            else:
                updated[key] = value

        return updated

    async def update_device_controls(
        self, controller_id: str | int, device_port: int, key_values: dict[str, int],
        controller_type: int | None = None,
    ):
        """Sets the provided settings on a port to new values.

        The cloud only forwards a write to the controller when it is a signed,
        form-encoded POST carrying the app's field set. Query-string writes of
        every known key are applied wrongly (e.g. 3 -> 7, 0 -> 1).
        """
        self.__ensure_logged_in()

        headers = self.__create_headers(use_auth_token=True)
        body = await self.__post(
            API_URL_GET_DEV_MODE_SETTING, {"devId": controller_id, "port": device_port}, headers
        )
        existing_values = body["data"]

        # The nested devSetting holds values the top-level record leaves null or stale.
        flattened = dict(existing_values.get(DeviceControlKey.DEV_SETTING) or {})
        flattened.update({k: v for k, v in existing_values.items() if v is not None})

        updated = self.__transfer_values(
            list(ADD_DEV_MODE_KEYS), key_values, flattened, ADD_DEV_MODE_DEFAULTS
        )
        updated[DeviceControlKey.EXTERNAL_PORT] = int(device_port)
        form_body = {key: str(value) for key, value in updated.items()}

        try:
            _ = await self.__post(
                API_URL_ADD_DEV_MODE, form_body, self.__create_signed_headers(controller_type)
            )
        except ACInfinityClientRequestFailed as err:
            body = err.args[0] if err.args else None
            if isinstance(body, dict) and body.get("code") == CODE_WRITE_ACCEPTED_UNCONFIRMED:
                # The cloud rejects the bookkeeping but the controller applies the write.
                # Retrying only repeats an already-applied write.
                _LOGGER.warning(
                    "AC Infinity cloud answered code %s for port %s, but the controller applies "
                    "these writes; not retrying", CODE_WRITE_ACCEPTED_UNCONFIRMED, device_port
                )
                return
            raise

    async def update_device_settings(
        self, controller_id: str | int, device_port: int, device_name: str, key_values: dict[str, int]
    ):
        """Sets the provided settings on a port to a new values

        Args:
            controller_id: The parent controller id
            device_port: The port on the controller the device is plugged into
            device_name: The name of the device
            key_values: The key value pairs of settings to set
        """
        self.__ensure_logged_in()

        headers = self.__create_headers(use_auth_token=True)
        body = await self.__post(
            API_URL_GET_DEV_SETTING, {"devId": controller_id, "port": device_port}, headers
        )
        existing_values = body["data"]

        device_settings_keys: list[str] = [
            getattr(AdvancedSettingsKey, attr)
            for attr in dir(AdvancedSettingsKey)
            if not attr.startswith('_')
        ]

        updated = self.__transfer_values(device_settings_keys, key_values, existing_values)
        updated[AdvancedSettingsKey.DEV_NAME] = device_name

        _ = await self.__post(f"{API_URL_UPDATE_ADV_SETTING}?{urlencode(updated)}", None, headers)

    async def update_ai_device_control_and_settings(
        self, controller_id: str | int, device_port: int, key_values: dict[str, int]
    ):
        """Sets the provided settings on a port to a new values

        Args:
            controller_id: id of the controller
            device_port: port of the device
            key_values: The key value pairs of settings to set
        """
        self.__ensure_logged_in()

        headers = self.__create_headers(use_auth_token=True, use_min_version=True)
        body = await self.__post(
            API_URL_GET_DEV_MODE_SETTING, {"devId": controller_id, "port": device_port}, headers
        )
        existing_values = body["data"]

        flattened = existing_values[DeviceControlKey.DEV_SETTING].copy()
        flattened.update(existing_values)

        device_control_keys: list[str] = [
            getattr(ModeAndSettingKeys, attr)
            for attr in dir(ModeAndSettingKeys)
            if not attr.startswith('_')
        ]

        updated = self.__transfer_values(device_control_keys, key_values, flattened)

        at_type = updated[DeviceControlKey.AT_TYPE]
        match at_type:
            case AtType.OFF:
                updated[ModeAndSettingKeys.MODE_AND_SETTING_ID_STR] = "[16,17]"
            case AtType.ON:
                updated[ModeAndSettingKeys.MODE_AND_SETTING_ID_STR] = "[16,18]"
            case AtType.AUTO:
                updated[ModeAndSettingKeys.MODE_AND_SETTING_ID_STR] = "[112,16,19,32,98,99]"
            case AtType.TIMER_TO_ON | AtType.TIMER_TO_OFF:
                updated[ModeAndSettingKeys.MODE_AND_SETTING_ID_STR] = "[16,20,21]"
            case AtType.CYCLE | AtType.SCHEDULE:
                updated[ModeAndSettingKeys.MODE_AND_SETTING_ID_STR] = "[16,22,23,40]"
            case AtType.VPD:
                updated[ModeAndSettingKeys.MODE_AND_SETTING_ID_STR] = "[16,81,32,98,99]"
            case _: # AtTypes from plugable AI Controller Sensors
                updated[ModeAndSettingKeys.MODE_AND_SETTING_ID_STR] = "[16,97,32,98,99]"

        url = f"{API_URL_MODE_AND_SETTINGS}?{urlencode(updated)}"
        _ = await self.__put(url, headers)

    async def close(self) -> None:
        """Close the session when done"""
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def __get_session(self) -> aiohttp.ClientSession:
        """Get or create the HTTP session"""
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(raise_for_status=False)
        return self._session

    async def __post(self, path, post_data, headers):
        """generically make a post request to the AC Infinity API"""
        session = await self.__get_session()
        async with async_timeout.timeout(10), session.post(
            f"{self._host}{path}", data=post_data, headers=headers
        ) as response:
            if response.status != 200:
                raise ACInfinityClientCannotConnect

            body = await response.json()
            if body["code"] != 200:
                if path == API_URL_LOGIN:
                    raise ACInfinityClientInvalidAuth
                else:
                    raise ACInfinityClientRequestFailed(body)

            return body

    async def __put(self, path, headers):
        """generically make a put request to the AC Infinity API"""
        session = await self.__get_session()
        async with async_timeout.timeout(10), session.put(
            f"{self._host}{path}", headers=headers
        ) as response:
            if response.status != 200:
                raise ACInfinityClientCannotConnect

            body = await response.json()
            if body["code"] != 200:
                raise ACInfinityClientRequestFailed(body)

            return body

    def __create_signed_headers(self, dev_type: int | None = None) -> dict:
        """Headers carrying the request signature the cloud requires for writes."""
        request_id = str(int(time.time() * 1000))
        token = self._user_id or ""
        return {
            "User-Agent": "okhttp/4.12.0",
            "token": token,
            "requestApp": self._request_app or "",
            "version": APP_VERSION,
            "requestId": request_id,
            "sign": build_sign(token, APP_VERSION, self._secret_id or "", self._request_app or "", request_id),
            "minversion": "",
            "devType": str(dev_type) if dev_type is not None else "",
        }

    def __create_headers(self, use_auth_token: bool, use_min_version: bool = False) -> dict:
        """Creates a header object to use in a request to the AC Infinity API"""
        # noinspection SpellCheckingInspection
        headers: dict = {
            "User-Agent": "okhttp/4.12.0",
        }

        if use_auth_token:
            headers["token"] = self._user_id

        if use_min_version:
            headers["minversion"] = "3.5"

        return headers


class ACInfinityClientCannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class ACInfinityClientInvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""


class ACInfinityClientRequestFailed(HomeAssistantError):
    """Error to indicate a request failed"""
