"""Websocket commands for home activity.

  lovi/info             version and features, so the Lovi cloud can tell old hubs apart
  lovi/control          call a service and remember which person asked for it
  lovi/activity/recent  newest recorded changes (prototype: memory only)

All commands need an admin connection. The Lovi worker is the one that checks
the person's role and fills in `actor` from the signed login token. The app
never sends `actor` for a remote connection.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .attribution import CONTROL_DOMAINS, parse_actor

_LOGGER = logging.getLogger(__name__)

_REGISTERED_KEY = "activity_ws_registered"


def async_register_commands(hass: HomeAssistant, domain: str) -> None:
    """Register once per Home Assistant."""
    store = hass.data.setdefault(domain, {})
    if store.get(_REGISTERED_KEY):
        return
    store[_REGISTERED_KEY] = True
    websocket_api.async_register_command(hass, ws_info)
    websocket_api.async_register_command(hass, ws_control)
    websocket_api.async_register_command(hass, ws_recent)


def _runtime(hass: HomeAssistant):
    from . import DATA_KEY
    from ..const import DOMAIN

    return hass.data.get(DOMAIN, {}).get(DATA_KEY)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "lovi/info"})
@websocket_api.async_response
async def ws_info(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    from homeassistant.loader import async_get_integration

    from . import FEATURES
    from ..const import DOMAIN

    integration = await async_get_integration(hass, DOMAIN)
    features = list(FEATURES) if _runtime(hass) is not None else []
    connection.send_result(msg["id"], {"version": str(integration.version), "features": features})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "lovi/control",
        vol.Required("actor"): dict,
        vol.Required("domain"): str,
        vol.Required("service"): str,
        vol.Optional("service_data", default=dict): dict,
        vol.Optional("target"): dict,
    }
)
@websocket_api.async_response
async def ws_control(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Activity is not running")
        return
    try:
        actor = parse_actor(msg["actor"])
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_actor", str(err))
        return

    domain = msg["domain"]
    service = msg["service"]
    if domain not in CONTROL_DOMAINS:
        connection.send_error(msg["id"], "domain_not_allowed", f"{domain} cannot be controlled this way")
        return
    if not hass.services.has_service(domain, service):
        connection.send_error(msg["id"], "service_not_found", f"{domain}.{service} does not exist")
        return

    ctx = Context(user_id=connection.user.id)
    # Remember the person before the call. State changes can arrive before the
    # call returns.
    runtime.tracker.add_control(ctx.id, actor)
    try:
        await hass.services.async_call(
            domain,
            service,
            msg["service_data"],
            blocking=True,
            context=ctx,
            target=msg.get("target"),
        )
    except HomeAssistantError as err:
        connection.send_error(msg["id"], "service_failed", str(err))
        return
    connection.send_result(msg["id"], {"context_id": ctx.id})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "lovi/activity/recent",
        vol.Optional("limit", default=50): vol.All(int, vol.Range(min=1, max=500)),
        vol.Optional("entity_id"): str,
    }
)
@websocket_api.async_response
async def ws_recent(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Activity is not running")
        return
    connection.send_result(msg["id"], {"events": runtime.recent(msg["limit"], msg.get("entity_id"))})
