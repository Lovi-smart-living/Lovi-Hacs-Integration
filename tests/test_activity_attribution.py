"""Tests for activity attribution. The module has no Home Assistant imports, so it
is loaded straight from its file."""

import importlib.util
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "lovi_activity_attribution",
    Path(__file__).resolve().parent.parent / "custom_components" / "lovi" / "activity" / "attribution.py",
)
at = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = at
_SPEC.loader.exec_module(at)

RAVI = at.Actor(id="user-ravi", name="Ravi", source="app")


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def make_tracker(**kw):
    return at.ContextTracker(clock=kw.pop("clock", Clock()), **kw)


# --- resolve -----------------------------------------------------------------


def test_person_command():
    t = make_tracker()
    t.add_control("c1", RAVI)
    r = at.resolve(t, "c1", None, "llat-user")
    assert r.cause == at.CAUSE_PERSON
    assert r.actor == RAVI


def test_wall_switch_has_no_user_and_no_parent():
    r = at.resolve(make_tracker(), "c9", None, None)
    assert r.cause == at.CAUSE_DEVICE
    assert r.actor is None


def test_unattributed_user_is_reported_as_user():
    r = at.resolve(make_tracker(), "c9", None, "llat-user")
    assert r.cause == at.CAUSE_USER
    assert r.user_id == "llat-user"


def test_automation_without_a_person():
    t = make_tracker()
    t.add_run("a1", at.KIND_AUTOMATION, "automation.sunset", None)
    r = at.resolve(t, "a1", None, None)
    assert r.cause == at.CAUSE_AUTOMATION
    assert r.ref == "automation.sunset"
    assert r.actor is None


def test_automation_started_by_a_person_keeps_the_person():
    # Ravi turns on lamp A (context c1). An automation reacts (a1, parent c1)
    # and turns on lamp B.
    t = make_tracker()
    t.add_control("c1", RAVI)
    t.add_run("a1", at.KIND_AUTOMATION, "automation.follow_lamp", "c1")
    r = at.resolve(t, "a1", None, "llat-user")
    assert r.cause == at.CAUSE_AUTOMATION
    assert r.ref == "automation.follow_lamp"
    assert r.actor == RAVI


def test_script_started_by_a_person_through_a_child_context():
    # Ravi runs a script (c1). The script run is s1 (parent c1). The light
    # change carries a fresh child context x1 with parent s1.
    t = make_tracker()
    t.add_control("c1", RAVI)
    t.add_run("s1", at.KIND_SCRIPT, "script.movie", "c1")
    r = at.resolve(t, "x1", "s1", None)
    assert r.cause == at.CAUSE_SCRIPT
    assert r.ref == "script.movie"
    assert r.actor == RAVI


def test_person_through_unregistered_child_context():
    t = make_tracker()
    t.add_control("c1", RAVI)
    r = at.resolve(t, "x1", "c1", None)
    assert r.cause == at.CAUSE_PERSON
    assert r.actor == RAVI


def test_nearest_run_wins_over_outer_run():
    t = make_tracker()
    t.add_run("a1", at.KIND_AUTOMATION, "automation.outer", None)
    t.add_run("s1", at.KIND_SCRIPT, "script.inner", "a1")
    r = at.resolve(t, "s1", None, None)
    assert r.cause == at.CAUSE_SCRIPT
    assert r.ref == "script.inner"


def test_forgotten_parent_is_unknown():
    r = at.resolve(make_tracker(), "x1", "gone", None)
    assert r.cause == at.CAUSE_UNKNOWN


def test_chain_loop_does_not_hang():
    t = make_tracker()
    t.add_run("a", at.KIND_AUTOMATION, "automation.a", "b")
    t.add_run("b", at.KIND_AUTOMATION, "automation.b", "a")
    r = at.resolve(t, "a", None, None)
    assert r.cause == at.CAUSE_AUTOMATION


def test_chain_depth_is_limited():
    t = make_tracker()
    for i in range(20):
        t.add_run(f"s{i}", at.KIND_SCRIPT, f"script.s{i}", f"s{i + 1}")
    t.add_control("s20", RAVI)
    r = at.resolve(t, "s0", None, None)
    assert r.cause == at.CAUSE_SCRIPT
    assert r.actor is None  # too deep to reach the person


# --- tracker -----------------------------------------------------------------


def test_entries_expire():
    clock = Clock()
    t = make_tracker(clock=clock, ttl=60)
    t.add_control("c1", RAVI)
    clock.now += 61
    assert t.lookup("c1") is None
    assert at.resolve(t, "c1", None, "llat-user").cause == at.CAUSE_USER


