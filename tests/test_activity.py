"""Activity tests that run inside a real Home Assistant test instance."""

from datetime import timedelta

import pytest
from homeassistant.core import Context

from custom_components.lovi.activity import DATA_KEY, async_start
from custom_components.lovi.const import DOMAIN

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

RAVI = {"id": "user-ravi", "name": "Ravi", "source": "app"}


@pytest.fixture(autouse=True)
def own_database(tmp_path, monkeypatch):
    """Each test gets its own database file. HA's test config folder is shared."""
    import custom_components.lovi.activity as activity

    # hass.config.path() joins with an absolute path by returning that path.
    monkeypatch.setattr(activity, "DB_FILENAME", str(tmp_path / "lovi_activity.db"))


@pytest.fixture
async def started(hass):
    hass.data.setdefault(DOMAIN, {})
    stop = async_start(hass, DOMAIN)
    yield hass.data[DOMAIN][DATA_KEY]
    stop()


@pytest.fixture
def fake_light(hass):
    """A light service that, like real entities, writes state with the call's context."""

    async def turn_on(call):
        hass.states.async_set("light.hall", "on", context=call.context)

    async def turn_off(call):
        hass.states.async_set("light.hall", "off", context=call.context)

    hass.states.async_set("light.hall", "off")
    hass.services.async_register("light", "turn_on", turn_on)
    hass.services.async_register("light", "turn_off", turn_off)


def nid(client):
    """Next message id for this connection. HA needs ids that keep rising."""
    client._lovi_next_id = getattr(client, "_lovi_next_id", 1000) + 1
    return client._lovi_next_id


async def recent(client, **extra):
    await client.send_json({"id": nid(client), "type": "lovi/activity/recent", **extra})
    msg = await client.receive_json()
    assert msg["success"], msg
    return msg["result"]["events"]


async def test_info_lists_features(hass, hass_ws_client, started):
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "lovi/info"})
    msg = await client.receive_json()
    assert msg["success"]
    assert msg["result"]["version"]
    assert "control" in msg["result"]["features"]


async def test_control_records_the_person(hass, hass_ws_client, started, fake_light):
    client = await hass_ws_client(hass)
    await client.send_json(
        {
            "id": 1,
            "type": "lovi/control",
            "actor": RAVI,
            "domain": "light",
            "service": "turn_on",
            "service_data": {},
        }
    )
    msg = await client.receive_json()
    assert msg["success"], msg
    assert msg["result"]["context"]["id"]  # same shape as call_service
    await hass.async_block_till_done()

    events = await recent(client)
    assert len(events) == 1
    event = events[0]
    assert event["entity_id"] == "light.hall"
    assert (event["from"], event["to"]) == ("off", "on")
    assert event["cause"] == "person"
    assert event["actor_id"] == "user-ravi"
    assert event["actor_name"] == "Ravi"
    assert event["source"] == "app"


async def test_wall_switch_is_a_device(hass, hass_ws_client, started, fake_light):
    hass.states.async_set("light.hall", "on")
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    event = (await recent(client))[0]
    assert event["cause"] == "device"
    assert event["actor_id"] is None


async def test_unmarked_user_call_is_user(hass, hass_ws_client, started, fake_light, hass_admin_user):
    hass.states.async_set("light.hall", "on", context=Context(user_id=hass_admin_user.id))
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    event = (await recent(client))[0]
    assert event["cause"] == "user"
    assert event["user_id"] == hass_admin_user.id


