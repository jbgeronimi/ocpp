"""This file is imported by home assistant, and can be used to define custom exceptions."""

from homeassistant.exceptions import HomeAssistantError


class ChargerDisconnectedError(HomeAssistantError):
    """The connection was lost while a request waited for its answer."""