def test_size_is_bounded():
    t = make_tracker(max_size=3)
    for i in range(10):
        t.add_control(f"c{i}", RAVI)
    assert len(t) == 3
    assert t.lookup("c9") is not None
    assert t.lookup("c0") is None


def test_expired_entries_are_pruned_on_add():
    clock = Clock()
    t = make_tracker(clock=clock, ttl=60)
    t.add_control("old", RAVI)
    clock.now += 61
    t.add_control("new", RAVI)
    assert len(t) == 1


def test_add_run_rejects_other_kinds():
    with pytest.raises(ValueError):
        make_tracker().add_run("c1", "control", None, None)


# --- parse_actor -------------------------------------------------------------


def test_parse_actor_ok():
    a = at.parse_actor({"id": " u1 ", "name": " Ravi ", "source": "voice", "self_reported": True})
    assert a == at.Actor(id="u1", name="Ravi", source="voice", self_reported=True)


def test_parse_actor_defaults():
    a = at.parse_actor({"id": "u1"})
    assert a.source == "app" and a.name is None and a.self_reported is False


@pytest.mark.parametrize(
    "bad",
    [
        None,
        "ravi",
        {},
        {"id": ""},
        {"id": "   "},
        {"id": 5},
        {"id": "x" * 65},
        {"id": "u1", "name": "x" * 65},
        {"id": "u1", "name": 5},
        {"id": "u1", "source": "hacker"},
    ],
)
def test_parse_actor_rejects(bad):
    with pytest.raises(ValueError):
        at.parse_actor(bad)


# --- should_record -----------------------------------------------------------


@pytest.mark.parametrize(
    "entity,old,new,expected",
    [
        ("light.hall", "off", "on", True),
        ("switch.fan", "on", "off", True),
        ("cover.blind", "open", "closed", True),
        ("sensor.temp", "20", "21", False),
        ("light.hall", "on", "on", False),
        ("light.hall", None, "on", False),
        ("light.hall", "on", None, False),
        ("light.hall", "unavailable", "on", False),
        ("light.hall", "on", "unavailable", False),
        ("light.hall", "unknown", "off", False),
    ],
)
def test_should_record(entity, old, new, expected):
    assert at.should_record(entity, old, new) is expected


def test_control_domains_exclude_dangerous_ones():
    for domain in ("homeassistant", "hassio", "shell_command", "python_script", "script_runner", "lovi"):
        assert domain not in at.CONTROL_DOMAINS
    assert "light" in at.CONTROL_DOMAINS and "scene" in at.CONTROL_DOMAINS


# --- slow devices: match by time ---------------------------------------------


def test_slow_device_is_matched_by_time():
    # Home Assistant dropped the context: the change arrives as a fresh,
    # parentless context with no user.
    clock = Clock()
    t = make_tracker(clock=clock)
    t.add_control("c1", RAVI)
    t.expect("c1", RAVI, "turn_on", ["switch.zero"])
    clock.now += 5.2
    r = at.resolve(t, "fresh", None, None, "switch.zero", "on")
    assert r.cause == at.CAUSE_PERSON
    assert r.actor == RAVI
    assert r.matched_by == at.MATCHED_BY_TIME


def test_context_match_is_marked_and_uses_up_the_time_match():
    t = make_tracker()
    t.add_control("c1", RAVI)
    t.expect("c1", RAVI, "turn_off", ["switch.zero"])
    r = at.resolve(t, "c1", None, "llat", "switch.zero", "off")
    assert r.matched_by == at.MATCHED_BY_CONTEXT
    # A wall switch press right after must not be credited to Ravi.
    assert at.resolve(t, "wall", None, None, "switch.zero", "off").cause == at.CAUSE_DEVICE


def test_time_match_is_used_once():
    t = make_tracker()
    t.expect("c1", RAVI, "turn_on", ["switch.zero"])
    assert at.resolve(t, "x", None, None, "switch.zero", "on").cause == at.CAUSE_PERSON
    assert at.resolve(t, "y", None, None, "switch.zero", "on").cause == at.CAUSE_DEVICE


def test_time_match_expires():
    clock = Clock()
    t = make_tracker(clock=clock)
    t.expect("c1", RAVI, "turn_on", ["switch.zero"], window=20)
    clock.now += 21
    assert at.resolve(t, "x", None, None, "switch.zero", "on").cause == at.CAUSE_DEVICE


def test_time_match_needs_the_requested_state():
    t = make_tracker()
    t.expect("c1", RAVI, "turn_on", ["switch.zero"])
    # Someone switched it OFF at the wall: not what Ravi asked for.
    assert at.resolve(t, "x", None, None, "switch.zero", "off").cause == at.CAUSE_DEVICE
    assert at.resolve(t, "y", None, None, "switch.zero", "on").cause == at.CAUSE_PERSON