async def test_automation_started_by_a_person(hass, hass_ws_client, started, fake_light):
    client = await hass_ws_client(hass)
    await client.send_json(
        {"id": 1, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on"}
    )
    msg = await client.receive_json()
    person_context = msg["result"]["context"]["id"]

    run_context = Context(parent_id=person_context)
    hass.bus.async_fire(
        "automation_triggered",
        {"entity_id": "automation.follow_hall", "name": "Follow hall"},
        context=run_context,
    )
    await hass.async_block_till_done()
    hass.states.async_set("light.porch", "on", context=run_context)
    hass.states.async_set("light.porch", "off")  # replace old state first
    hass.states.async_set("light.porch", "on", context=run_context)
    await hass.async_block_till_done()

    events = await recent(client, entity_id="light.porch")
    assert events[0]["cause"] == "automation"
    assert events[0]["ref"] == "automation.follow_hall"
    assert events[0]["actor_id"] == "user-ravi"


async def test_script_run_without_a_person(hass, hass_ws_client, started):
    run_context = Context()
    hass.bus.async_fire("script_started", {"entity_id": "script.movie", "name": "Movie"}, context=run_context)
    await hass.async_block_till_done()
    hass.states.async_set("light.tv", "off")
    hass.states.async_set("light.tv", "on", context=Context(parent_id=run_context.id))
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    event = (await recent(client, entity_id="light.tv"))[0]
    assert event["cause"] == "script"
    assert event["ref"] == "script.movie"
    assert event["actor_id"] is None


async def test_other_domains_and_noise_are_not_recorded(hass, hass_ws_client, started):
    hass.states.async_set("sensor.temp", "20")
    hass.states.async_set("sensor.temp", "21")
    hass.states.async_set("light.a", "unavailable")
    hass.states.async_set("light.a", "on")
    hass.states.async_set("light.b", "on")  # new entity: no old state
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    assert await recent(client) == []


async def test_control_rejects_bad_requests(hass, hass_ws_client, started, fake_light):
    client = await hass_ws_client(hass)
    ids = iter(range(10, 100))

    async def call(**over):
        base = {"id": next(ids), "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on"}
        await client.send_json({**base, **over})
        return await client.receive_json()

    assert (await call(domain="homeassistant", service="restart"))["error"]["code"] == "domain_not_allowed"
    assert (await call(service="no_such_service"))["error"]["code"] == "not_found"  # same code as call_service
    assert (await call(actor={"id": ""}))["error"]["code"] == "invalid_actor"
    assert (await call(actor={"id": "u", "source": "hacker"}))["error"]["code"] == "invalid_actor"


async def test_control_needs_admin(hass, hass_ws_client, started, fake_light, hass_read_only_access_token):
    client = await hass_ws_client(hass, hass_read_only_access_token)
    await client.send_json(
        {"id": 1, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on"}
    )
    msg = await client.receive_json()
    assert not msg["success"]
    assert msg["error"]["code"] == "unauthorized"


async def test_service_error_is_returned(hass, hass_ws_client, started):
    from homeassistant.exceptions import HomeAssistantError

    async def boom(call):
        raise HomeAssistantError("device offline")

    hass.services.async_register("light", "turn_on", boom)
    client = await hass_ws_client(hass)
    await client.send_json(
        {"id": 1, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on"}
    )
    msg = await client.receive_json()
    assert msg["error"]["code"] == "home_assistant_error"  # same code as call_service
    assert "device offline" in msg["error"]["message"]


async def test_stop_removes_listeners_and_state(hass):
    hass.data.setdefault(DOMAIN, {})
    stop = async_start(hass, DOMAIN)
    runtime = hass.data[DOMAIN][DATA_KEY]
    stop()
    assert DATA_KEY not in hass.data[DOMAIN]
    hass.states.async_set("light.x", "off")
    hass.states.async_set("light.x", "on")
    await hass.async_block_till_done()
    assert list(runtime.events) == []


# --- database ----------------------------------------------------------------


async def _wait_for_db(hass, runtime):
    for _ in range(50):
        await hass.async_block_till_done()
        if runtime.store is not None:
            return
    raise AssertionError("database did not open")


async def _flush(hass, runtime):
    batch = runtime.take_pending()
    await hass.async_add_executor_job(runtime.store.insert_many, batch)


async def _list(client, msg_id, **extra):
    await client.send_json({"id": msg_id, "type": "lovi/activity/list", **extra})
    msg = await client.receive_json()
    assert msg["success"], msg
    return msg["result"]


async def test_list_reads_from_the_database(hass, hass_ws_client, started, fake_light):
    await _wait_for_db(hass, started)
    client = await hass_ws_client(hass)
    await client.send_json(
        {"id": 1, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on"}
    )
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    await _flush(hass, started)

    result = await _list(client, 2)
    assert len(result["events"]) == 1
    event = result["events"][0]
    assert event["cause"] == "person" and event["actor_name"] == "Ravi"
    assert event["id"] >= 1
    assert result["next_before_id"] is None

    assert (await _list(client, 3, actor_id="someone-else"))["events"] == []
    assert len((await _list(client, 4, entity_id="light.hall"))["events"]) == 1


async def test_list_by_area_uses_the_registry(hass, hass_ws_client, started):
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import entity_registry as er

    await _wait_for_db(hass, started)
    hall = ar.async_get(hass).async_create("Hall")
    ents = er.async_get(hass)
    in_hall = ents.async_get_or_create("light", "test", "hall-1")
    ents.async_update_entity(in_hall.entity_id, area_id=hall.id)
    elsewhere = ents.async_get_or_create("light", "test", "bed-1")

    for entity_id in (in_hall.entity_id, elsewhere.entity_id):
        hass.states.async_set(entity_id, "off")
        hass.states.async_set(entity_id, "on")
    await hass.async_block_till_done()
    await _flush(hass, started)

    client = await hass_ws_client(hass)
    events = (await _list(client, 1, area_ids=[hall.id]))["events"]
    assert [e["entity_id"] for e in events] == [in_hall.entity_id]
    assert events[0]["area_id"] == hall.id
    assert (await _list(client, 2, area_ids=["no-such-room"]))["events"] == []


async def test_paging(hass, hass_ws_client, started):
    await _wait_for_db(hass, started)
    for i in range(5):
        hass.states.async_set("light.p", "off" if i % 2 else "on")
    await hass.async_block_till_done()
    await _flush(hass, started)
    client = await hass_ws_client(hass)
    first = await _list(client, 1, limit=2)
    assert len(first["events"]) == 2 and first["next_before_id"]
    second = await _list(client, 2, limit=2, before_id=first["next_before_id"])
    assert all(e["id"] < first["next_before_id"] for e in second["events"])


async def test_clear_one_person_then_all(hass, hass_ws_client, started, fake_light):
    await _wait_for_db(hass, started)
    client = await hass_ws_client(hass)
    await client.send_json(
        {"id": 1, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on"}
    )
    await client.receive_json()
    hass.states.async_set("light.hall", "off")  # wall switch
    await hass.async_block_till_done()
    await _flush(hass, started)

    await client.send_json({"id": 2, "type": "lovi/activity/clear", "actor_id": "user-ravi"})
    msg = await client.receive_json()
    assert msg["success"] and msg["result"]["removed"] == 1
    remaining = (await _list(client, 3))["events"]
    assert [e["cause"] for e in remaining] == ["device"]
    assert all(e["actor_id"] != "user-ravi" for e in await recent(client))

    await client.send_json({"id": nid(client), "type": "lovi/activity/clear"})
    assert (await client.receive_json())["result"]["removed"] == 1
    assert (await _list(client, nid(client)))["events"] == []
    assert await recent(client) == []


async def test_history_survives_a_restart(hass, hass_ws_client):
    hass.data.setdefault(DOMAIN, {})
    stop = async_start(hass, DOMAIN)
    runtime = hass.data[DOMAIN][DATA_KEY]
    await _wait_for_db(hass, runtime)
    hass.states.async_set("light.keep", "off")
    hass.states.async_set("light.keep", "on")
    await hass.async_block_till_done()
    stop()  # writes what is waiting, then closes
    await hass.async_block_till_done()

    stop2 = async_start(hass, DOMAIN)
    runtime2 = hass.data[DOMAIN][DATA_KEY]
    await _wait_for_db(hass, runtime2)
    client = await hass_ws_client(hass)
    events = (await _list(client, 1, entity_id="light.keep"))["events"]
    assert len(events) == 1 and events[0]["cause"] == "device"
    stop2()
    await hass.async_block_till_done()


async def test_write_failure_keeps_events_for_retry(hass, started):
    await _wait_for_db(hass, started)

    def broken(_batch):
        raise OSError("disk full")

    real = started.store.insert_many
    started.store.insert_many = broken
    hass.states.async_set("light.r", "off")
    hass.states.async_set("light.r", "on")
    await hass.async_block_till_done()
    # Run the same flush the timer runs.
    from homeassistant.util import dt as dt_util
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert len(started.pending) == 1  # put back, not lost

    started.store.insert_many = real
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=12))
    await hass.async_block_till_done()
    assert len(started.pending) == 0
    assert started.store.count() == 1


async def test_slow_device_after_context_window(hass, hass_ws_client, started):
    """The device confirms after Home Assistant dropped the command's context."""

    async def slow_turn_on(call):
        return None  # state arrives later, from the device

    hass.states.async_set("switch.zero", "off")
    hass.services.async_register("switch", "turn_on", slow_turn_on)
    client = await hass_ws_client(hass)
    await client.send_json(
        {
            "id": 1,
            "type": "lovi/control",
            "actor": RAVI,
            "domain": "switch",
            "service": "turn_on",
            "target": {"entity_id": "switch.zero"},
        }
    )
    assert (await client.receive_json())["success"]
    hass.states.async_set("switch.zero", "on")  # fresh context, no user
    await hass.async_block_till_done()
    event = (await recent(client, entity_id="switch.zero"))[0]
    assert event["cause"] == "person"
    assert event["actor_name"] == "Ravi"
    assert event["matched_by"] == "time"


async def test_fast_device_is_matched_by_context(hass, hass_ws_client, started, fake_light):
    client = await hass_ws_client(hass)
    await client.send_json(
        {
            "id": 1,
            "type": "lovi/control",
            "actor": RAVI,
            "domain": "light",
            "service": "turn_on",
            "target": {"entity_id": "light.hall"},
        }
    )
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    hass.states.async_set("light.hall", "off")  # wall switch
    hass.states.async_set("light.hall", "on")  # wall switch again, same as asked
    await hass.async_block_till_done()
    events = await recent(client, entity_id="light.hall")
    assert [e["cause"] for e in events] == ["device", "device", "person"]
    assert events[2]["matched_by"] == "context"


async def test_group_is_not_recorded_twice(hass, hass_ws_client, started):
    hass.states.async_set("light.cob_a", "off")
    hass.states.async_set("light.cob_b", "off")
    hass.states.async_set("light.office_cobs", "off", {"group_entities": ["light.cob_a", "light.cob_b"]})
    hass.states.async_set("light.office_cobs", "on", {"group_entities": ["light.cob_a", "light.cob_b"]})
    hass.states.async_set("light.cob_a", "on")
    hass.states.async_set("light.cob_b", "on")
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    assert sorted(e["entity_id"] for e in await recent(client)) == ["light.cob_a", "light.cob_b"]


async def test_command_to_a_group_credits_its_members(hass, hass_ws_client, started):
    async def slow(call):
        return None

    hass.services.async_register("light", "turn_on", slow)
    hass.states.async_set("light.cob_a", "off")
    hass.states.async_set("light.office_cobs", "off", {"entity_id": ["light.cob_a"]})
    client = await hass_ws_client(hass)
    await client.send_json(
        {"id": 1, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on",
         "target": {"entity_id": "light.office_cobs"}}
    )
    assert (await client.receive_json())["success"]
    hass.states.async_set("light.cob_a", "on")  # member reports later, fresh context
    await hass.async_block_till_done()
    event = (await recent(client))[0]
    assert event["entity_id"] == "light.cob_a"
    assert event["cause"] == "person" and event["matched_by"] == "time"


async def test_stats_command(hass, hass_ws_client, started):
    await _wait_for_db(hass, started)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "lovi/activity/stats"})
    msg = await client.receive_json()
    assert msg["success"]
    assert msg["result"]["database"] is True
    assert msg["result"]["rows"] == 0
    assert msg["result"]["retention_days"] == 90


async def test_control_errors_match_call_service(hass, hass_ws_client, started):
    """The worker swaps call_service for lovi/control, so the app must see the same answers."""
    import voluptuous as vol
    from homeassistant.exceptions import ServiceValidationError

    async def invalid(call):
        raise vol.Invalid("bad brightness")

    async def validation(call):
        raise ServiceValidationError("not allowed now")

    hass.services.async_register("light", "bad_format", invalid)
    hass.services.async_register("light", "bad_value", validation)
    client = await hass_ws_client(hass)

    async def both(service, msg_id):
        await client.send_json({"id": msg_id, "type": "call_service", "domain": "light", "service": service})
        plain = await client.receive_json()
        await client.send_json(
            {"id": msg_id + 1, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": service}
        )
        ours = await client.receive_json()
        return plain, ours

    for i, service in enumerate(["bad_format", "bad_value", "missing"]):
        plain, ours = await both(service, 10 + i * 2)
        assert plain["success"] is False and ours["success"] is False
        assert ours["error"]["code"] == plain["error"]["code"], service


async def test_control_result_matches_call_service(hass, hass_ws_client, started, fake_light):
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "call_service", "domain": "light", "service": "turn_on"})
    plain = await client.receive_json()
    await client.send_json({"id": 2, "type": "lovi/control", "actor": RAVI, "domain": "light", "service": "turn_on"})
    ours = await client.receive_json()
    assert set(ours["result"]) == set(plain["result"]) == {"context"}
    assert set(ours["result"]["context"]) == set(plain["result"]["context"])


