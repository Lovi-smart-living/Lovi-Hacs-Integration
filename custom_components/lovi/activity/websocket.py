"""Websocket commands for home activity.

  lovi/info             version and features, so the Lovi cloud can tell old hubs apart
  lovi/control          call a service and remember which person asked for it
  lovi/activity/recent  newest changes from memory (fast, lost on restart)
  lovi/activity/list    changes from the database, with filters and paging
  lovi/activity/clear   delete all history, or one person's history
  lovi/activity/stats   number of rows, oldest and newest, file size

The Lovi worker limits what a member or guest may read. For a member it sends
`area_ids` or `entity_ids` for their rooms. This hub does not know roles.

All commands need an admin connection. The Lovi worker is the one that checks
the person's role and fills in `actor` from the signed login token. The app
never sends `actor` for a remote connection.
"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound, ServiceValidationError
from homeassistant.helpers import config_validation as cv

from .attribution import CONTROL_DOMAINS, group_members, parse_actor, target_entity_ids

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
    websocket_api.async_register_command(hass, ws_list)
    websocket_api.async_register_command(hass, ws_clear)
    websocket_api.async_register_command(hass, ws_stats)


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
    connection.send_result(
        msg["id"],
        {"version": str(integration.version), "features": features, "control_domains": sorted(CONTROL_DOMAINS)},
    )


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "lovi/control",
        vol.Required("actor"): dict,
        vol.Required("domain"): str,
        vol.Required("service"): str,
        vol.Optional("service_data", default=dict): dict,
        vol.Optional("target"): cv.ENTITY_SERVICE_FIELDS,
    }
)
@websocket_api.async_response
async def ws_control(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    """Call a service like Home Assistant's own `call_service`, and remember who asked.

    The Lovi worker turns the app's `call_service` into this command, so the
    result and the error codes must be the same as `call_service`:
    result {"context": ...}; errors not_found, invalid_format,
    service_validation_error, home_assistant_error, unknown_error.
    """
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

    ctx = connection.context(msg)
    # Remember the person before the call. State changes can arrive before the
    # call returns.
    try:
        runtime.tracker.add_control(ctx.id, actor)
        # Slow devices confirm after Home Assistant drops the context (5 s).
        runtime.tracker.expect(
            ctx.id, actor, service, _with_group_members(hass, target_entity_ids(msg["service_data"], msg.get("target")))
        )
    except Exception:  # noqa: BLE001 - attribution must never block the command
        _LOGGER.exception("[ACTIVITY] Could not remember who sent a command")

    try:
        await hass.services.async_call(
            domain,
            service,
            msg["service_data"],
            blocking=True,
            context=ctx,
            target=msg.get("target"),
        )
    except ServiceNotFound as err:
        if err.domain == domain and err.service == service:
            connection.send_error(msg["id"], websocket_api.ERR_NOT_FOUND, f"Service {domain}.{service} not found.")
        else:
            connection.send_error(
                msg["id"],
                websocket_api.ERR_HOME_ASSISTANT_ERROR,
                f"Service {err.domain}.{err.service} called service {domain}.{service} which was not found.",
            )
    except vol.Invalid as err:
        connection.send_error(msg["id"], websocket_api.ERR_INVALID_FORMAT, str(err))
    except ServiceValidationError as err:
        connection.send_error(msg["id"], websocket_api.ERR_SERVICE_VALIDATION_ERROR, f"Validation error: {err}")
    except HomeAssistantError as err:
        _LOGGER.error("Error during service call to %s.%s: %s", domain, service, err)
        connection.send_error(msg["id"], websocket_api.ERR_HOME_ASSISTANT_ERROR, str(err))
    except Exception as err:  # noqa: BLE001
        _LOGGER.exception("Unexpected exception in lovi/control")
        connection.send_error(msg["id"], websocket_api.ERR_UNKNOWN_ERROR, str(err))
    else:
        connection.send_result(msg["id"], {"context": ctx})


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


_ID = vol.All(str, vol.Length(min=1, max=255))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "lovi/activity/list",
        vol.Optional("limit", default=50): vol.All(int, vol.Range(min=1, max=500)),
        vol.Optional("entity_id"): _ID,
        vol.Optional("entity_ids"): vol.All([_ID], vol.Length(max=1000)),
        vol.Optional("area_id"): _ID,
        vol.Optional("area_ids"): vol.All([_ID], vol.Length(max=200)),
        vol.Optional("actor_id"): _ID,
        vol.Optional("since"): vol.Coerce(float),
        vol.Optional("until"): vol.Coerce(float),
        vol.Optional("before_id"): vol.All(int, vol.Range(min=1)),
    }
)
@websocket_api.async_response
async def ws_list(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Activity is not running")
        return
    if runtime.store is None:
        connection.send_error(msg["id"], "no_database", "Activity history is not available yet")
        return

    entity_ids = msg.get("entity_ids")
    area_ids = msg.get("area_ids")
    if area_ids is not None:
        # Rooms are turned into entity ids here, from the current registry.
        # A device moved to another room shows its old events in the new room.
        from_areas = _entities_in_areas(hass, set(area_ids))
        entity_ids = from_areas if entity_ids is None else [e for e in entity_ids if e in set(from_areas)]

    try:
        events = await hass.async_add_executor_job(
            lambda: runtime.store.list(
                entity_id=msg.get("entity_id"),
                entity_ids=entity_ids,
                area_id=msg.get("area_id"),
                actor_id=msg.get("actor_id"),
                since=msg.get("since"),
                until=msg.get("until"),
                before_id=msg.get("before_id"),
                limit=msg["limit"],
            )
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception("[ACTIVITY] Could not read history")
        connection.send_error(msg["id"], "read_failed", "Could not read history")
        return
    next_cursor = events[-1]["id"] if len(events) == msg["limit"] else None
    connection.send_result(msg["id"], {"events": events, "next_before_id": next_cursor})


def _entities_in_areas(hass: HomeAssistant, area_ids: set[str]) -> list[str]:
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    devices = dr.async_get(hass)
    out: list[str] = []
    for entry in er.async_get(hass).entities.values():
        area = entry.area_id
        if area is None and entry.device_id:
            device = devices.async_get(entry.device_id)
            area = device.area_id if device else None
        if area in area_ids:
            out.append(entry.entity_id)
    return out


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "lovi/activity/clear",
        vol.Optional("actor_id"): _ID,
    }
)
@websocket_api.async_response
async def ws_clear(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Activity is not running")
        return
    actor_id = msg.get("actor_id")
    runtime.forget(actor_id)
    removed = 0
    if runtime.store is not None:
        try:
            store = runtime.store
            removed = await hass.async_add_executor_job(
                store.clear if actor_id is None else (lambda: store.clear_actor(actor_id))
            )
        except Exception:  # noqa: BLE001
            _LOGGER.exception("[ACTIVITY] Could not clear history")
            connection.send_error(msg["id"], "clear_failed", "Could not clear history")
            return
    _LOGGER.info("[ACTIVITY] History cleared (%s)", "one person" if actor_id else "all")
    connection.send_result(msg["id"], {"removed": removed})


def _with_group_members(hass: HomeAssistant, entity_ids: list[str]) -> list[str]:
    """Add the members of any group, so a command to a group credits its members."""
    out = list(entity_ids)
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        members = group_members(state.attributes) if state is not None else None
        if members:
            out.extend(m for m in members if m not in out)
    return out


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "lovi/activity/stats"})
@websocket_api.async_response
async def ws_stats(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]) -> None:
    runtime = _runtime(hass)
    if runtime is None:
        connection.send_error(msg["id"], "not_ready", "Activity is not running")
        return
    result: dict[str, Any] = {"database": runtime.store is not None, "waiting": len(runtime.pending)}
    if runtime.store is not None:
        try:
            result.update(await hass.async_add_executor_job(runtime.store.stats))
        except Exception:  # noqa: BLE001
            _LOGGER.exception("[ACTIVITY] Could not read stats")
            connection.send_error(msg["id"], "read_failed", "Could not read stats")
            return
    connection.send_result(msg["id"], result)