def test_time_match_only_for_the_named_entity():
    t = make_tracker()
    t.expect("c1", RAVI, "turn_on", ["switch.zero"])
    assert at.resolve(t, "x", None, None, "switch.master", "on").cause == at.CAUSE_DEVICE


def test_time_match_does_not_override_user_or_parent():
    t = make_tracker()
    t.expect("c1", RAVI, "turn_on", ["switch.zero"])
    assert at.resolve(t, "x", None, "llat", "switch.zero", "on").cause == at.CAUSE_USER
    assert at.resolve(t, "x", "gone", None, "switch.zero", "on").cause == at.CAUSE_UNKNOWN


def test_newest_command_wins():
    priya = at.Actor(id="user-priya", name="Priya", source="voice")
    t = make_tracker()
    t.expect("c1", RAVI, "turn_on", ["switch.zero"])
    t.expect("c2", priya, "turn_on", ["switch.zero"])
    assert at.resolve(t, "x", None, None, "switch.zero", "on").actor == priya


def test_expectations_are_bounded():
    t = make_tracker()
    for i in range(at.MAX_EXPECTATIONS + 50):
        t.expect(f"c{i}", RAVI, "turn_on", [f"light.l{i}"])
    assert t._expect_count <= at.MAX_EXPECTATIONS


@pytest.mark.parametrize(
    "service,state,ok",
    [
        ("turn_on", "on", True),
        ("turn_on", "heat", True),
        ("turn_on", "off", False),
        ("turn_off", "off", True),
        ("turn_off", "on", False),
        ("toggle", "on", True),
        ("open_cover", "opening", True),
        ("open_cover", "closed", False),
        ("lock", "locked", True),
        ("set_temperature", "cool", True),
    ],
)
def test_state_matches(service, state, ok):
    assert at._state_matches(service, state) is ok


def test_target_entity_ids():
    assert at.target_entity_ids({}, {"entity_id": "light.a"}) == ["light.a"]
    assert at.target_entity_ids({"entity_id": ["light.a", "light.b"]}, None) == ["light.a", "light.b"]
    assert at.target_entity_ids({"entity_id": "light.a, light.b"}, {"entity_id": "light.a"}) == ["light.a", "light.b"]
    assert at.target_entity_ids({}, {"area_id": "hall"}) == []
    assert at.target_entity_ids({"entity_id": "all"}, None) == []
    assert at.target_entity_ids(None, None) == []


def test_group_members():
    assert at.group_members({"entity_id": ["light.a", "light.b"]}) == ["light.a", "light.b"]
    assert at.group_members({"group_entities": ["light.a"]}) == ["light.a"]
    assert at.group_members({"entity_id": "light.a"}) is None  # not a group
    assert at.group_members({"entity_id": []}) is None
    assert at.group_members({"brightness": 5}) is None
    assert at.group_members(None) is None


def test_level_of_light_fan_cover():
    assert at.level_of("light.a", "on", {"brightness": 153}) == 60
    assert at.level_of("light.a", "on", {"brightness": 255}) == 100
    assert at.level_of("light.a", "off", {"brightness": None}) == 0
    assert at.level_of("light.a", "on", {}) is None  # on/off light: no level
    assert at.level_of("fan.a", "on", {"percentage": 33}) == 33
    assert at.level_of("fan.a", "off", {"percentage": 0}) == 0
    assert at.level_of("cover.a", "open", {"current_position": 40}) == 40
    assert at.level_of("cover.a", "closed", {}) is None
    assert at.level_of("switch.a", "on", {"brightness": 100}) is None
    assert at.level_of("light.a", "unavailable", {"brightness": 100}) is None
    assert at.level_of("light.a", "on", {"brightness": True}) is None


def test_should_record_level():
    assert at.should_record_level("light.a", "on", 40, 60)
    assert not at.should_record_level("light.a", "on", 60, 60)
    assert not at.should_record_level("light.a", "on", 60, None)
    assert not at.should_record_level("switch.a", "on", 40, 60)
    assert not at.should_record_level("light.a", "unavailable", 40, 60)


def test_color_temp_of():
    assert at.color_temp_of("light.a", "on", {"color_temp_kelvin": 3000}) == 3000
    assert at.color_temp_of("light.a", "off", {"color_temp_kelvin": 3000}) is None
    assert at.color_temp_of("light.a", "on", {}) is None
    assert at.color_temp_of("fan.a", "on", {"color_temp_kelvin": 3000}) is None
    assert at.should_record_level("light.a", "on", 60, 60, 3000, 4000)
    assert not at.should_record_level("light.a", "on", 60, 60, 3000, 3000)
