"""Simulated OCPP 1.6 charger with the faults reported for the AC307K3.

It talks raw websocket frames, because the faults include text that no
well-behaved client library can send. How the real charger behaves beyond its
logs is unknown: `cured_by` picks what brings the simulated one out of Finishing.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
import json

import websockets
from websockets.exceptions import ConnectionClosed

CP_ID = "CP_stuck"
CPID = "test_cpid"


class StuckCharger:
    """One connector that stays in Finishing after a RemoteStopTransaction."""

    def __init__(self, port: int, cured_by: str | None = None):
        """Set which request, if any, brings the charger out of Finishing."""
        self.port = port
        self.cured_by = cured_by
        self.status = "Available"
        self.requests: list[tuple[str, dict]] = []
        self.setup_requests: list[tuple[str, dict]] = []
        # Requests that get no answer, or this answer instead of the usual one.
        self.silent: set[str] = set()
        self.answers: dict[str, str] = {}
        self.reports_status_on_connect = True
        self.accepts_without_starting = False
        self.boots_after_reset = True
        self.available_after_boot = True
        # Starts accepted without effect after a reset, as the AC307K3 does.
        self.ignored_starts_after_boot = 0
        # The status when a session begins: Preparing until the car draws power.
        self.status_on_start = "Charging"
        self.meter_start = 1000
        self.transaction_id = 0
        self.message_id = 0
        # Every key as (value, read-only), and what a request for one key alone
        # gets instead of its row, where that differs: None is an empty answer.
        self.configuration: dict[str, tuple[str, bool]] = {
            "SupportedFeatureProfiles": ("Core,RemoteTrigger", True),
            "NumberOfConnectors": ("1", True),
            "HeartbeatInterval": ("300", False),
        }
        self.alone: dict[str, str | None] = {}
        self.ws = None
        self.receiver: asyncio.Task | None = None
        self.background: set[asyncio.Task] = set()

    async def connect(self, boot: bool = True) -> None:
        """Open a connection the way the charger does."""
        self.ws = await websockets.connect(
            f"ws://127.0.0.1:{self.port}/{CP_ID}", subprotocols=["ocpp1.6"]
        )
        self.receiver = asyncio.create_task(self._receive(self.ws))
        if boot:
            await self.send(
                "BootNotification",
                {"chargePointVendor": "EVSE", "chargePointModel": "AC307K3"},
            )
        if self.reports_status_on_connect:
            await self.report()

    async def disconnect(self) -> None:
        """Close the connection and stop reading from it."""
        if self.ws is not None:
            await self.ws.close()
        if self.receiver is not None:
            await asyncio.wait({self.receiver})

    async def send(self, action: str, payload: dict) -> None:
        """Send a request; answers to it are only read, not awaited."""
        self.message_id += 1
        await self.ws.send(json.dumps([2, f"cp-{self.message_id}", action, payload]))

    async def report(self, status: str | None = None) -> None:
        """Send a StatusNotification for the connector."""
        if status is not None:
            self.status = status
        await self.send(
            "StatusNotification",
            {"connectorId": 1, "errorCode": "NoError", "status": self.status},
        )

    async def measure(self, energy: int, current: float) -> None:
        """Send MeterValues for the open transaction, labelled as the AC307K3 does.

        Energy and total power carry phase L1 although they cover all phases.
        """
        volts = {"L1": 237.4, "L2": 235.6, "L3": 232.2}
        power = sum(volts.values()) * current / 1000
        samples = [
            ("Energy.Active.Import.Register", "L1", "Wh", energy),
            *(("Current.Import", phase, "A", current) for phase in volts),
            *(("Voltage", phase, "V", value) for phase, value in volts.items()),
            ("Power.Active.Import", "L1", "kW", round(power, 2)),
        ]
        sampled = [
            {
                "measurand": measurand,
                "phase": phase,
                "unit": unit,
                "value": str(value),
                "context": "Sample.Periodic",
                "format": "Raw",
            }
            for measurand, phase, unit, value in samples
        ]
        await self.send(
            "MeterValues",
            {
                "connectorId": 1,
                "transactionId": self.transaction_id,
                "meterValue": [
                    {"timestamp": "2026-12-28T09:00:25Z", "sampledValue": sampled}
                ],
            },
        )

    def names(self) -> list[str]:
        """Return the requests received, availability changes with their type."""
        return [
            payload["type"] if action == "ChangeAvailability" else action
            for action, payload in self.requests
        ]

    async def _receive(self, ws) -> None:
        with suppress(ConnectionClosed):
            async for raw in ws:
                kind, key, *rest = json.loads(raw)
                if kind == 3 and "transactionId" in rest[0]:
                    self.transaction_id = rest[0]["transactionId"]
                    await self.report(self.status_on_start)
                if kind != 2:
                    continue
                action, payload = rest
                self.requests.append((action, payload))
                if action in self.silent:
                    if action == "Reset":
                        # Gone before its answer
                        task = asyncio.create_task(self._on_Reset(payload)[1]())
                        self.background.add(task)
                        task.add_done_callback(self.background.discard)
                    continue
                handler = getattr(self, f"_on_{action}", None)
                answer, follow_up = (
                    handler(payload) if handler else ({"status": "Accepted"}, None)
                )
                if action in self.answers:
                    answer, follow_up = {"status": self.answers[action]}, None
                await ws.send(json.dumps([3, key, answer]))
                if follow_up is not None:
                    task = asyncio.create_task(follow_up())
                    self.background.add(task)
                    task.add_done_callback(self.background.discard)

    def _on_GetConfiguration(self, payload):
        rows = {
            key: {"key": key, "readonly": read_only, "value": value}
            for key, (value, read_only) in self.configuration.items()
        }
        if "key" not in payload:
            return {"configurationKey": list(rows.values())}, None
        (key,) = payload["key"]
        if key in self.alone:
            if self.alone[key] is None:
                return {"configurationKey": []}, None
            return {"configurationKey": [{**rows[key], "value": self.alone[key]}]}, None
        if key not in rows:
            return {"configurationKey": [], "unknownKey": [key]}, None
        return {"configurationKey": [rows[key]]}, None

    def _on_ChangeConfiguration(self, payload):
        value, read_only = self.configuration.get(payload["key"], ("", True))
        if read_only:
            return {"status": "Rejected"}, None
        self.configuration[payload["key"]] = (payload["value"], False)
        return {"status": "Accepted"}, None

    def _on_TriggerMessage(self, payload):
        if payload["requestedMessage"] != "StatusNotification":
            return {"status": "Rejected"}, None
        if self.cured_by == "trigger" and self.status == "Finishing":
            self.status = "Preparing"
        return {"status": "Accepted"}, self.report

    def _on_RemoteStartTransaction(self, payload):
        if self.ignored_starts_after_boot and "Reset" in self.names():
            self.ignored_starts_after_boot -= 1
            return {"status": "Accepted"}, None
        if self.accepts_without_starting:
            return {"status": "Accepted"}, None
        if self.status == "Finishing" and self.cured_by != "start":
            return {"status": "Rejected"}, None

        async def start():
            await self.send(
                "StartTransaction",
                {
                    "connectorId": 1,
                    "idTag": payload["idTag"],
                    "meterStart": self.meter_start,
                    "timestamp": "2026-12-23T12:00:00Z",
                },
            )

        return {"status": "Accepted"}, start

    def _on_RemoteStopTransaction(self, payload):
        async def stop():
            await self.report("Finishing")
            await self.send(
                "StopTransaction",
                {
                    "transactionId": payload["transactionId"],
                    "meterStop": 2000,
                    "timestamp": "2026-12-23T13:00:00Z",
                    "reason": "Remote",
                },
            )

        return {"status": "Accepted"}, stop

    def _on_ChangeAvailability(self, payload):
        if self.cured_by != "availability":
            return {"status": "Accepted"}, None

        async def change():
            operative = payload["type"] == "Operative"
            await self.report("Preparing" if operative else "Unavailable")

        return {"status": "Accepted"}, change

    def _on_Reset(self, payload):
        async def restart():
            self.silent.discard("Reset")
            await self.disconnect()
            if not self.boots_after_reset:
                return
            if self.available_after_boot:
                self.status = "Preparing"
            await self.connect()

        return {"status": "Accepted"}, restart


@asynccontextmanager
async def stuck_charger(
    central, port: int, cured_by: str | None = None, prepare=None
) -> AsyncGenerator[tuple[StuckCharger, object]]:
    """Connect a simulated charger and wait until the integration set it up.

    `prepare` can change the charger before it connects.
    """
    charger = StuckCharger(port, cured_by)
    if prepare is not None:
        prepare(charger)
    await charger.connect()
    try:
        async with asyncio.timeout(10):
            while (cp := central.charge_points.get(CP_ID)) is None or (
                not cp.post_connect_success or "Operative" not in charger.names()
            ):
                await asyncio.sleep(0.01)
            # The last requests of the setup
            while charger.names()[-1] != "TriggerMessage" or cp._call_lock.locked():
                await asyncio.sleep(0.01)
        charger.setup_requests = list(charger.requests)
        charger.requests.clear()
        yield charger, cp
    finally:
        for task in charger.background:
            task.cancel()
        await charger.disconnect()


async def wait_until(condition, timeout: float = 5) -> None:
    """Wait for something the messages in flight will bring about."""
    async with asyncio.timeout(timeout):
        while not condition():
            await asyncio.sleep(0.01)
