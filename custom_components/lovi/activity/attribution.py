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

Slow devices: Home Assistant keeps a command's context on an entity for only
5 seconds (CONTEXT_RECENT_TIME_SECONDS). Some Tuya devices confirm later than
that, so the change arrives with a fresh context and looks like a wall switch.
For those, a second rule applies: if a Lovi command for the same entity asked
for this result in the last EXPECT_WINDOW_SECONDS (45 s), the change is credited to
that person with ``matched_by = "time"``. A match by context is
``matched_by = "context"``. Each command can be matched once per entity.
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

MATCHED_BY_CONTEXT = "context"
MATCHED_BY_TIME = "time"
# Tuya devices in polling mode report every 30 s (device.py _CACHE_TIMEOUT).
# Measured on a real hub: 12 s from command to state change.
EXPECT_WINDOW_SECONDS = 45.0
MAX_EXPECTATIONS = 500

# The states a service is expected to produce. A service not listed here
# accepts any change (for example toggle or set_temperature).
_EXPECTED_STATES: dict[str, frozenset[str]] = {
    "turn_off": frozenset({"off"}),
    "open_cover": frozenset({"open", "opening"}),
    "close_cover": frozenset({"closed", "closing"}),
    "lock": frozenset({"locked", "locking"}),
    "unlock": frozenset({"unlocked", "unlocking", "open"}),
    "open_valve": frozenset({"open", "opening"}),
    "close_valve": frozenset({"closed", "closing"}),
}


def expected_states(service: str) -> frozenset[str] | None:
    """States the service should produce. ``turn_on`` accepts anything but off."""
    return _EXPECTED_STATES.get(service)


def _state_matches(service: str, new_state: str) -> bool:
    if service == "turn_on":
        return new_state != "off"
    expected = expected_states(service)
    return expected is None or new_state in expected


def group_members(attributes: Any) -> list[str] | None:
    """Members of a group entity, or None if it is not a group.

    Home Assistant groups and light groups list members in ``entity_id``.
    MQTT (Zigbee2MQTT) groups list them in ``group_entities``. A group's state
    is made from its members, so recording both would show one change several
    times. Lovi records the members only.
    """
    if not isinstance(attributes, dict):
        return None
    for key in ("entity_id", "group_entities"):
        value = attributes.get(key)
        if isinstance(value, (list, tuple)) and value:
            return [v for v in value if isinstance(v, str)]
    return None


def target_entity_ids(service_data: Any, target: Any) -> list[str]:
    """Entity ids named directly in a service call. Areas and devices are not expanded."""
    out: list[str] = []
    for source in (target, service_data):
        if not isinstance(source, dict):
            continue
        value = source.get("entity_id")
        if isinstance(value, str):
            value = [v.strip() for v in value.split(",")]
        if isinstance(value, list):
            out.extend(v for v in value if isinstance(v, str) and "." in v)
    return list(dict.fromkeys(out))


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
    matched_by: str | None = None


