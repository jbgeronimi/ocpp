"""Test current limits, waiting for the car and reconnects as seen on an AC307K3.

The behaviour comes from a recorded session of the real charger on SteVe,
2026-12-28: it obeys a TxProfile of 6 A, but accepts one of 0 A and then charges
at full current; it stays in Preparing with an open transaction until the car
wakes; and it can reconnect while charging, sending BootNotification again and
keeping its transaction.
"""

import pytest

from custom_components.ocpp.const import (
    CONF_MINIMUM_CURRENT,
    CONF_RECOVER_FINISHING_AVAILABILITY,
    CONF_RECOVER_FINISHING_RESET,
    CONF_RECOVER_FINISHING_RESET_DELAY,
    CONF_RECOVER_FINISHING_START,
    CONF_RECOVER_FINISHING_STATUS,
    DOMAIN,
)
from custom_components.ocpp.enums import (
    HAChargerSession as csess,
    HAChargerStatuses as cstat,
)

from .charge_point_test import set_switch
from .stuck_charger import CP_ID, CPID, stuck_charger, wait_until
from .test_configuration_quirks import ac307k3

pytestmark = pytest.mark.timeout(30)
STATUS = (1, cstat.status_connector)
START = "RemoteStartTransaction"
SWITCH = f"switch.{CPID}_charge_control"


def config(cms: str, **settings) -> dict:
    """Return setup_config_entry parameters."""
    return {"cp_id": CP_ID, "cms": cms, "cp_settings": settings}


def on_steve(charger) -> None:
    """Behave the way the charger did on SteVe."""
    ac307k3(charger)
    charger.meter_start = 0
    charger.status_on_start = "Preparing"


async def open_session(hass, charger, cp):
    """Start from HA with the car asleep, which leaves the charger in Preparing."""
    await charger.report("Preparing")
    await wait_until(lambda: cp._metrics[STATUS].value == "Preparing")
    await set_switch(hass, CPID, "charge_control", True)
    await wait_until(lambda: cp._active_tx.get(1) and charger.transaction_id)


async def charge(hass, charger, cp):
    """Start a session and have the car draw power."""
    await open_session(hass, charger, cp)
    await charger.report("Charging")
    await charger.measure(152, 9.2)
    await wait_until(lambda: energy(cp) == 0.152)
    charger.requests.clear()


def energy(cp):
    """Return the session energy shown, in kWh."""
    return cp._metrics[(1, csess.session_energy)].value


def sent_limits(charger) -> list[tuple[str, str, float]]:
    """Return purpose, unit and limit of every charging profile received."""
    profiles = [
        payload.get("csChargingProfiles") or payload.get("chargingProfile")
        for action, payload in charger.requests
        if action in ("SetChargingProfile", START)
    ]
    return [
        (
            profile["chargingProfilePurpose"],
            profile["chargingSchedule"]["chargingRateUnit"],
            period["limit"],
        )
        for profile in profiles
        if profile
        for period in profile["chargingSchedule"]["chargingSchedulePeriod"]
    ]


def tx_profile(unit: str, *limits: float) -> dict:
    """Return a custom profile with a period per limit."""
    return {
        "chargingProfileId": 8,
        "stackLevel": 0,
        "chargingProfileKind": "Relative",
        "chargingProfilePurpose": "TxProfile",
        "chargingSchedule": {
            "chargingRateUnit": unit,
            "chargingSchedulePeriod": [
                {"startPeriod": 60 * i, "limit": limit}
                for i, limit in enumerate(limits)
            ],
        },
    }


async def set_rate(hass, **data):
    """Run the ocpp.set_charge_rate action."""
    await hass.services.async_call(
        DOMAIN, "set_charge_rate", {"devid": CPID, "conn_id": 1, **data}, blocking=True
    )


@pytest.mark.parametrize("setup_config_entry", [config("cms_min")], indirect=True)
async def test_limits_are_at_least_the_minimum_and_in_amps(
    hass, socket_enabled, port, setup_config_entry
):
    """No way of setting a limit reaches the charger with less than 6 A."""
    async with stuck_charger(setup_config_entry, port, prepare=on_steve) as (
        charger,
        cp,
    ):
        await charge(hass, charger, cp)
        for slider, purpose in (
            ("session_current_limit", "TxProfile"),
            ("maximum_current", "ChargePointMaxProfile"),
        ):
            entity_id = f"number.{CPID}_{slider}"
            await wait_until(
                lambda entity_id=entity_id: (
                    hass.states.get(entity_id).state != "unavailable"
                )
            )
            for value, limit in ((0, 6), (5, 6), (6, 6), (10, 10)):
                charger.requests.clear()
                await hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": entity_id, "value": value},
                    blocking=True,
                )
                assert sent_limits(charger) == [(purpose, "A", limit)]
                # What the charger was sent, not what was asked for
                assert float(hass.states.get(entity_id).state) == limit

        station = "ChargePointMaxProfile"
        # Three phases of about 235 V
        for data, expected in (
            ({"limit_amps": 0}, [(station, "A", 6)]),
            ({"limit_watts": 0}, [(station, "A", 6)]),
            ({"limit_watts": 3000}, [(station, "A", 6)]),
            ({"limit_watts": 5000}, [(station, "A", 7.1)]),
            (
                {"custom_profile": tx_profile("A", 0, 16, 5.9)},
                [("TxProfile", "A", 6), ("TxProfile", "A", 16), ("TxProfile", "A", 6)],
            ),
            # Not in amps, so there is nothing to compare it with
            ({"custom_profile": tx_profile("W", 1000)}, [("TxProfile", "W", 1000)]),
        ):
            charger.requests.clear()
            await set_rate(hass, **data)
            assert sent_limits(charger) == expected, data


