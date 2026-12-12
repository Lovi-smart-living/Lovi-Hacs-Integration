"""Tests for the activity SQLite store. It has no Home Assistant imports, so it is
loaded straight from its file."""

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "lovi_activity_store",
    Path(__file__).resolve().parent.parent / "custom_components" / "lovi" / "activity" / "store.py",
)
st = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = st
_SPEC.loader.exec_module(st)

DAY = 86400.0
NOW = 1_800_000_000.0


def ev(i=0, **over):
    base = {
        "ts": NOW + i,
        "entity_id": "light.hall",
        "area_id": "hall",
        "from": "off",
        "to": "on",
        "cause": "person",
        "ref": None,
        "user_id": None,
        "actor_id": "user-ravi",
        "actor_name": "Ravi",
        "source": "app",
        "self_reported": False,
        "context_id": f"c{i}",
    }
    base.update(over)
    return base


@pytest.fixture
def store(tmp_path):
    s = st.ActivityStore(str(tmp_path / "lovi_activity.db"))
    s.open()
    yield s
    s.close()


def test_insert_and_list_newest_first(store):
    assert store.insert_many([ev(0), ev(1), ev(2)]) == 3
    events = store.list()
    assert [e["context_id"] for e in events] == ["c2", "c1", "c0"]
    assert events[0]["from"] == "off" and events[0]["to"] == "on"
    assert events[0]["self_reported"] is False


def test_insert_nothing_is_fine(store):
    assert store.insert_many([]) == 0


def test_filters(store):
    store.insert_many(
        [
            ev(0, entity_id="light.a", area_id="hall", actor_id="u1"),
            ev(1, entity_id="light.b", area_id="bed", actor_id="u2"),
            ev(2, entity_id="light.a", area_id="hall", actor_id="u2"),
        ]
    )
    assert len(store.list(entity_id="light.a")) == 2
    assert len(store.list(area_id="bed")) == 1
    assert len(store.list(actor_id="u2")) == 2
    assert len(store.list(entity_ids=["light.a", "light.b"])) == 3
    assert store.list(entity_ids=[]) == []
    assert len(store.list(since=NOW + 1)) == 2
    assert len(store.list(until=NOW + 1)) == 2
    assert len(store.list(entity_id="light.a", actor_id="u2")) == 1


def test_paging_with_cursor(store):
    store.insert_many([ev(i) for i in range(10)])
    page1 = store.list(limit=4)
    page2 = store.list(limit=4, before_id=page1[-1]["id"])
    page3 = store.list(limit=4, before_id=page2[-1]["id"])
    ids = [e["id"] for e in page1 + page2 + page3]
    assert len(ids) == 10 and ids == sorted(ids, reverse=True) and len(set(ids)) == 10


def test_limit_is_capped(store):
    store.insert_many([ev(i) for i in range(5)])
    assert len(store.list(limit=10_000)) == 5
    assert len(store.list(limit=0)) == 1


def test_values_are_never_built_into_sql(store):
    store.insert_many([ev(0)])
    assert store.list(entity_id="x' OR '1'='1") == []
    assert store.list(actor_id="'; DROP TABLE events; --") == []
    assert store.count() == 1


def test_prune_by_age(store):
    store.insert_many([ev(0, ts=NOW - 100 * DAY), ev(1, ts=NOW - 10 * DAY), ev(2, ts=NOW)])
    assert store.prune(retention_days=90, max_rows=1000, now=NOW) == 1
    assert store.count() == 2


def test_prune_by_size_keeps_newest(store):
    store.insert_many([ev(i, ts=NOW) for i in range(10)])
    assert store.prune(retention_days=90, max_rows=4, now=NOW) == 6
    assert [e["context_id"] for e in store.list()] == ["c9", "c8", "c7", "c6"]


def test_prune_under_the_cap_deletes_nothing(store):
    store.insert_many([ev(i, ts=NOW) for i in range(3)])
    assert store.prune(retention_days=90, max_rows=10, now=NOW) == 0


def test_clear_and_clear_actor(store):
    store.insert_many([ev(0, actor_id="u1"), ev(1, actor_id="u2"), ev(2, actor_id="u2")])
    assert store.clear_actor("u2") == 2
    assert store.count() == 1
    assert store.clear() == 1
    assert store.count() == 0


def test_data_survives_reopen(tmp_path):
    path = str(tmp_path / "a.db")
    s = st.ActivityStore(path)
    s.open()
    s.insert_many([ev(0)])
    s.close()
    s2 = st.ActivityStore(path)
    s2.open()
    assert s2.count() == 1
    s2.close()


def test_uses_wal_and_schema_version(store, tmp_path):
    conn = sqlite3.connect(str(tmp_path / "lovi_activity.db"))
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == st.SCHEMA_VERSION
    conn.close()


def test_damaged_file_is_moved_aside(tmp_path):
    path = tmp_path / "lovi_activity.db"
    path.write_bytes(b"this is not a database" * 100)
    s = st.ActivityStore(str(path))
    s.open()
    s.insert_many([ev(0)])
    assert s.count() == 1
    s.close()
    assert list(tmp_path.glob("lovi_activity.db.damaged-*"))


