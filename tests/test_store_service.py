"""Unit tests of services/store/1.0.0/service.py, against a stub of the `collhive` shim."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "_collhive_stub"))

from collhive import ToolError  # noqa: E402  (the stub)

SERVICE = HERE.parent / "services" / "store" / "1.0.0" / "service.py"


def _load():
    sys.dont_write_bytecode = True  # never leave a __pycache__ inside a version folder
    spec = importlib.util.spec_from_file_location("store_service_under_test", SERVICE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


svc = _load()


def ctx(user_id="alice"):
    return SimpleNamespace(user=SimpleNamespace(id=user_id))


@pytest.fixture(autouse=True)
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("COLLHIVE_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("COLLHIVE_DATA_READONLY", raising=False)
    return tmp_path


A, B = ctx("alice"), ctx("bob")


def save(c, collection, key, value, tags=None):
    return svc.store_save(c, collection, key, json.dumps(value), tags)


# --- happy paths ----------------------------------------------------------------------------


def test_save_get_roundtrip_and_replace():
    assert save(A, "customers", "acme", {"phone": "1"}, "vip, renewal")["status"] == "created"
    got = svc.store_get(A, "customers", "acme")
    assert got["value"] == {"phone": "1"}
    assert got["tags"] == ["renewal", "vip"]
    assert save(A, "customers", "acme", {"phone": "2"})["status"] == "replaced"
    got2 = svc.store_get(A, "customers", "acme")
    assert got2["value"] == {"phone": "2"} and got2["tags"] == []
    assert got2["created_at"] <= got2["updated_at"]


def test_value_can_be_any_json_and_plain_text_becomes_a_string():
    for value in (5, [1, 2], None, "s", {"a": {"b": 1}}):
        save(A, "misc", "k", value)
        assert svc.store_get(A, "misc", "k")["value"] == value
    svc.store_save(A, "misc", "plain", "Call back on Monday")
    assert svc.store_get(A, "misc", "plain")["value"] == "Call back on Monday"
    with pytest.raises(ToolError, match="not valid JSON"):
        svc.store_save(A, "misc", "bad", '{"a": ')


def test_update_merges_shallowly():
    save(A, "customers", "acme", {"a": 1, "nested": {"x": 1}})
    out = svc.store_update(A, "customers", "acme", '{"b": 2, "nested": {"y": 2}}')
    assert out["value"] == {"a": 1, "b": 2, "nested": {"y": 2}}
    assert svc.store_get(A, "customers", "acme")["value"] == out["value"]


def test_update_errors():
    with pytest.raises(ToolError, match="no record"):
        svc.store_update(A, "customers", "ghost", '{"a": 1}')
    save(A, "customers", "text", "hello")
    with pytest.raises(ToolError, match="JSON object"):
        svc.store_update(A, "customers", "text", '{"a": 1}')
    save(A, "customers", "obj", {})
    with pytest.raises(ToolError):
        svc.store_update(A, "customers", "obj", "[1]")


def test_get_missing_is_a_tool_error():
    with pytest.raises(ToolError, match="no record 'x'"):
        svc.store_get(A, "customers", "x")


def test_delete_and_delete_collection():
    for k in "abc":
        save(A, "tmp", k, {"n": k})
    save(A, "keep", "k", 1)
    assert svc.store_delete(A, "tmp", "a")["status"] == "deleted"
    with pytest.raises(ToolError):
        svc.store_delete(A, "tmp", "a")
    assert svc.store_delete_collection(A, "tmp")["removed"] == 2
    assert svc.store_delete_collection(A, "tmp")["removed"] == 0
    assert svc.store_collections(A)["collections"] == [{"collection": "keep", "records": 1}]
    assert svc.store_search(A, "n")["hits"] == []  # the search index followed the deletes


def test_collections_counts():
    save(A, "b", "1", 1)
    save(A, "a", "1", 1)
    save(A, "a", "2", 1)
    assert svc.store_collections(A)["collections"] == [
        {"collection": "a", "records": 2},
        {"collection": "b", "records": 1},
    ]
    assert svc.store_collections(B)["collections"] == []


def test_validation_of_names_and_tags():
    for bad in ("", "  ", "x" * 65, "a/b", "-start", "a\nb"):
        with pytest.raises(ToolError):
            svc.store_save(A, bad, "k", "1")
    for bad in ("", "k" * 201, "a\x00b", "a\nb"):
        with pytest.raises(ToolError):
            svc.store_save(A, "c", bad, "1")
    with pytest.raises(ToolError):
        svc.store_save(A, "c", "k", "1", ",".join(f"t{i}" for i in range(svc.MAX_TAGS + 1)))
    with pytest.raises(ToolError):
        svc.store_save(A, "c", "k", "1", "x" * 41)
    svc.store_save(A, "c", "k", "1", '["One", "one", "two"]')
    assert svc.store_get(A, "c", "k")["tags"] == ["one", "two"]
    save(A, "clients", "société-été", {"v": 1})  # unicode is fine


# --- isolation ------------------------------------------------------------------------------


def test_employees_are_kept_apart(data_dir):
    save(A, "customers", "acme", {"owner": "alice"}, "vip")
    assert svc.store_collections(B)["collections"] == []
    with pytest.raises(ToolError):
        svc.store_get(B, "customers", "acme")
    with pytest.raises(ToolError):
        svc.store_update(B, "customers", "acme", '{"owner": "bob"}')
    with pytest.raises(ToolError):
        svc.store_delete(B, "customers", "acme")
    assert svc.store_delete_collection(B, "customers")["removed"] == 0
    assert svc.store_list(B, "customers")["records"] == []
    assert svc.store_search(B, "alice")["hits"] == []
    save(B, "customers", "acme", {"owner": "bob"})
    assert svc.store_get(A, "customers", "acme")["value"] == {"owner": "alice"}
    assert (data_dir / "users" / "alice" / "store.db").is_file()
    assert (data_dir / "users" / "bob" / "store.db").is_file()


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "x" * 129, "..", ".", "a b", "a\x00b", "a.b"])
def test_crafted_user_ids_are_refused(bad, data_dir):
    c = ctx(bad)
    for call in (
        lambda: svc.store_save(c, "c", "k", "1"),
        lambda: svc.store_get(c, "c", "k"),
        lambda: svc.store_collections(c),
        lambda: svc.store_list(c, "c"),
        lambda: svc.store_search(c, "word"),
        lambda: svc.store_delete(c, "c", "k"),
    ):
        with pytest.raises(ToolError, match="folder name"):
            call()
    with pytest.raises(ToolError, match="folder name"):
        svc.forget(c, bad)
    assert not (data_dir / "users").exists()
    assert list(data_dir.parent.glob("x")) == []


def test_non_string_user_id_is_refused():
    with pytest.raises(ToolError):
        svc.store_collections(ctx(123))


def test_missing_data_dir_is_a_clear_error(monkeypatch):
    monkeypatch.delenv("COLLHIVE_DATA_DIR")
    with pytest.raises(ToolError, match="storage is not turned on"):
        svc.store_collections(A)
    with pytest.raises(ToolError, match="storage is not turned on"):
        svc.forget(A, "alice")


# --- list, filters, pagination ------------------------------------------------------------------


def test_list_newest_first_and_prefix():
    for k in ("a-1", "a-2", "b-1"):
        save(A, "c", k, {"k": k})
    out = svc.store_list(A, "c")
    assert [r["key"] for r in out["records"]] == ["b-1", "a-2", "a-1"]
    assert out["next_cursor"] is None
    assert [r["key"] for r in svc.store_list(A, "c", prefix="a-")["records"]] == ["a-2", "a-1"]
    assert svc.store_list(A, "other")["records"] == []


def test_pagination_with_cursor_covers_everything_once():
    for i in range(7):
        save(A, "c", f"k{i}", {"i": i})
    seen, cursor = [], None
    while True:
        page = svc.store_list(A, "c", limit=3, cursor=cursor)
        assert len(page["records"]) <= 3
        seen += [r["key"] for r in page["records"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen == [f"k{i}" for i in (6, 5, 4, 3, 2, 1, 0)]
    with pytest.raises(ToolError, match="cursor"):
        svc.store_list(A, "c", cursor="not-a-cursor")


def test_pagination_survives_equal_timestamps(monkeypatch):
    monkeypatch.setattr(svc, "_now", lambda: "2026-01-01T00:00:00.000000+00:00")
    for k in ("c", "a", "b", "d"):
        save(A, "c", k, 1)
    p1 = svc.store_list(A, "c", limit=2)
    p2 = svc.store_list(A, "c", limit=2, cursor=p1["next_cursor"])
    assert [r["key"] for r in p1["records"] + p2["records"]] == ["a", "b", "c", "d"]
    assert p2["next_cursor"] is None


def test_limit_is_capped_and_validated():
    for i in range(3):
        save(A, "c", f"k{i}", 1)
    assert len(svc.store_list(A, "c", limit=100000)["records"]) == 3
    with pytest.raises(ToolError):
        svc.store_list(A, "c", limit=0)


def test_tag_filter_requires_all_tags():
    save(A, "c", "1", 1, "x, y")
    save(A, "c", "2", 1, "x")
    assert [r["key"] for r in svc.store_list(A, "c", tags="x")["records"]] == ["2", "1"]
    assert [r["key"] for r in svc.store_list(A, "c", tags="x,y")["records"]] == ["1"]
    assert svc.store_list(A, "c", tags="z")["records"] == []


def test_updated_after():
    save(A, "c", "old", 1)
    assert svc.store_list(A, "c", updated_after="2999-01-01")["records"] == []
    assert len(svc.store_list(A, "c", updated_after="2000-01-01T00:00:00Z")["records"]) == 1
    with pytest.raises(ToolError, match="updated_after"):
        svc.store_list(A, "c", updated_after="yesterday-ish")
    with pytest.raises(ToolError, match="updated_after"):
        svc.store_list(A, "c", updated_after="0001-01-01T00:00:00+05:00")


def _seed_where():
    save(A, "deals", "d1", {"status": "open", "amount": 150, "client": {"city": "Paris"}, "ok": True})
    save(A, "deals", "d2", {"status": "open", "amount": 50, "client": {"city": "Rome"}, "ok": False})
    save(A, "deals", "d3", {"status": "won", "amount": 500, "client": {"city": "Paris"}})


def keys(c, **kw):
    return sorted(r["key"] for r in svc.store_list(c, "deals", **kw)["records"])


def test_where_equality_and_operators():
    _seed_where()
    assert keys(A, where='{"status": "open"}') == ["d1", "d2"]
    assert keys(A, where='{"status": "open", "amount": {">": 100}}') == ["d1"]
    assert keys(A, where='{"amount": {">=": 150, "<": 500}}') == ["d1"]
    assert keys(A, where='{"amount": {"<=": 50}}') == ["d2"]
    assert keys(A, where='{"status": {"!=": "open"}}') == ["d3"]
    assert keys(A, where='{"amount": {"=": 500}}') == ["d3"]
    assert keys(A, where='{"ok": true}') == ["d1"]
    assert keys(A, where='{"missing_field": {"!=": 1}}') == ["d1", "d2", "d3"]
    assert keys(A, where='{"ok": null}') == ["d3"]  # a missing field is null


def test_where_compares_numbers_with_numbers_and_text_with_text():
    save(A, "t", "str", {"amount": "150", "ok": 1})
    save(A, "t", "num", {"amount": 50, "ok": True})
    save(A, "t", "obj", {"amount": {"eur": 1}, "ok": "true"})
    def found(where):
        return sorted(r["key"] for r in svc.store_list(A, "t", where=json.dumps(where))["records"])
    assert found({"amount": {">": 1000}}) == []
    assert found({"amount": {">": 10}}) == ["num"]
    assert found({"amount": {">": "100"}}) == ["str"]
    assert found({"amount": 150}) == []
    assert found({"amount": "150"}) == ["str"]
    assert found({"amount": 50}) == ["num"]
    assert found({"ok": True}) == ["num"]
    assert found({"ok": 1}) == ["str"]
    assert found({"amount": {"!=": 50}}) == ["obj", "str"]
    with pytest.raises(ToolError):
        found({"ok": {">": True}})
    with pytest.raises(ToolError):
        found({"amount": 2**70})
    found({"amount": 2**63 - 1})
    found({"amount": -(2**63)})
    with pytest.raises(ToolError):
        found({"amount": 2**63})


def test_where_dotted_paths():
    _seed_where()
    assert keys(A, where='{"client.city": "Paris"}') == ["d1", "d3"]
    assert keys(A, where='{"client.city": "Paris", "status": "won"}') == ["d3"]


@pytest.mark.parametrize(
    "where",
    [
        '{"status\') OR 1=1 --": "x"}',
        '{"a\\"; DROP TABLE records;--": 1}',
        '{"$.a": 1}',
        '{"a..b": 1}',
        '{".a": 1}',
        '{"a[0]": 1}',
        '{"": 1}',
        '{"status": {"LIKE": "x"}}',
        '{"status": {"=": [1]}}',
        '{"status": {">": null}}',
        '{"status": {}}',
        '[1]',
        'not json',
    ],
)
def test_where_refuses_hostile_or_malformed_input(where):
    _seed_where()
    with pytest.raises(ToolError):
        svc.store_list(A, "deals", where=where)
    assert len(svc.store_list(A, "deals")["records"]) == 3  # nothing was harmed


def test_where_operand_that_looks_like_sql_is_just_data():
    _seed_where()
    assert keys(A, where='{"status": "open\' OR \'1\'=\'1"}') == []


# --- search -------------------------------------------------------------------------------------


def test_search_finds_by_value_key_tags_and_collection():
    save(A, "customers", "acme-corp", {"note": "wants a renewal discount"}, "vip")
    save(A, "customers", "globex", {"note": "unrelated"})
    out = svc.store_search(A, "renewal discount")
    assert [(h["collection"], h["key"]) for h in out["hits"]] == [("customers", "acme-corp")]
    assert "renewal" in out["hits"][0]["snippet"]
    assert svc.store_search(A, "vip")["count"] == 1
    assert svc.store_search(A, "acme")["count"] == 1  # key
    assert svc.store_search(A, "rene")["count"] == 1  # prefix of the last word
    assert svc.store_search(A, "renewal", collection="other")["hits"] == []
    assert svc.store_search(A, "renewal", collection="customers")["count"] == 1


def test_search_follows_replace_and_update():
    save(A, "c", "k", {"note": "alpha"})
    save(A, "c", "k", {"note": "beta"})
    assert svc.store_search(A, "alpha")["hits"] == []
    assert svc.store_search(A, "beta")["count"] == 1
    svc.store_update(A, "c", "k", '{"note": "gamma"}')
    assert svc.store_search(A, "beta")["hits"] == []
    assert svc.store_search(A, "gamma")["count"] == 1


@pytest.mark.parametrize(
    "text",
    ['"', "a AND", "NEAR(", "foo*bar", "-x", "col:val", "(((", "a OR b NOT", "'; DROP TABLE records;--", "\\", "^start"],
)
def test_search_with_odd_punctuation_does_not_error(text):
    save(A, "c", "k", {"note": "a b foo bar start val x col"})
    try:
        out = svc.store_search(A, text)
    except ToolError as exc:  # only "no words at all" may be refused, never a syntax error
        assert "at least one word" in str(exc)
    else:
        assert isinstance(out["hits"], list)


def test_search_needs_a_word():
    with pytest.raises(ToolError, match="at least one word"):
        svc.store_search(A, "!!! ???")


# --- limits ---------------------------------------------------------------------------------------


def test_value_too_large():
    big = {"text": "x" * (svc.MAX_VALUE_BYTES + 1)}
    with pytest.raises(ToolError, match="too large"):
        save(A, "c", "big", big)
    save(A, "c", "ok", {"text": "x" * 1000})
    with pytest.raises(ToolError, match="too large"):
        svc.store_update(A, "c", "ok", json.dumps(big))
    assert svc.store_get(A, "c", "ok")["value"] == {"text": "x" * 1000}


def test_record_cap(monkeypatch):
    monkeypatch.setattr(svc, "MAX_RECORDS", 3)
    for i in range(3):
        save(A, "c", f"k{i}", i)
    with pytest.raises(ToolError, match="maximum of 3 records"):
        save(A, "c", "k3", 3)
    save(A, "c", "k0", "replaced")  # replacing is still allowed at the cap
    save(B, "c", "k0", 1)  # the cap is per employee
    svc.store_delete(A, "c", "k1")
    save(A, "c", "k3", 3)


# --- read-only folder -------------------------------------------------------------------------------


def test_readonly_folder_blocks_writes_but_not_reads(monkeypatch):
    save(A, "c", "k", {"note": "hello"}, "t")
    monkeypatch.setenv("COLLHIVE_DATA_READONLY", "1")
    writes = (
        lambda: svc.store_save(A, "c", "n", "1"),
        lambda: svc.store_update(A, "c", "k", '{"a": 1}'),
        lambda: svc.store_delete(A, "c", "k"),
        lambda: svc.store_delete_collection(A, "c"),
    )
    for write in writes:
        with pytest.raises(ToolError, match="full or read-only.*administrator"):
            write()
    assert svc.store_get(A, "c", "k")["value"] == {"note": "hello"}
    assert svc.store_list(A, "c")["count"] == 1
    assert svc.store_collections(A)["collections"] == [{"collection": "c", "records": 1}]
    assert svc.store_search(A, "hello")["count"] == 1
    # an employee who never saved anything reads as empty, and nothing is created for them
    assert svc.store_collections(B)["collections"] == []
    assert not (Path(svc._data_dir()) / "users" / "bob").exists()


def _operational(message, name):
    exc = sqlite3.OperationalError(message)
    exc.sqlite_errorname = name
    return exc


def _break_connect(monkeypatch, exc):
    def broken(path, create=True):
        raise exc

    monkeypatch.setattr(svc, "_connect_writable", broken)


def test_disk_full_becomes_the_full_message(monkeypatch):
    _break_connect(monkeypatch, _operational("database or disk is full", "SQLITE_FULL"))
    with pytest.raises(ToolError, match="full or read-only"):
        svc.store_save(A, "c", "k", "1")


def test_a_permission_problem_is_not_called_full(monkeypatch):
    _break_connect(monkeypatch, _operational("attempt to write a readonly database", "SQLITE_READONLY"))
    with pytest.raises(ToolError, match="cannot be written by this call.*administrator") as info:
        svc.store_save(A, "c", "k", "1")
    assert "full" not in str(info.value)


def test_sqlite_readonly_counts_as_full_only_when_the_folder_is_locked(monkeypatch):
    exc = _operational("attempt to write a readonly database", "SQLITE_READONLY")
    assert isinstance(svc._translate(exc), ToolError) and "cannot be written" in str(svc._translate(exc))
    monkeypatch.setenv("COLLHIVE_DATA_READONLY", "1")
    assert "full or read-only" in str(svc._translate(exc))


def test_disk_io_error_is_not_fullness():
    assert not svc._is_full_error(_operational("disk I/O error", "SQLITE_IOERR"))


def test_files_are_group_writable_under_umask_007(data_dir):
    import os

    old = os.umask(0o007)
    try:
        save(A, "c", "k", 1)
        with svc._db(A):  # a connection is open: -wal and -shm exist
            base = data_dir / "users" / "alice" / "store.db"
            for suffix in ("", "-wal", "-shm"):
                mode = os.stat(f"{base}{suffix}").st_mode
                assert mode & 0o060 == 0o060, (suffix, oct(mode))
    finally:
        os.umask(old)


def test_reads_create_nothing(data_dir):
    assert svc.store_collections(B)["collections"] == []
    assert svc.store_list(B, "c")["records"] == []
    assert svc.store_search(B, "word")["hits"] == []
    with pytest.raises(ToolError):
        svc.store_get(B, "c", "k")
    assert not (data_dir / "users").exists()


def test_a_current_database_is_opened_without_a_write_lock(data_dir):
    save(A, "c", "k", 1)
    holder = sqlite3.connect(data_dir / "users" / "alice" / "store.db", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")  # someone else holds the write lock
    try:
        assert svc.store_get(A, "c", "k")["value"] == 1  # a read is not blocked by it
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_oserror_erofs_becomes_the_full_message(monkeypatch):
    import errno

    def broken(path, create=True):
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(svc, "_connect_writable", broken)
    with pytest.raises(ToolError, match="full or read-only"):
        svc.store_save(A, "c", "k", "1")


def test_readonly_reads_see_records_still_in_the_wal(data_dir, tmp_path_factory, monkeypatch):
    import os
    import shutil

    save(A, "c", "old", {"note": "checkpointed"})
    src = data_dir / "users" / "alice" / "store.db"
    holder = sqlite3.connect(src, isolation_level=None)  # a live connection keeps the WAL in place
    holder.execute("PRAGMA wal_autocheckpoint = 0")
    holder.execute(
        "INSERT INTO records (collection, key, value, tags, created_at, updated_at) "
        "VALUES ('c', 'walonly', '{\"note\": \"zebra\"}', '[]', '2026-01-01', '2026-01-01')"
    )
    assert os.path.getsize(f"{src}-wal") > 0
    other = tmp_path_factory.mktemp("locked")
    dest = other / "users" / "alice"
    dest.mkdir(parents=True)
    for suffix in ("", "-wal", "-shm"):  # what a stopped container leaves behind
        shutil.copy(f"{src}{suffix}", f"{dest / 'store.db'}{suffix}")
    holder.close()
    monkeypatch.setenv("COLLHIVE_DATA_DIR", str(other))
    monkeypatch.setenv("COLLHIVE_DATA_READONLY", "1")
    dest.chmod(0o555)
    try:
        assert svc.store_get(A, "c", "walonly")["value"] == {"note": "zebra"}
        assert {r["key"] for r in svc.store_list(A, "c")["records"]} == {"old", "walonly"}
        assert svc.store_search(A, "zebra")["count"] == 1
    finally:
        dest.chmod(0o755)


def test_readonly_wal_without_shm_in_a_locked_folder_is_an_error(data_dir, tmp_path_factory, monkeypatch):
    import os
    import shutil

    save(A, "c", "old", 1)
    src = data_dir / "users" / "alice" / "store.db"
    holder = sqlite3.connect(src, isolation_level=None)
    holder.execute("PRAGMA wal_autocheckpoint = 0")
    holder.execute(
        "INSERT INTO records (collection, key, value, tags, created_at, updated_at) "
        "VALUES ('c', 'walonly', '1', '[]', '2026-01-01', '2026-01-01')"
    )
    assert os.path.getsize(f"{src}-wal") > 0
    other = tmp_path_factory.mktemp("locked-noshm")
    dest = other / "users" / "alice"
    dest.mkdir(parents=True)
    for suffix in ("", "-wal"):  # no -shm: SQLite cannot read the WAL without writing one
        shutil.copy(f"{src}{suffix}", f"{dest / 'store.db'}{suffix}")
    holder.close()
    monkeypatch.setenv("COLLHIVE_DATA_DIR", str(other))
    monkeypatch.setenv("COLLHIVE_DATA_READONLY", "1")
    dest.chmod(0o555)
    try:
        with pytest.raises(ToolError, match="cannot be read while it is full"):
            svc.store_list(A, "c")
    finally:
        dest.chmod(0o755)


# --- database setup ----------------------------------------------------------------------------------


def test_database_settings_and_schema_version(data_dir):
    save(A, "c", "k", 1)
    path = data_dir / "users" / "alice" / "store.db"
    con = sqlite3.connect(path)
    assert con.execute("SELECT version FROM schema_version").fetchall() == [(1,)]
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    con.close()
    with svc._db(A) as live:
        assert live.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert live.execute("PRAGMA busy_timeout").fetchone()[0] == svc.BUSY_TIMEOUT_SECONDS * 1000
    save(A, "c", "k2", 1)  # reopening an existing file does not migrate twice
    con = sqlite3.connect(path)
    assert con.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
    con.close()


def test_newer_schema_is_refused(data_dir):
    save(A, "c", "k", 1)
    con = sqlite3.connect(data_dir / "users" / "alice" / "store.db")
    con.execute("UPDATE schema_version SET version = 99")
    con.commit()
    con.close()
    with pytest.raises(ToolError, match="newer version"):
        svc.store_collections(A)


def test_connections_are_closed(monkeypatch):
    opened = []
    real = svc._connect_writable

    def spy(path, create=True):
        con = real(path, create)
        opened.append(con)
        return con

    monkeypatch.setattr(svc, "_connect_writable", spy)
    save(A, "c", "k", 1)
    svc.store_get(A, "c", "k")
    assert len(opened) == 2
    for con in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            con.execute("SELECT 1")


# --- concurrency ---------------------------------------------------------------------------------------


def test_concurrent_writers_all_succeed():
    errors = []

    def worker(n):
        try:
            for i in range(10):
                svc.store_save(A, "c", f"w{n}-{i}", json.dumps({"n": n, "i": i}))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert svc.store_collections(A)["collections"] == [{"collection": "c", "records": 60}]
    assert svc.store_search(A, "w3", limit=100)["count"] == 10


def _first_call_worker(barrier, results, user_id, n):
    try:
        barrier.wait()
        who = ctx(user_id)
        if n % 3 == 0:
            svc.store_collections(who)
        svc.store_save(who, "c", f"k{n}", json.dumps({"n": n}))
        results.put("ok")
    except BaseException as exc:  # noqa: BLE001
        results.put(f"{type(exc).__name__}: {exc}")


def test_concurrent_first_calls_of_a_new_employee_all_succeed():
    """Separate processes (as CollHive's calls are), released together on a brand-new employee: the
    first-use race is on the file's journal mode switch, which threads of one process do not hit."""
    import multiprocessing
    import os

    mp = multiprocessing.get_context("fork")
    workers = 12
    old = os.umask(0o007)
    try:
        for round_number in range(40):
            user_id = f"newbie{round_number}"
            barrier, results = mp.Barrier(workers), mp.Queue()
            procs = [
                mp.Process(target=_first_call_worker, args=(barrier, results, user_id, n))
                for n in range(workers)
            ]
            for proc in procs:
                proc.start()
            outcomes = [results.get(timeout=60) for _ in procs]
            for proc in procs:
                proc.join()
            assert outcomes == ["ok"] * workers, outcomes
            assert svc.store_collections(ctx(user_id))["collections"] == [
                {"collection": "c", "records": workers}
            ]
    finally:
        os.umask(old)


# --- forgetting an employee -----------------------------------------------------------------------------


def test_forget_removes_only_that_employees_folder(data_dir):
    save(A, "c", "k", 1)
    save(B, "c", "k", 2)
    svc.forget(ctx("deleted"), "alice")
    assert not (data_dir / "users" / "alice").exists()
    assert svc.store_get(B, "c", "k")["value"] == 2
    svc.forget(ctx("deleted"), "alice")  # idempotent
    svc.forget(ctx("deleted"), "never-existed")
    assert (data_dir / "users" / "bob" / "store.db").is_file()
    save(A, "c", "k", 3)  # a recreated employee starts fresh
    assert svc.store_list(A, "c")["count"] == 1


def test_tools_and_hook_are_marked_as_specified():
    marks = {n: getattr(f, "__collhive_tool__") for n, f in vars(svc).items() if hasattr(f, "__collhive_tool__")}
    assert marks == {
        "store_save": (False, False),
        "store_update": (False, False),
        "store_get": (True, False),
        "store_list": (True, False),
        "store_collections": (True, False),
        "store_search": (True, False),
        "store_delete": (False, True),
        "store_delete_collection": (False, True),
    }
    assert svc.forget.__collhive_hook__ == "forget_user"
