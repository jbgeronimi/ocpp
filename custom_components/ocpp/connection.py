"""Websocket connection that keeps working when a charger sends invalid text."""

import logging

from websockets.asyncio.server import ServerConnection

_LOGGER: logging.Logger = logging.getLogger(__package__)


class TolerantServerConnection(ServerConnection):
    """Replace invalid UTF-8 instead of closing the connection.

    A text frame has to be valid UTF-8, and websockets closes the connection
    with code 1007 when it isn't. One corrupt byte then ends the session and
    any request in progress. With the byte replaced, only that message can fail:
    python-ocpp rejects it if it is no longer valid JSON or valid OCPP.
    """

    async def recv(self, decode: bool | None = None) -> str | bytes:
        """Receive a message, decoding it here unless the caller chose how."""
        if decode is not None:
            return await super().recv(decode)
        data = await super().recv(decode=False)
        try:
            return data.decode()
        except UnicodeDecodeError as ex:
            # Only the bytes in question: the message can hold an RFID tag.
            _LOGGER.warning(
                "Charger at %s sent invalid UTF-8 (%s, bytes %s at position %s of %s); "
                "replaced it and kept the connection open",
                self.request.path.rpartition("/")[2] if self.request else "unknown",
                ex.reason,
                data[ex.start : ex.end].hex(" "),
                ex.start,
                len(data),
            )
            return data.decode(errors="replace")