def test_newer_schema_is_not_overwritten(tmp_path):
    path = tmp_path / "lovi_activity.db"
    conn = sqlite3.connect(str(path))
    conn.execute(f"PRAGMA user_version={st.SCHEMA_VERSION + 1}")
    conn.execute("CREATE TABLE marker (x)")
    conn.commit()
    conn.close()
    s = st.ActivityStore(str(path))
    s.open()  # moves the newer file aside instead of changing it
    s.close()
    moved = list(tmp_path.glob("lovi_activity.db.damaged-*"))
    assert moved
    check = sqlite3.connect(str(moved[0]))
    assert check.execute("PRAGMA user_version").fetchone()[0] == st.SCHEMA_VERSION + 1
    check.close()


def test_use_before_open_raises(tmp_path):
    with pytest.raises(RuntimeError):
        st.ActivityStore(str(tmp_path / "x.db")).count()


def test_version_1_database_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, entity_id TEXT NOT NULL,
            area_id TEXT, from_state TEXT, to_state TEXT, cause TEXT NOT NULL, ref TEXT,
            user_id TEXT, actor_id TEXT, actor_name TEXT, source TEXT,
            self_reported INTEGER NOT NULL DEFAULT 0, context_id TEXT
        );
        INSERT INTO events (ts, entity_id, cause) VALUES (1.0, 'light.old', 'device');
        PRAGMA user_version=1;
        """
    )
    conn.commit()
    conn.close()
    s = st.ActivityStore(str(path))
    s.open()
    old = s.list()
    assert len(old) == 1 and old[0]["entity_id"] == "light.old" and old[0]["matched_by"] is None
    s.insert_many([ev(0, matched_by="time")])
    assert s.list(limit=1)[0]["matched_by"] == "time"
    s.close()
    assert not list(tmp_path.glob("old.db.damaged-*"))
    check = sqlite3.connect(str(path))
    assert check.execute("PRAGMA user_version").fetchone()[0] == st.SCHEMA_VERSION
    check.close()


def test_version_2_database_drops_the_extra_indexes(tmp_path):
    path = tmp_path / "v2.db"
    s = st.ActivityStore(str(path))
    s.open()
    s.close()
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE INDEX idx_events_area ON events (area_id, id)")
    conn.execute("CREATE INDEX idx_events_ts ON events (ts)")
    conn.execute("INSERT INTO events (ts, entity_id, cause) VALUES (1.0, 'light.kept', 'device')")
    conn.execute("PRAGMA user_version=2")
    conn.commit()
    conn.close()
    s = st.ActivityStore(str(path))
    s.open()
    assert s.list()[0]["entity_id"] == "light.kept"
    s.close()
    conn = sqlite3.connect(str(path))
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert "idx_events_area" not in names and "idx_events_ts" not in names
    assert "idx_events_entity" in names and "idx_events_actor" in names
    conn.close()


def test_only_the_newest_damaged_file_is_kept(tmp_path):
    path = tmp_path / "lovi_activity.db"
    for stamp in ("1000", "2000", "3000"):
        (tmp_path / f"lovi_activity.db.damaged-{stamp}").write_bytes(b"x")
        (tmp_path / f"lovi_activity.db.damaged-{stamp}-wal").write_bytes(b"x")
    path.write_bytes(b"not a database" * 100)
    s = st.ActivityStore(str(path))
    s.open()
    s.close()
    left = sorted(p.name for p in tmp_path.glob("lovi_activity.db.damaged-*"))
    assert len({n.split("damaged-")[1].split("-")[0] for n in left}) == 1
    assert all("1000" not in n and "2000" not in n and "3000" not in n for n in left)


def test_stats(store):
    store.insert_many([ev(0), ev(5)])
    stats = store.stats()
    assert stats["rows"] == 2
    assert stats["oldest_ts"] == NOW and stats["newest_ts"] == NOW + 5
    assert stats["file_bytes"] > 0
    assert stats["max_rows"] == st.DEFAULT_MAX_ROWS


def test_level_is_stored(store):
    store.insert_many([ev(0, level=60), ev(1)])
    events = store.list()
    assert events[0]["level"] is None
    assert events[1]["level"] == 60


def test_version_3_database_gets_the_level_column(tmp_path):
    path = tmp_path / "v3.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, entity_id TEXT NOT NULL,
            area_id TEXT, from_state TEXT, to_state TEXT, cause TEXT NOT NULL, ref TEXT,
            user_id TEXT, actor_id TEXT, actor_name TEXT, source TEXT,
            self_reported INTEGER NOT NULL DEFAULT 0, context_id TEXT, matched_by TEXT
        );
        INSERT INTO events (ts, entity_id, cause) VALUES (1.0, 'light.kept', 'device');
        PRAGMA user_version=3;
        """
    )
    conn.commit()
    conn.close()
    s = st.ActivityStore(str(path))
    s.open()
    assert s.list()[0]["level"] is None
    s.insert_many([ev(0, level=25)])
    assert s.list(limit=1)[0]["level"] == 25
    s.close()
    assert not list(tmp_path.glob("v3.db.damaged-*"))
