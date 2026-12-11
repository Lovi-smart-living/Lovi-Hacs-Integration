"""Work out who or what caused a state change.

This module has no Home Assistant imports, so it can be tested alone.

How it works:
  * Every Home Assistant state change carries a context: ``id``, ``user_id``
    and ``parent_id``.
  * When a Lovi person sends a command through ``lovi/control``, the integration
    makes the context itself and remembers ``context id -> person``.
  * Automations and scripts also make a context when they run. They are
    remembered too, with the ``parent_id`` that started them.
  * To explain a state change, follow its context up the chain until a
    remembered entry is found.

The cause is one of:
  person      a Lovi person sent the command (the actor is known)
  automation  an automation changed it (the actor is the person who started
              the chain, if there was one)
  script      a script changed it (same rule)
  user        Home Assistant knows a user, but not which Lovi person. This is an
              old app version or the Home Assistant screen. All app users share
              one token, so this is all that can be known.
  device      no user and no known parent: a wall switch, a remote, or the
              device itself
  unknown     a parent exists but it is not remembered any more
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Callable

CAUSE_PERSON = "person"
CAUSE_AUTOMATION = "automation"
CAUSE_SCRIPT = "script"
CAUSE_USER = "user"
CAUSE_DEVICE = "device"
CAUSE_UNKNOWN = "unknown"

KIND_CONTROL = "control"
KIND_AUTOMATION = "automation"
KIND_SCRIPT = "script"

SOURCES = frozenset({"app", "voice", "google_home", "widget", "siri", "system"})

# Only these domains are written to the activity log.
CONTROLLABLE_DOMAINS = frozenset(
    {
        "light",
        "switch",
        "fan",
        "cover",
        "climate",
        "lock",
        "media_player",
        "humidifier",
        "valve",
        "vacuum",
        "siren",
        "water_heater",
        "input_boolean",
    }
)

# `lovi/control` may call services in these domains only. The Lovi worker is
# the one that checks the person's role. This list stops the command from
# being used for things like restarting Home Assistant.
CONTROL_DOMAINS = CONTROLLABLE_DOMAINS | frozenset(
    {"scene", "script", "automation", "button", "number", "select", "input_button", "input_number", "input_select"}
)

IGNORED_STATES = frozenset({"unavailable", "unknown"})

# A state change can arrive several seconds after the command (cloud devices).
CONTEXT_TTL_SECONDS = 15 * 60
MAX_TRACKED_CONTEXTS = 2000
MAX_CHAIN_DEPTH = 6

MAX_FIELD_LENGTH = 64


@dataclass(frozen=True)
class Actor:
    id: str
    name: str | None
    source: str
    self_reported: bool = False


@dataclass(frozen=True)
class Origin:
    kind: str
    parent_id: str | None
    actor: Actor | None
    ref: str | None
    expires: float


@dataclass(frozen=True)
class Resolution:
    cause: str
    actor: Actor | None = None
    ref: str | None = None
    user_id: str | None = None


def parse_actor(data: Any) -> Actor:
    """Check the actor a caller sent. Raises ValueError with a short reason."""
    if not isinstance(data, dict):
        raise ValueError("actor must be an object")
    actor_id = data.get("id")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor.id is required")
    if len(actor_id) > MAX_FIELD_LENGTH:
        raise ValueError("actor.id is too long")
    name = data.get("name")
    if name is not None:
        if not isinstance(name, str) or len(name) > MAX_FIELD_LENGTH:
            raise ValueError("actor.name is not valid")
        name = name.strip() or None
    source = data.get("source", "app")
    if source not in SOURCES:
        raise ValueError("actor.source is not valid")
    return Actor(
        id=actor_id.strip(),
        name=name,
        source=source,
        self_reported=bool(data.get("self_reported", False)),
    )


class ContextTracker:
    """Remember recent contexts. Bounded in size and in time."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        ttl: float = CONTEXT_TTL_SECONDS,
        max_size: int = MAX_TRACKED_CONTEXTS,
    ) -> None:
        self._clock = clock
        self._ttl = ttl
        self._max_size = max_size
        self._items: OrderedDict[str, Origin] = OrderedDict()

    def __len__(self) -> int:
        return len(self._items)

    def _add(self, context_id: str, origin_kind: str, parent_id, actor, ref) -> None:
        if not context_id:
            return
        self._prune()
        self._items.pop(context_id, None)
        self._items[context_id] = Origin(
            kind=origin_kind,
            parent_id=parent_id,
            actor=actor,
            ref=ref,
            expires=self._clock() + self._ttl,
        )
        while len(self._items) > self._max_size:
            self._items.popitem(last=False)

    def add_control(self, context_id: str, actor: Actor) -> None:
        self._add(context_id, KIND_CONTROL, None, actor, None)

    def add_run(self, context_id: str, kind: str, ref: str | None, parent_id: str | None) -> None:
        if kind not in (KIND_AUTOMATION, KIND_SCRIPT):
            raise ValueError("kind must be automation or script")
        self._add(context_id, kind, parent_id, None, ref)

    def lookup(self, context_id: str | None) -> Origin | None:
        if not context_id:
            return None
        origin = self._items.get(context_id)
        if origin is None:
            return None
        if origin.expires < self._clock():
            self._items.pop(context_id, None)
            return None
        return origin

    def _prune(self) -> None:
        now = self._clock()
        # Insertion order is also expiry order, because the TTL is constant.
        while self._items:
            key, origin = next(iter(self._items.items()))
            if origin.expires >= now:
                break
            self._items.pop(key)


def resolve(
    tracker: ContextTracker,
    context_id: str | None,
    parent_id: str | None,
    user_id: str | None,
) -> Resolution:
    """Explain one state change from its context."""
    run: Origin | None = None
    actor: Actor | None = None
    seen: set[str] = set()
    current_id = context_id
    current_parent = parent_id

    for _ in range(MAX_CHAIN_DEPTH):
        if not current_id or current_id in seen:
            break
        seen.add(current_id)
        origin = tracker.lookup(current_id)
        if origin is not None:
            if origin.kind in (KIND_AUTOMATION, KIND_SCRIPT) and run is None:
                run = origin
            if origin.actor is not None:
                actor = origin.actor
                break
            current_parent = origin.parent_id
        current_id, current_parent = current_parent, None

    if run is not None:
        cause = CAUSE_AUTOMATION if run.kind == KIND_AUTOMATION else CAUSE_SCRIPT
        return Resolution(cause=cause, actor=actor, ref=run.ref)
    if actor is not None:
        return Resolution(cause=CAUSE_PERSON, actor=actor)
    if user_id:
        return Resolution(cause=CAUSE_USER, user_id=user_id)
    if parent_id:
        return Resolution(cause=CAUSE_UNKNOWN)
    return Resolution(cause=CAUSE_DEVICE)


def should_record(entity_id: str, old_state: str | None, new_state: str | None) -> bool:
    """Decide if a state change belongs in the activity log."""
    if old_state is None or new_state is None:
        return False
    if entity_id.partition(".")[0] not in CONTROLLABLE_DOMAINS:
        return False
    if old_state == new_state:
        return False
    if old_state in IGNORED_STATES or new_state in IGNORED_STATES:
        return False
    return True
