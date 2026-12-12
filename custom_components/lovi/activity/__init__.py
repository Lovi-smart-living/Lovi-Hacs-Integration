"""Home activity: record what changed in the home, and who or what caused it.

Events stay on the hub. They are written to ``<config>/lovi_activity.db``
(SQLite) in batches, and kept for a limited time (see ``store.py``). The
newest events are also kept in memory, so a database fault never hides what
just happened.

Safety rules:
  * this module must never stop the integration from loading or devices from
    working. Every listener catches and logs its own errors
  * it adds no network traffic and no cloud calls
  * it never stores state attributes, only the state value before and after,
    and for lights, fans and covers how much it is on (0-100), and a light's
    colour temperature (kelvin)
  * database work runs in an executor thread, never on the event loop
"""

from __future__ import annotations

import logging
import time
from collections import deque
from datetime import timedelta
from typing import Any, Callable

from .attribution import (
    CONTROLLABLE_DOMAINS,
    group_members,
    KIND_AUTOMATION,
    KIND_SCRIPT,
    LEVEL_MERGE_SECONDS,
    ContextTracker,
    color_temp_of,
    level_of,
    resolve,
    should_record,
    should_record_level,
)

_LOGGER = logging.getLogger(__name__)

DATA_KEY = "activity"
BUFFER_SIZE = 500
FEATURES = ["control", "activity_recent", "activity_list", "activity_clear", "activity_stats", "activity_level"]

DB_FILENAME = "lovi_activity.db"
FLUSH_INTERVAL_SECONDS = 5
FLUSH_BATCH_SIZE = 50
# Cap on events that wait for the database. If the database stays broken, the
# oldest waiting events are dropped instead of using more memory.
MAX_PENDING = 5000
PRUNE_INTERVAL_HOURS = 24


