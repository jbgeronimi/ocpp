"""Test invalid text, lost requests and the state after a reconnect."""

import asyncio
import json
import time

import pytest
from homeassistant.exceptions import HomeAssistantError
from ocpp.exceptions import OCPPError
from websockets.protocol import State

from custom_components.ocpp import chargepoint
from custom_components.ocpp.enums import (
    HAChargerServices as csvcs,
    HAChargerStatuses as cstat,
)

from .stuck_charger import CP_ID, CPID, stuck_charger, wait_until

pytestmark = pytest.mark.timeout(30)
STATUS = (1, cstat.status_connector)


def config(cms: str, **settings) -> dict:
    """Return setup_config_entry parameters."""
    return {"cp_id": CP_ID, "cms": cms, "cp_settings": settings}


def start(central):
    """Ask for a start the way the Charge Control switch does."""
    return central.set_charger_state(
        CPID, csvcs.service_charge_start.name, True, connector_id=1
    )


@pytest.mark.parametrize("setup_config_entry", [config("cms_utf8")], indirect=True)
async def test_invalid_utf8_keeps_the_connection(
    hass, socket_enabled, port, setup_config_entry, caplog
):
    """A corrupt byte costs at most its own message, not the connection."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        # In a free text field: the message still counts.
        payload = {
            "connectorId": 1,
            "errorCode": "NoError",
            "status": "Preparing",
            "info": "@@",
        }
        raw = json.dumps([2, "bad-1", "StatusNotification", payload]).encode()
        await charger.ws.send(raw.replace(b"@@", b"\xff\xfe"), text=True)
        await wait_until(lambda: cp._metrics[STATUS].value == "Preparing")

        # In the structure: that message is lost, later ones are not.
        await charger.ws.send(b'[2,"bad-2",\xff"Status', text=True)
        await charger.report("Finishing")
        await wait_until(lambda: cp._metrics[STATUS].value == "Finishing")

        assert charger.ws.state is State.OPEN
        assert cp._metrics[(0, cstat.reconnects)].value == 0
    assert "sent invalid UTF-8" in caplog.text
    assert "bytes ff at position" in caplog.text


@pytest.mark.parametrize("setup_config_entry", [config("cms_utf8_ans")], indirect=True)
async def test_invalid_utf8_in_an_answer(
    hass, socket_enabled, port, setup_config_entry
):
    """An answer corrupted at the reported position 45 fails only its request."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        charger.silent.add("RemoteStartTransaction")
        request = asyncio.create_task(start(setup_config_entry))
        await wait_until(lambda: cp._awaited is not None)
        raw = bytearray(
            json.dumps(
                [3, cp._awaited[0], {"status": "Accepted"}], separators=(",", ":")
            ).encode()
        )
        raw[45] = 0xFF
        await charger.ws.send(bytes(raw), text=True)
        with pytest.raises(OCPPError, match="Accepted"):
            await request

        charger.silent.clear()
        assert await start(setup_config_entry) is True
        assert charger.ws.state is State.OPEN


@pytest.mark.parametrize("setup_config_entry", [config("cms_lost")], indirect=True)
async def test_request_fails_when_its_connection_is_lost(
    hass, socket_enabled, port, setup_config_entry
):
    """Neither the request nor the next one waits for the response timeout."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        charger.silent.add("RemoteStartTransaction")
        request = asyncio.create_task(start(setup_config_entry))
        await wait_until(lambda: "RemoteStartTransaction" in charger.names())
        began = time.monotonic()
        await charger.disconnect()
        with pytest.raises(HomeAssistantError, match="connection to the charger"):
            await request

        charger.silent.clear()
        await charger.connect(boot=False)
        await wait_until(lambda: cp._metrics[(0, cstat.reconnects)].value == 1)
        assert await start(setup_config_entry) is True
        assert time.monotonic() - began < cp._response_timeout / 2


@pytest.mark.parametrize("setup_config_entry", [config("cms_late")], indirect=True)
async def test_late_answers_are_dropped_on_reconnect(
    hass, socket_enabled, port, setup_config_entry, caplog
):
    """Answers left over from the old connection are not matched to a request."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        for key in ("late-1", "late-2"):
            await charger.ws.send(json.dumps([3, key, {"status": "Accepted"}]))
        await wait_until(lambda: cp._response_queue.qsize() == 2)
        await charger.disconnect()
        await charger.connect(boot=False)
        await wait_until(lambda: cp._metrics[(0, cstat.reconnects)].value == 1)
        assert await start(setup_config_entry) is True
    assert "Ignoring response with unknown unique id" not in caplog.text


@pytest.mark.parametrize("setup_config_entry", [config("cms_resync")], indirect=True)
@pytest.mark.parametrize("reports", [False, True])
async def test_status_is_read_again_after_a_reconnect(
    hass, socket_enabled, port, setup_config_entry, monkeypatch, reports
):
    """Only a connector that says nothing itself is asked for its status."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        monkeypatch.setattr(chargepoint, "MONITOR_BACKSTOP_DELAY", 0.3)
        await charger.disconnect()
        charger.status = "Finishing"
        charger.reports_status_on_connect = reports
        await charger.connect(boot=False)
        await wait_until(lambda: cp._metrics[STATUS].value == "Finishing")
        await asyncio.sleep(0.5)
        assert charger.names() == ([] if reports else ["TriggerMessage"])
        assert cp._resync_due is False


@pytest.mark.parametrize("setup_config_entry", [config("cms_setup")], indirect=True)
async def test_setup_cut_short_is_repeated(
    hass, socket_enabled, port, setup_config_entry
):
    """Defaults read from a lost connection don't count as a finished setup."""
    async with stuck_charger(setup_config_entry, port) as (charger, cp):
        cp.post_connect_success = False
        charger.silent.add("GetConfiguration")
        setup = asyncio.create_task(cp.post_connect())
        await wait_until(lambda: "GetConfiguration" in charger.names())
        await charger.disconnect()
        await setup
        assert cp.post_connect_success is False