@dataclass
class Expectation:
    context_id: str
    actor: Actor
    service: str
    expires: float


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
        self._expect: dict[str, list[Expectation]] = {}
        self._expect_count = 0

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

    def expect(
        self,
        context_id: str,
        actor: Actor,
        service: str,
        entity_ids: list[str],
        window: float = EXPECT_WINDOW_SECONDS,
    ) -> None:
        """Remember that this command should change these entities soon."""
        expires = self._clock() + window
        for entity_id in entity_ids:
            if self._expect_count >= MAX_EXPECTATIONS:
                self._prune_expectations()
                if self._expect_count >= MAX_EXPECTATIONS:
                    return
            self._expect.setdefault(entity_id, []).append(Expectation(context_id, actor, service, expires))
            self._expect_count += 1

    def match_expected(self, entity_id: str, new_state: str) -> Expectation | None:
        """Take the newest live command for this entity that asked for this state."""
        items = self._expect.get(entity_id)
        if not items:
            return None
        now = self._clock()
        for i in range(len(items) - 1, -1, -1):
            item = items[i]
            if item.expires >= now and _state_matches(item.service, new_state):
                del items[i]
                self._expect_count -= 1
                if not items:
                    del self._expect[entity_id]
                return item
        return None

    def consume_expected(self, entity_id: str, context_id: str) -> None:
        """A change was matched by context. Its time match must not be used again."""
        items = self._expect.get(entity_id)
        if not items:
            return
        keep = [e for e in items if e.context_id != context_id]
        self._expect_count -= len(items) - len(keep)
        if keep:
            self._expect[entity_id] = keep
        else:
            del self._expect[entity_id]

    def _prune_expectations(self) -> None:
        now = self._clock()
        for entity_id in list(self._expect):
            keep = [e for e in self._expect[entity_id] if e.expires >= now]
            self._expect_count -= len(self._expect[entity_id]) - len(keep)
            if keep:
                self._expect[entity_id] = keep
            else:
                del self._expect[entity_id]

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
    entity_id: str | None = None,
    new_state: str | None = None,
) -> Resolution:
    """Explain one state change from its context.

    Give ``entity_id`` and ``new_state`` to allow the slow-device time match.
    """
    run: Origin | None = None
    actor: Actor | None = None
    control_id: str | None = None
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
                control_id = current_id
                break
            current_parent = origin.parent_id
        current_id, current_parent = current_parent, None

    if actor is not None and entity_id and control_id:
        tracker.consume_expected(entity_id, control_id)

    if run is not None:
        cause = CAUSE_AUTOMATION if run.kind == KIND_AUTOMATION else CAUSE_SCRIPT
        return Resolution(cause=cause, actor=actor, ref=run.ref, matched_by=MATCHED_BY_CONTEXT if actor else None)
    if actor is not None:
        return Resolution(cause=CAUSE_PERSON, actor=actor, matched_by=MATCHED_BY_CONTEXT)
    if user_id:
        return Resolution(cause=CAUSE_USER, user_id=user_id)
    if parent_id:
        return Resolution(cause=CAUSE_UNKNOWN)
    if entity_id and new_state is not None:
        hit = tracker.match_expected(entity_id, new_state)
        if hit is not None:
            return Resolution(cause=CAUSE_PERSON, actor=hit.actor, matched_by=MATCHED_BY_TIME)
    return Resolution(cause=CAUSE_DEVICE)


# Domains whose "how much" is recorded with each change (0-100).
LEVEL_DOMAINS = frozenset({"light", "fan", "cover"})
# A slider drag sends many changes. Changes of one level by the same cause
# within this time are kept as one row (the last value).
LEVEL_MERGE_SECONDS = 4.0


def level_of(entity_id: str, state: str | None, attributes: Any) -> int | None:
    """How much the device is on, 0-100. None when it is not known.

    light  brightness (0-255) as a percent; off is 0
    fan    speed percent; off is 0
    cover  position percent (0 is closed)
    """
    domain = entity_id.partition(".")[0]
    if domain not in LEVEL_DOMAINS or state is None or state in IGNORED_STATES:
        return None
    attrs = attributes if isinstance(attributes, dict) else {}
    if domain == "cover":
        pos = attrs.get("current_position")
        return _pct(pos) if isinstance(pos, (int, float)) and not isinstance(pos, bool) else None
    if state == "off":
        return 0
    if domain == "light":
        b = attrs.get("brightness")
        if isinstance(b, (int, float)) and not isinstance(b, bool):
            return _pct(round(b / 255 * 100))
        return None
    pct = attrs.get("percentage")
    return _pct(pct) if isinstance(pct, (int, float)) and not isinstance(pct, bool) else None


def color_temp_of(entity_id: str, state: str | None, attributes: Any) -> int | None:
    """A light's colour temperature in kelvin while it is on. None otherwise."""
    if entity_id.partition(".")[0] != "light" or state != "on":
        return None
    attrs = attributes if isinstance(attributes, dict) else {}
    k = attrs.get("color_temp_kelvin")
    if isinstance(k, (int, float)) and not isinstance(k, bool) and 1000 <= k <= 20000:
        return int(round(k))
    return None


def _pct(value: float) -> int:
    return max(0, min(100, int(round(value))))


def should_record_level(
    entity_id: str,
    state: str | None,
    old_level: int | None,
    new_level: int | None,
    old_ct: int | None = None,
    new_ct: int | None = None,
) -> bool:
    """A level or colour temperature change with no state change."""
    if state is None or state in IGNORED_STATES:
        return False
    if entity_id.partition(".")[0] not in LEVEL_DOMAINS:
        return False
    level_changed = new_level is not None and new_level != old_level
    ct_changed = new_ct is not None and new_ct != old_ct
    return level_changed or ct_changed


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
