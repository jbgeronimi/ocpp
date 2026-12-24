"""Test starting a charger that stays in Finishing after a remote stop."""

import asyncio

import pytest
from homeassistant.exceptions import HomeAssistantError
from websockets.protocol import State

from custom_components.ocpp import chargepoint, ocppv16
from custom_components.ocpp.const import (
    CONF_RECOVER_FINISHING_AVAILABILITY,
    CONF_RECOVER_FINISHING_RESET,
    CONF_RECOVER_FINISHING_RESET_DELAY,
    CONF_RECOVER_FINISHING_START,
    CONF_RECOVER_FINISHING_STATUS,
)
from custom_components.ocpp.enums import HAChargerStatuses as cstat

from .charge_point_test import set_switch
from .stuck_charger import CP_ID, CPID, stuck_charger, wait_until

pytestmark = pytest.mark.timeout(30)
STATUS = (1, cstat.status_connector)

TRIGGER = "TriggerMessage"
START = "RemoteStartTransaction"
CYCLE = ["Inoperative", "Operative"]
RESET_ON = {
    CONF_RECOVER_FINISHING_RESET: True,
    CONF_RECOVER_FINISHING_RESET_DELAY: 0.1,
}
ALL_OFF = {
    CONF_RECOVER_FINISHING_STATUS: False,
    CONF_RECOVER_FINISHING_START: False,
    CONF_RECOVER_FINISHING_AVAILABILITY: False,
}


def config(cms: str, **settings) -> dict:
    """Return setup_config_entry parameters."""
    return {"cp_id": CP_ID, "cms": cms, "cp_settings": settings}


@pytest.fixture(autouse=True)
def short_waits(monkeypatch):
    """Don't sit through the time a real charger is given."""
    monkeypatch.setattr(ocppv16, "FINISHING_STEP_WAIT", 0.3)
    monkeypatch.setattr(ocppv16, "FINISHING_RESET_WAIT", 1)


async def charge_and_stop(hass, charger, cp):
    """Run a session and end it from HA, which leaves the charger stuck."""
    await charger.report("Preparing")
    await set_switch(hass, CPID, "charge_control", True)
    await wait_until(lambda: cp._metrics[STATUS].value == "Charging")
    await set_switch(hass, CPID, "charge_control", False)
    await wait_until(
        lambda: cp._metrics[STATUS].value == "Finishing" and not cp._active_tx.get(1)
    )
    assert charger.names() == [START, "RemoteStopTransaction"]
    charger.requests.clear()


@pytest.mark.parametrize(
    ("setup_config_entry", "cured_by", "requests", "charges"),
    [
        (config("cms_f1"), "trigger", [TRIGGER, START], True),
        (config("cms_f2"), "start", [TRIGGER, START], True),
        (config("cms_f3"), "availability", [TRIGGER, START, *CYCLE, START], True),
        # Reset is the last resort, and only on request
        (config("cms_f4"), "reset", [TRIGGER, START, *CYCLE, START], False),
        # Steps that are off are left out
        (
            config("cms_f5", **{CONF_RECOVER_FINISHING_STATUS: False}),
            "start",
            [START],
            True,
        ),
        (
            config("cms_f6", **{CONF_RECOVER_FINISHING_START: False}),
            "availability",
            [TRIGGER, *CYCLE, START],
            True,
        ),
        (
            config("cms_f7", **{CONF_RECOVER_FINISHING_AVAILABILITY: False}),
            "availability",
            [TRIGGER, START],
            False,
        ),
        # With all of them off, one plain request as for any other charger
        (config("cms_f8", **ALL_OFF), None, [START], False),
    ],
    indirect=["setup_config_entry"],
)
async def test_steps_run_in_order_until_one_works(
    hass, socket_enabled, port, setup_config_entry, cured_by, requests, charges
):
    """The Charge Control switch restarts a stuck charger with the first step able to."""
    async with stuck_charger(setup_config_entry, port, cured_by) as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        await set_switch(hass, CPID, "charge_control", True)
        if charges:
            await wait_until(lambda: cp._metrics[STATUS].value == "Charging")
        assert charger.names() == requests
        assert bool(cp._active_tx.get(1)) is charges
        assert not cp._recoveries
        assert not cp._recovery_inoperative


@pytest.mark.parametrize(
    "setup_config_entry", [config("cms_reset", **RESET_ON)], indirect=True
)
@pytest.mark.parametrize("boots", [True, False])
async def test_soft_reset_when_enabled(
    hass, socket_enabled, port, setup_config_entry, boots
):
    """The start is repeated once the charger is back; without it, it fails."""
    async with stuck_charger(setup_config_entry, port, "reset") as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        charger.boots_after_reset = boots
        turn_on = set_switch(hass, CPID, "charge_control", True)
        if boots:
            await turn_on
            await wait_until(lambda: cp._metrics[STATUS].value == "Charging")
        else:
            with pytest.raises(HomeAssistantError, match="unavailable"):
                await turn_on
            assert cp._metrics[STATUS].value == "Finishing"
        expected = [TRIGGER, START, *CYCLE, START, "Reset"]
        assert charger.names() == expected + [START] * boots
        assert dict(charger.requests)["Reset"] == {"type": "Soft"}
        assert not cp._recoveries