async def test_info_lists_control_domains(hass, hass_ws_client, started):
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "lovi/info"})
    result = (await client.receive_json())["result"]
    assert "light" in result["control_domains"] and "homeassistant" not in result["control_domains"]


async def test_brightness_is_recorded_and_a_drag_is_one_row(hass, hass_ws_client, started, fake_light):
    hass.states.async_set("light.hall", "on", {"brightness": 255})
    await hass.async_block_till_done()
    # A slider drag: three quick changes, the state stays "on".
    for b in (200, 170, 153):
        hass.states.async_set("light.hall", "on", {"brightness": b})
        await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    events = await recent(client)
    assert len(events) == 2
    drag, turn_on = events
    assert (turn_on["from"], turn_on["to"], turn_on["level"]) == ("off", "on", 100)
    assert (drag["from"], drag["to"], drag["level"]) == ("on", "on", 60)
    assert drag["cause"] == "device"


async def test_same_level_attribute_change_is_not_recorded(hass, hass_ws_client, started, fake_light):
    hass.states.async_set("light.hall", "on", {"brightness": 153})
    await hass.async_block_till_done()
    hass.states.async_set("light.hall", "on", {"brightness": 153, "friendly_name": "Hall"})
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    assert len(await recent(client)) == 1


async def test_info_lists_level_feature(hass, hass_ws_client, started):
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "lovi/info"})
    msg = await client.receive_json()
    assert "activity_level" in msg["result"]["features"]


async def test_color_temp_is_recorded(hass, hass_ws_client, started, fake_light):
    hass.states.async_set("light.hall", "on", {"brightness": 153, "color_temp_kelvin": 2700})
    await hass.async_block_till_done()
    hass.states.async_set("light.hall", "on", {"brightness": 153, "color_temp_kelvin": 5000})
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)
    events = await recent(client)
    assert [(e["level"], e["color_temp"]) for e in events] == [(60, 5000), (60, 2700)]
