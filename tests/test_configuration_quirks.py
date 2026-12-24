"""Test a charger that answers for one key less than its full list holds.

The AC307K3 leaves SmartCharging out of SupportedFeatureProfiles and returns
nothing for MeterValuesSampledData when asked for either alone, and calls the
sample interval MeterValueInterval.
"""

import logging

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.ocpp.const import (
    CONF_FORCE_SMART_CHARGING,
    CONF_METER_INTERVAL,
    CONF_MONITORED_VARIABLES_AUTOCONFIG,
    DEFAULT_MEASURAND,
    DOMAIN,
)
from custom_components.ocpp.enums import Profiles

from .stuck_charger import CP_ID, CPID, stuck_charger, wait_until

pytestmark = pytest.mark.timeout(30)
PROFILES = "SupportedFeatureProfiles"
SAMPLED = "MeterValuesSampledData"
STANDARD = "MeterValueSampleInterval"
VENDOR = "MeterValueInterval"


def config(cms: str) -> dict:
    """Return setup_config_entry parameters."""
    return {
        "cp_id": CP_ID,
        "cms": cms,
        "cp_settings": {
            CONF_FORCE_SMART_CHARGING: False,
            CONF_MONITORED_VARIABLES_AUTOCONFIG: True,
            CONF_METER_INTERVAL: 60,
        },
    }


def ac307k3(charger) -> None:
    """Answer the way the real charger was seen to."""
    charger.configuration |= {
        PROFILES: ("Core,RemoteTrigger,SmartCharging", True),
        SAMPLED: (DEFAULT_MEASURAND, True),
        VENDOR: ("30", False),
        "ChargeProfileMaxStackLevel": ("8", True),
        "ChargingScheduleAllowedChargingRateUnit": ("Current", True),
    }
    charger.alone = {
        PROFILES: "Core,RemoteTrigger",
        SAMPLED: None,
        STANDARD: None,
        "ChargeProfileMaxStackLevel": None,
    }


def full_reads(requests) -> int:
    """Count the requests for the full configuration list."""
    return sum(a == "GetConfiguration" and "key" not in p for a, p in requests)


def changes(requests) -> list[tuple[str, str]]:
    """Return the configuration changes requested."""
    return [(p["key"], p["value"]) for a, p in requests if a == "ChangeConfiguration"]


async def configure(hass, key, value):
    """Run the ocpp.configure action."""
    return await hass.services.async_call(
        DOMAIN,
        "configure",
        {"devid": CPID, "ocpp_key": key, "value": value},
        blocking=True,
        return_response=True,
    )


@pytest.mark.parametrize("setup_config_entry", [config("cms_q1")], indirect=True)
async def test_full_list_fills_in_short_answers(
    hass, socket_enabled, port, setup_config_entry, caplog
):
    """Smart charging is found, so the current limits work, with one full read."""
    async with stuck_charger(setup_config_entry, port, prepare=ac307k3) as (
        charger,
        cp,
    ):
        assert cp.supported_features & Profiles.SMART
        assert cp.supported_features & Profiles.REM
        assert full_reads(charger.setup_requests) == 1
        assert "Could not read the measurands" not in caplog.text
        # The list is read-only, so there is no advice to choose measurands
        assert "Automatic detection found only" not in caplog.text

        entity_id = f"number.{CPID}_maximum_current"
        await wait_until(lambda: hass.states.get(entity_id).state != "unavailable")
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 16}, blocking=True
        )
        profile = dict(charger.requests)["SetChargingProfile"]["csChargingProfiles"]
        assert profile["stackLevel"] == 8
        periods = profile["chargingSchedule"]["chargingSchedulePeriod"]
        assert periods[0]["limit"] == 16


@pytest.mark.parametrize("setup_config_entry", [config("cms_q2")], indirect=True)
@pytest.mark.parametrize("answer", ["nothing", "unknown"])
async def test_interval_under_the_chargers_own_name(
    hass, socket_enabled, port, setup_config_entry, answer
):
    """The interval is set under MeterValueInterval, and only when it differs."""

    def prepare(charger):
        ac307k3(charger)
        if answer == "unknown":
            del charger.alone[STANDARD]

    async with stuck_charger(setup_config_entry, port, prepare=prepare) as (
        charger,
        cp,
    ):
        sent = changes(charger.setup_requests)
        assert (VENDOR, "60") in sent
        assert STANDARD not in dict(sent)
        await cp.set_standard_configuration()
        assert not {STANDARD, VENDOR} & dict(changes(charger.requests)).keys()


@pytest.mark.parametrize("setup_config_entry", [config("cms_q3")], indirect=True)
async def test_standard_interval_name_comes_first(
    hass, socket_enabled, port, setup_config_entry
):
    """A charger that knows the standard key keeps using it."""

    def prepare(charger):
        charger.configuration |= {STANDARD: ("30", False), VENDOR: ("30", False)}

    async with stuck_charger(setup_config_entry, port, prepare=prepare) as (
        charger,
        _cp,
    ):
        assert changes(charger.setup_requests) == [(STANDARD, "60")]


@pytest.mark.parametrize("setup_config_entry", [config("cms_q4")], indirect=True)
async def test_a_failed_full_read_changes_nothing(
    hass, socket_enabled, port, setup_config_entry, monkeypatch
):
    """Without the full list, the short answer stands."""
    async with stuck_charger(setup_config_entry, port, prepare=ac307k3) as (
        _charger,
        cp,
    ):
        send = cp.call

        async def call_without_full_list(request, *args, **kwargs):
            if getattr(request, "key", "") is None:
                raise TimeoutError
            return await send(request, *args, **kwargs)

        monkeypatch.setattr(cp, "call", call_without_full_list)
        cp._full_configuration = None
        assert await cp.get_supported_features() == Profiles.CORE | Profiles.REM
        assert await cp.get_configuration(SAMPLED) is None


@pytest.mark.parametrize("setup_config_entry", [config("cms_q5")], indirect=True)
async def test_configure_action_reports_a_refusal(
    hass, socket_enabled, port, setup_config_entry, caplog
):
    """A refused change is an error; an accepted or needless one isn't."""
    caplog.set_level(logging.INFO)
    async with stuck_charger(setup_config_entry, port, prepare=ac307k3) as (
        charger,
        _cp,
    ):
        with pytest.raises(HomeAssistantError) as refused:
            await configure(hass, SAMPLED, "Power.Offered")
        assert refused.value.translation_key == "set_variables_error"
        assert "Rejected" in refused.value.translation_placeholders["message"]

        with pytest.raises(HomeAssistantError) as unknown:
            await configure(hass, "NoSuchKey", "1")
        assert "Unknown" in unknown.value.translation_placeholders["message"]

        charger.requests.clear()
        for _ in range(2):
            answer = await configure(hass, "HeartbeatInterval", "600")
            assert answer == {"reboot_required": False}
        assert changes(charger.requests) == [("HeartbeatInterval", "600")]