@pytest.mark.parametrize(
    "setup_config_entry", [config("cms_other", **RESET_ON)], indirect=True
)
async def test_no_reset_while_another_connector_charges(
    hass, socket_enabled, port, setup_config_entry
):
    """A reset would end the other connector's session."""
    async with stuck_charger(setup_config_entry, port, "reset") as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        cp._active_tx[2] = 77
        await set_switch(hass, CPID, "charge_control", True)
        assert "Reset" not in charger.names()


@pytest.mark.parametrize("setup_config_entry", [config("cms_acc")], indirect=True)
async def test_accepted_start_without_effect_goes_on(
    hass, socket_enabled, port, setup_config_entry
):
    """An Accepted that changes nothing doesn't count as working."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        charger.accepts_without_starting = True
        with pytest.raises(HomeAssistantError, match="did not begin a session"):
            await cp.start_transaction(1)
        assert charger.names() == [TRIGGER, START, *CYCLE, START]


@pytest.mark.parametrize(
    "setup_config_entry", [config("cms_direct", **ALL_OFF, **RESET_ON)], indirect=True
)
@pytest.mark.parametrize("answers_reset", [True, False])
@pytest.mark.parametrize(("ignored", "starts"), [(0, 1), (2, 3), (9, 3)])
async def test_start_is_repeated_until_a_session_begins_after_a_reset(
    hass,
    socket_enabled,
    port,
    setup_config_entry,
    caplog,
    ignored,
    starts,
    answers_reset,
):
    """The AC307K3 accepts a start right after its reset without acting on it.

    With steps 1 to 3 off, the reset is the first thing sent. The charger can
    restart before its answer to the reset arrives.
    """
    async with stuck_charger(setup_config_entry, port, "reset") as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        charger.ignored_starts_after_boot = ignored
        if not answers_reset:
            charger.silent.add("Reset")
        if starts > ignored:
            assert await cp.start_transaction(1) is True
            assert cp._active_tx.get(1)
        else:
            with pytest.raises(HomeAssistantError, match="did not begin a session"):
                await cp.start_transaction(1)
        assert charger.names() == ["Reset"] + [START] * starts
        assert ("connector 1 started from Finishing" in caplog.text) is (
            starts > ignored
        )


@pytest.mark.parametrize(
    "setup_config_entry",
    [
        config(
            "cms_delay",
            **ALL_OFF,
            **{**RESET_ON, CONF_RECOVER_FINISHING_RESET_DELAY: 1},
        )
    ],
    indirect=True,
)
async def test_start_waits_after_a_reset(
    hass, socket_enabled, port, setup_config_entry
):
    """The charger gets the configured time between its status and the start."""
    async with stuck_charger(setup_config_entry, port, "reset") as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        request = asyncio.create_task(cp.start_transaction(1))
        await wait_until(lambda: cp._metrics[STATUS].value == "Preparing")
        reported = asyncio.get_running_loop().time()
        await wait_until(lambda: START in charger.names())
        assert asyncio.get_running_loop().time() - reported > 0.8
        assert await request is True


@pytest.mark.parametrize("setup_config_entry", [config("cms_unplug")], indirect=True)
async def test_unplugged_connector_gets_one_plain_start(
    hass, socket_enabled, port, setup_config_entry
):
    """Available after the status request: the start may wait for a car."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        charger.status = "Available"
        charger.accepts_without_starting = True
        assert await cp.start_transaction(1) is True
        assert charger.names() == [TRIGGER, START]


@pytest.mark.parametrize("setup_config_entry", [config("cms_silent")], indirect=True)
async def test_unanswered_requests_only_fail_their_step(
    hass, socket_enabled, port, setup_config_entry
):
    """No answer to a step is no reason to give up on the next one."""
    async with stuck_charger(setup_config_entry, port, "start") as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        cp._response_timeout = 0.2
        charger.silent = {TRIGGER, "ChangeAvailability"}
        charger.answers = {START: "Rejected"}
        assert await cp.start_transaction(1) is False
        # Operative is repeated, because the connector may be Inoperative
        await wait_until(lambda: charger.names().count("Operative") == 2)
        assert cp._recovery_inoperative == {1}