class ActivityRuntime:
    """State shared by the listeners and the websocket commands."""

    def __init__(self, tracker: ContextTracker | None = None, buffer_size: int = BUFFER_SIZE) -> None:
        self.tracker = tracker or ContextTracker()
        self.events: deque[dict[str, Any]] = deque(maxlen=buffer_size)
        # Events not yet written to the database.
        self.pending: deque[dict[str, Any]] = deque(maxlen=MAX_PENDING)
        self.store = None  # ActivityStore, when the database is open
        self.on_pending: Callable[[int], None] | None = None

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
        level: int | None = None,
        color_temp: int | None = None,
    ) -> dict[str, Any] | None:
        if not should_record(entity_id, old_state, new_state):
            return None
        return self._record(
            entity_id=entity_id,
            old_state=old_state,
            new_state=new_state,
            context_id=context_id,
            parent_id=parent_id,
            user_id=user_id,
            area_id=area_id,
            now=now,
            level=level,
            color_temp=color_temp,
        )

    def record_level_change(
        self,
        *,
        entity_id: str,
        state: str,
        old_level: int | None,
        new_level: int | None,
        context_id: str | None,
        parent_id: str | None,
        user_id: str | None,
        area_id: str | None = None,
        now: float | None = None,
        old_ct: int | None = None,
        new_ct: int | None = None,
    ) -> dict[str, Any] | None:
        """Brightness, speed or position changed, the state did not.

        A slider drag sends many changes. When the newest waiting row is a
        level change of the same entity by the same cause, less than
        LEVEL_MERGE_SECONDS old, that row takes the new level instead.
        """
        if not should_record_level(entity_id, state, old_level, new_level, old_ct, new_ct):
            return None
        ts = time.time() if now is None else now
        result = resolve(self.tracker, context_id, parent_id, user_id, entity_id, state)
        actor_id = result.actor.id if result.actor else None
        for event in reversed(self.pending):
            if event["entity_id"] != entity_id:
                continue
            if (
                event["from"] == event["to"] == state
                and event["cause"] == result.cause
                and event["actor_id"] == actor_id
                and ts - event["ts"] < LEVEL_MERGE_SECONDS
            ):
                event["level"] = new_level
                event["color_temp"] = new_ct
                event["ts"] = ts
                event["context_id"] = context_id
                return event
            break
        return self._record(
            entity_id=entity_id,
            old_state=state,
            new_state=state,
            context_id=context_id,
            parent_id=parent_id,
            user_id=user_id,
            area_id=area_id,
            now=ts,
            level=new_level,
            color_temp=new_ct,
            result=result,
        )

    def _record(
        self,
        *,
        entity_id: str,
        old_state: str | None,
        new_state: str | None,
        context_id: str | None,
        parent_id: str | None,
        user_id: str | None,
        area_id: str | None,
        now: float | None,
        level: int | None,
        color_temp: int | None = None,
        result: Any = None,
    ) -> dict[str, Any]:
        if result is None:
            result = resolve(self.tracker, context_id, parent_id, user_id, entity_id, new_state)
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
            "matched_by": result.matched_by,
            "context_id": context_id,
            "level": level,
            "color_temp": color_temp,
        }
        self.events.append(event)
        self.pending.append(event)
        if self.on_pending is not None:
            self.on_pending(len(self.pending))
        return event

    def recent(self, limit: int = 50, entity_id: str | None = None) -> list[dict[str, Any]]:
        """Newest first, from memory."""
        out: list[dict[str, Any]] = []
        for event in reversed(self.events):
            if entity_id is not None and event["entity_id"] != entity_id:
                continue
            out.append(event)
            if len(out) >= limit:
                break
        return out

    def take_pending(self) -> list[dict[str, Any]]:
        batch = list(self.pending)
        self.pending.clear()
        return batch

    def requeue(self, batch: list[dict[str, Any]]) -> None:
        """Put a failed batch back in front. Newer events win when the cap is hit."""
        for event in reversed(batch):
            if len(self.pending) >= MAX_PENDING:
                break
            self.pending.appendleft(event)

    def forget(self, actor_id: str | None = None) -> None:
        """Remove events from memory (all, or one person's)."""
        for queue in (self.events, self.pending):
            keep = [e for e in queue if actor_id is not None and e["actor_id"] != actor_id]
            queue.clear()
            queue.extend(keep)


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
    the event listeners, then opens the database in the background.
    """
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP, EVENT_STATE_CHANGED
    from homeassistant.core import Event, callback
    from homeassistant.helpers.event import async_track_time_interval

    from .store import ActivityStore
    from .websocket import async_register_commands

    runtime = ActivityRuntime()
    hass.data.setdefault(domain, {})[DATA_KEY] = runtime
    async_register_commands(hass, domain)

    store = ActivityStore(hass.config.path(DB_FILENAME))
    flags = {"flushing": False, "stopped": False}

    async def _flush(*_: Any) -> None:
        if runtime.store is None or flags["flushing"] or not runtime.pending:
            return
        flags["flushing"] = True
        batch = runtime.take_pending()
        try:
            await hass.async_add_executor_job(runtime.store.insert_many, batch)
        except Exception:  # noqa: BLE001
            runtime.requeue(batch)
            _LOGGER.exception("[ACTIVITY] Could not write %s events. Will retry", len(batch))
        finally:
            flags["flushing"] = False

    async def _prune(*_: Any) -> None:
        if runtime.store is None:
            return
        try:
            removed = await hass.async_add_executor_job(runtime.store.prune)
            if removed:
                _LOGGER.info("[ACTIVITY] Removed %s old events", removed)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("[ACTIVITY] Could not remove old events")

    async def _open() -> None:
        try:
            await hass.async_add_executor_job(store.open)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("[ACTIVITY] Database is not available. Recording in memory only")
            return
        if flags["stopped"]:
            await hass.async_add_executor_job(store.close)
            return
        runtime.store = store
        await _prune()
        await _flush()
        _LOGGER.info("[ACTIVITY] Database ready")

    @callback
    def _on_pending(size: int) -> None:
        if size >= FLUSH_BATCH_SIZE:
            hass.async_create_task(_flush())

    runtime.on_pending = _on_pending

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
            if old is None or new is None:
                return
            if group_members(new.attributes) is not None:
                return  # the members are recorded instead
            ctx = event.context
            new_level = level_of(entity_id, new.state, new.attributes)
            new_ct = color_temp_of(entity_id, new.state, new.attributes)
            if old.state == new.state:
                old_level = level_of(entity_id, old.state, old.attributes)
                old_ct = color_temp_of(entity_id, old.state, old.attributes)
                if new_level == old_level and new_ct == old_ct:
                    return
                runtime.record_level_change(
                    entity_id=entity_id,
                    state=new.state,
                    old_level=old_level,
                    new_level=new_level,
                    old_ct=old_ct,
                    new_ct=new_ct,
                    context_id=ctx.id,
                    parent_id=ctx.parent_id,
                    user_id=ctx.user_id,
                    area_id=_area_for(hass, entity_id),
                )
                return
            runtime.record_state_change(
                entity_id=entity_id,
                old_state=old.state,
                new_state=new.state,
                context_id=ctx.id,
                parent_id=ctx.parent_id,
                user_id=ctx.user_id,
                area_id=_area_for(hass, entity_id),
                level=new_level,
                color_temp=new_ct,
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
        async_track_time_interval(hass, _flush, timedelta(seconds=FLUSH_INTERVAL_SECONDS)),
        async_track_time_interval(hass, _prune, timedelta(hours=PRUNE_INTERVAL_HOURS)),
    ]
    stop_once = hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _flush)
    open_task = hass.async_create_background_task(_open(), "lovi_activity_open")
    _LOGGER.info("[ACTIVITY] Started")

    def _stop() -> None:
        flags["stopped"] = True
        for unsub in unsubs:
            unsub()
        try:
            stop_once()
        except ValueError:  # already fired at shutdown
            pass
        open_task.cancel()
        runtime.on_pending = None
        hass.data.get(domain, {}).pop(DATA_KEY, None)
        db = runtime.store
        runtime.store = None
        if db is None:
            return
        batch = runtime.take_pending()

        def _close() -> None:
            try:
                db.insert_many(batch)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("[ACTIVITY] Could not write the last %s events", len(batch))
            finally:
                db.close()

        hass.async_add_executor_job(_close)

    return _stop