@pytest.mark.parametrize("setup_config_entry", [config("cms_min_st")], indirect=True)
async def test_start_with_a_low_limit(hass, socket_enabled, port, setup_config_entry):
    """A start limited to less than the minimum starts at the minimum."""
    async with stuck_charger(setup_config_entry, port, prepare=on_steve) as (
        charger,
        cp,
    ):
        assert await cp.start_transaction(1, limit_amps=2) is True
        assert sent_limits(charger) == [("TxProfile", "A", 6)]


@pytest.mark.parametrize(
    "setup_config_entry",
    [config("cms_min_0", **{CONF_MINIMUM_CURRENT: 0})],
    indirect=True,
)
async def test_no_minimum_when_set_to_zero(
    hass, socket_enabled, port, setup_config_entry
):
    """Chargers that pause at 0 A can still be sent 0 A."""
    async with stuck_charger(setup_config_entry, port, prepare=on_steve) as (
        charger,
        _,
    ):
        await set_rate(hass, limit_amps=0)
        await set_rate(hass, custom_profile=tx_profile("A", 0))
        assert [limit for *_, limit in sent_limits(charger)] == [0, 0]


@pytest.mark.parametrize(
    "setup_config_entry",
    [
        config(
            "cms_wait",
            **{
                CONF_RECOVER_FINISHING_STATUS: False,
                CONF_RECOVER_FINISHING_START: False,
                CONF_RECOVER_FINISHING_AVAILABILITY: False,
                CONF_RECOVER_FINISHING_RESET: True,
                CONF_RECOVER_FINISHING_RESET_DELAY: 0.1,
            },
        )
    ],
    indirect=True,
)
async def test_preparing_with_a_session_waits_for_the_car(
    hass, socket_enabled, port, setup_config_entry, caplog
):
    """Neither the start after a reset nor another one fails while the car sleeps."""
    async with stuck_charger(setup_config_entry, port, "reset", on_steve) as (
        charger,
        cp,
    ):
        await charge(hass, charger, cp)
        await set_switch(hass, CPID, "charge_control", False)
        await wait_until(
            lambda: (
                cp._metrics[STATUS].value == "Finishing" and not cp._active_tx.get(1)
            )
        )
        charger.requests.clear()

        assert await cp.start_transaction(1) is True
        assert charger.names() == ["Reset", START]
        await wait_until(lambda: cp._metrics[STATUS].value == "Preparing")
        await wait_until(lambda: hass.states.get(SWITCH).state == "on")
        session = cp._active_tx[1]

        # The charger refuses a second start, which is no failure
        charger.answers = {START: "Rejected"}
        assert await cp.start_transaction(1) is True
        assert "waiting for the car" in caplog.text
        assert "Failed with response" not in caplog.text
        assert cp._active_tx[1] == session
        # Its limit was not applied, so that one is reported
        assert await cp.start_transaction(1, limit_amps=10) is False
        charger.answers = {}

        await charger.report("Charging")
        await wait_until(lambda: cp._metrics[STATUS].value == "Charging")
        assert cp._active_tx[1] == session


@pytest.mark.parametrize("setup_config_entry", [config("cms_gone")], indirect=True)
async def test_start_replaces_a_session_the_charger_lost(
    hass, socket_enabled, port, setup_config_entry
):
    """A session left over from before a restart doesn't block a new start."""
    async with stuck_charger(setup_config_entry, port, prepare=on_steve) as (
        charger,
        cp,
    ):
        await open_session(hass, charger, cp)
        lost = cp._active_tx[1]
        assert await cp.start_transaction(1) is True
        await wait_until(lambda: cp._active_tx.get(1) not in (None, 0, lost))


@pytest.mark.parametrize("setup_config_entry", [config("cms_boot")], indirect=True)
@pytest.mark.parametrize("closes_first", [True, False])
async def test_session_survives_a_repeated_boot_notification(
    hass, socket_enabled, port, setup_config_entry, closes_first
):
    """The charger reconnects while charging, with or without closing first."""
    async with stuck_charger(setup_config_entry, port, prepare=on_steve) as (
        charger,
        cp,
    ):
        await charge(hass, charger, cp)
        session = cp._active_tx[1]
        started_at = cp._tx_started_at[1]
        for reconnects, reading in ((1, 370), (2, 587)):
            old = charger.ws
            if closes_first:
                await charger.disconnect()
            boots = cp.charger_generation
            await charger.connect(boot=True)
            await wait_until(
                lambda n=reconnects, boots=boots: (
                    cp._metrics[(0, cstat.reconnects)].value == n
                    and cp.charger_generation == boots + 1
                )
            )
            await charger.measure(reading, 9.2)
            await wait_until(lambda reading=reading: energy(cp) == reading / 1000)
            await wait_until(lambda old=old: old.close_code is not None)

            assert cp._active_tx[1] == session
            assert cp.session_transaction_id(1) == str(session)
            assert cp._tx_started_at[1] == started_at
            assert not cp._tx_indeterminate
            assert cp._metrics[STATUS].value == "Charging"
            await wait_until(lambda: hass.states.get(SWITCH).state == "on")
        # Nothing the charger could take as an end of the session
        assert not {START, "RemoteStopTransaction", "Reset", "ChangeAvailability"} & {
            action for action, _ in charger.requests
        }

        await set_switch(hass, CPID, "charge_control", False)
        stop = dict(charger.requests)["RemoteStopTransaction"]
        assert stop == {"transactionId": session}
        await wait_until(lambda: not cp._active_tx.get(1))