@pytest.mark.parametrize("setup_config_entry", [config("cms_stop")], indirect=True)
@pytest.mark.parametrize("cancel", ["stop", "unavailable"])
async def test_stop_cancels_the_recovery(
    hass, socket_enabled, port, setup_config_entry, monkeypatch, cancel
):
    """Charging doesn't start after a stop, and off stays off."""
    monkeypatch.setattr(ocppv16, "FINISHING_STEP_WAIT", 5)
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        request = asyncio.create_task(cp.start_transaction(1))
        await wait_until(lambda: "Inoperative" in charger.names())
        # A second start doesn't run a second recovery
        assert await cp.start_transaction(1) is False
        if cancel == "stop":
            assert await cp.stop_transaction(1) is True
        else:
            assert await cp.set_availability(False, connector_id=1) is True
        assert await request is False
        last = CYCLE if cancel == "stop" else ["Inoperative", "Inoperative"]
        assert charger.names() == [TRIGGER, START, *last]


@pytest.mark.parametrize("setup_config_entry", [config("cms_drop")], indirect=True)
async def test_connector_is_operative_again_after_a_drop(
    hass, socket_enabled, port, setup_config_entry, monkeypatch
):
    """Losing the connection half way doesn't leave the connector disabled."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        await charge_and_stop(hass, charger, cp)
        monkeypatch.setattr(ocppv16, "FINISHING_STEP_WAIT", 5)
        request = asyncio.create_task(cp.start_transaction(1))
        await wait_until(lambda: "Inoperative" in charger.names())
        await charger.disconnect()
        request.cancel()
        await asyncio.wait({request})
        await hass.async_block_till_done()
        assert cp._recovery_inoperative == {1}

        monkeypatch.setattr(chargepoint, "MONITOR_BACKSTOP_DELAY", 0.1)
        await charger.connect(boot=False)
        await wait_until(lambda: not cp._recovery_inoperative)
        assert charger.names()[-1] == "Operative"
        assert charger.ws.state is State.OPEN


@pytest.mark.parametrize("setup_config_entry", [config("cms_late")], indirect=True)
async def test_late_stop_is_not_taken_for_a_start(
    hass, socket_enabled, port, setup_config_entry
):
    """The end of the previous session arriving late doesn't end the recovery."""
    async with stuck_charger(setup_config_entry, port, "availability") as (charger, cp):
        await charger.report("Preparing")
        await set_switch(hass, CPID, "charge_control", True)
        await wait_until(lambda: cp._metrics[STATUS].value == "Charging")
        await charger.report("Finishing")
        await wait_until(lambda: cp._metrics[STATUS].value == "Finishing")
        charger.requests.clear()
        request = asyncio.create_task(cp.start_transaction(1))
        await wait_until(lambda: "Inoperative" in charger.names())
        await charger.send(
            "StopTransaction",
            {
                "transactionId": charger.transaction_id,
                "meterStop": 2000,
                "timestamp": "2026-12-23T13:00:00Z",
            },
        )
        assert await request is True
        assert charger.names() == [TRIGGER, START, *CYCLE, START]


@pytest.mark.parametrize("setup_config_entry", [config("cms_plain")], indirect=True)
async def test_other_states_start_as_before(
    hass, socket_enabled, port, setup_config_entry
):
    """A refusal in any other state is final after one request."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        await charger.report("Preparing")
        await wait_until(lambda: cp._metrics[STATUS].value == "Preparing")
        charger.answers = {START: "Rejected"}
        assert await cp.start_transaction(1) is False
        assert charger.names() == [START]


@pytest.mark.parametrize("setup_config_entry", [config("cms_open")], indirect=True)
async def test_switch_is_on_while_a_session_is_open(
    hass, socket_enabled, port, setup_config_entry
):
    """A second press before the car draws power stops, instead of starting again."""
    entity_id = f"switch.{CPID}_charge_control"

    def shows(state):
        return lambda: hass.states.get(entity_id).state == state

    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        charger.status_on_start = "Preparing"
        await charger.report("Preparing")
        await wait_until(lambda: cp._metrics[STATUS].value == "Preparing")
        await wait_until(shows("off"))
        for _ in range(2):
            await hass.services.async_call(
                "switch", "toggle", {"entity_id": entity_id}, blocking=True
            )
            if charger.names()[-1] == START:
                await wait_until(lambda: cp._active_tx.get(1))
                await wait_until(shows("on"))
        assert charger.names() == [START, "RemoteStopTransaction"]
        await wait_until(shows("off"))


@pytest.mark.parametrize("setup_config_entry", [config("cms_lost_stop")], indirect=True)
async def test_switch_is_off_in_finishing_without_a_stop_transaction(
    hass, socket_enabled, port, setup_config_entry
):
    """A lost StopTransaction doesn't leave the switch on, blocking a new start."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        await charger.report("Preparing")
        await set_switch(hass, CPID, "charge_control", True)
        state = f"switch.{CPID}_charge_control"
        # The switch can be on before the charger has reported Charging
        await wait_until(lambda: cp._metrics[STATUS].value == "Charging")
        await wait_until(lambda: hass.states.get(state).state == "on")
        await charger.report("Finishing")
        await wait_until(lambda: hass.states.get(state).state == "off")
        assert cp._active_tx.get(1)
