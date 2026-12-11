"""Home activity: record what changed in the home, and who or what caused it.

Prototype stage. Events are kept in memory only (a ring buffer). The SQLite
store comes next.

Safety rules:
  * this module must never stop the integration from loading or devices from
    working. Every listener catches and logs its own errors
  * it adds no network traffic and no cloud calls
  * it never stores state attributes, only the state value before and after
"""

from __future__ import annotations

import logging
import time
from collections import deque
from typing import Any, Callable

from .attribution import (
    CONTROLLABLE_DOMAINS,
    KIND_AUTOMATION,
    KIND_SCRIPT,
    ContextTracker,
    resolve,
    should_record,
)

_LOGGER = logging.getLogger(__name__)

DATA_KEY = "activity"
BUFFER_SIZE = 500
FEATURES = ["control", "activity_recent"]


class ActivityRuntime:
    """In-memory state shared by the listeners and the websocket commands."""

    def __init__(self, tracker: ContextTracker | None = None, buffer_size: int = BUFFER_SIZE) -> None:
        self.tracker = tracker or ContextTracker()
        self.events: deque[dict[str, Any]] = deque(maxlen=buffer_size)

    def record_state_change(
        self,
        *,
        entity_id: str,
        old_state: str | None,
        new_state: str | None,
        context_id: str | None,
        parent_id: str | None,
        user_id: str | None,
        area_id: str | None = None,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        if not should_record(entity_id, old_state, new_state):
            return None
        result = resolve(self.tracker, context_id, parent_id, user_id)
        actor = result.actor
        event = {
            "ts": time.time() if now is None else now,
            "entity_id": entity_id,
            "area_id": area_id,
            "from": old_state,
            "to": new_state,
            "cause": result.cause,
            "ref": result.ref,
            "user_id": result.user_id,
            "actor_id": actor.id if actor else None,
            "actor_name": actor.name if actor else None,
            "source": actor.source if actor else None,
            "self_reported": actor.self_reported if actor else False,
            "context_id": context_id,
        }
        self.events.append(event)
        return event

    def recent(self, limit: int = 50, entity_id: str | None = None) -> list[dict[str, Any]]:
        """Newest first."""
        out: list[dict[str, Any]] = []
        for event in reversed(self.events):
            if entity_id is not None and event["entity_id"] != entity_id:
                continue
            out.append(event)
            if len(out) >= limit:
                break
        return out


def _area_for(hass: Any, entity_id: str) -> str | None:
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return None
    if entry.area_id:
        return entry.area_id
    if entry.device_id:
        device = dr.async_get(hass).async_get(entry.device_id)
        if device is not None:
            return device.area_id
    return None


def async_start(hass: Any, domain: str) -> Callable[[], None]:
    """Start recording. Returns a function that stops it.

    Call this once per Home Assistant. It registers the websocket commands and
    the event listeners.
    """
    from homeassistant.const import EVENT_STATE_CHANGED
    from homeassistant.core import Event, callback

    from .websocket import async_register_commands

    runtime = ActivityRuntime()
    hass.data.setdefault(domain, {})[DATA_KEY] = runtime
    async_register_commands(hass, domain)

    @callback
    def _state_filter(data: Any) -> bool:
        entity_id = data.get("entity_id", "")
        return entity_id.partition(".")[0] in CONTROLLABLE_DOMAINS

    @callback
    def _on_state_changed(event: Event) -> None:
        try:
            data = event.data
            old = data.get("old_state")
            new = data.get("new_state")
            entity_id = data.get("entity_id", "")
            if old is None or new is None or old.state == new.state:
                return
            ctx = event.context
            runtime.record_state_change(
                entity_id=entity_id,
                old_state=old.state,
                new_state=new.state,
                context_id=ctx.id,
                parent_id=ctx.parent_id,
                user_id=ctx.user_id,
                area_id=_area_for(hass, entity_id),
            )
        except Exception:  # noqa: BLE001 - must never affect devices
            _LOGGER.exception("[ACTIVITY] Could not record a state change")

    def _make_run_listener(kind: str) -> Callable[[Event], None]:
        @callback
        def _on_run(event: Event) -> None:
            try:
                ctx = event.context
                runtime.tracker.add_run(
                    ctx.id,
                    kind,
                    event.data.get("entity_id") or event.data.get("name"),
                    ctx.parent_id,
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("[ACTIVITY] Could not track a %s run", kind)

        return _on_run

    unsubs = [
        hass.bus.async_listen(EVENT_STATE_CHANGED, _on_state_changed, event_filter=_state_filter),
        hass.bus.async_listen("automation_triggered", _make_run_listener(KIND_AUTOMATION)),
        hass.bus.async_listen("script_started", _make_run_listener(KIND_SCRIPT)),
    ]
    _LOGGER.info("[ACTIVITY] Started")

    def _stop() -> None:
        for unsub in unsubs:
            unsub()
        hass.data.get(domain, {}).pop(DATA_KEY, None)

    return _stop
