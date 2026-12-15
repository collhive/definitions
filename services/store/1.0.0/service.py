"""Store: a schemaless notebook on SQLite, one database file per employee (Python, standard library only).

Records live in named collections (`customers`, `follow-ups`), each under a key, and hold any JSON
value plus optional tags. The data folder (COLLHIVE_DATA_DIR) is shared by every employee's calls, so
the service keeps employees apart itself: the file of employee X is `<data dir>/users/<X>/store.db`,
and `_user_dir` is the ONE function that turns an employee id into a path. A tool never builds a path.

The tool parameters are strings because CollHive's Python shim describes scalar parameters only
(str, int, float, bool): `value`, `fields`, `where` and `tags` therefore arrive as text (JSON text, or
a comma separated list for tags) and are parsed here.
"""

from __future__ import annotations

import base64
import contextlib
import datetime
import errno
import json
import os
import pathlib
import re
import shutil
import sqlite3
import time

from collhive import ToolError, forget_user, tool

# --- limits -------------------------------------------------------------------------------

SCHEMA_VERSION = 1
MAX_VALUE_BYTES = 64 * 1024  # one record's value, serialized as JSON (UTF-8)
MAX_RECORDS = 10_000  # records per employee
MAX_TAGS = 20  # tags per record
MAX_TAG_CHARS = 40
MAX_COLLECTION_CHARS = 64
MAX_KEY_CHARS = 200
MAX_PREFIX_CHARS = 200
MAX_FILTERS = 10  # conditions in one `where`
MAX_FIELD_CHARS = 128
DEFAULT_LIMIT = 20
MAX_LIMIT = 100
MAX_SEARCH_TERMS = 20
MAX_SEARCH_CHARS = 500
MAX_LIST_RESPONSE_BYTES = 128 * 1024  # a page is cut short (with a cursor) beyond this
BUSY_TIMEOUT_SECONDS = 10
WAL_SWITCH_SECONDS = 2

DATA_DIR_ENV = "COLLHIVE_DATA_DIR"
READONLY_ENV = "COLLHIVE_DATA_READONLY"

_USER_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_COLLECTION = re.compile(r"\w[\w .:-]*")  # \w is unicode-aware: "clients", "suivis", "follow-ups"
_FIELD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z0-9_]+)*")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TERM = re.compile(r"\w+")

_FULL_MESSAGE = (
    "The store is full or read-only, so nothing can be saved or deleted now. Reading still works. "
    "Ask an administrator to raise the store's size or to delete data."
)
_NOT_ENABLED_MESSAGE = (
    "The store has no data folder: storage is not turned on for this service. "
    "Ask an administrator to turn on the service's storage."
)

_OPERATORS = {"=": "=", "!=": "=", "<": "<", "<=": "<=", ">": ">", ">=": ">="}

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)",
    """CREATE TABLE IF NOT EXISTS records (
        collection TEXT NOT NULL,
        key        TEXT NOT NULL,
        value      TEXT NOT NULL,
        tags       TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (collection, key)
    )""",
    "CREATE INDEX IF NOT EXISTS records_updated ON records (collection, updated_at DESC, key)",
    "CREATE VIRTUAL TABLE IF NOT EXISTS records_fts USING fts5 (collection, key, tags, body)",
    """CREATE TRIGGER IF NOT EXISTS records_ai AFTER INSERT ON records BEGIN
        INSERT INTO records_fts (rowid, collection, key, tags, body)
        VALUES (new.rowid, new.collection, new.key, new.tags, new.value);
    END""",
    """CREATE TRIGGER IF NOT EXISTS records_ad AFTER DELETE ON records BEGIN
        DELETE FROM records_fts WHERE rowid = old.rowid;
    END""",
    """CREATE TRIGGER IF NOT EXISTS records_au AFTER UPDATE ON records BEGIN
        DELETE FROM records_fts WHERE rowid = old.rowid;
        INSERT INTO records_fts (rowid, collection, key, tags, body)
        VALUES (new.rowid, new.collection, new.key, new.tags, new.value);
    END""",
)


# --- where the data lives (the only code that builds a path) --------------------------------


def _check_user_id(user_id) -> str:
    if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
        raise ToolError("This employee's id cannot be used as a folder name, so the store refuses the call.")
    return user_id


def _data_dir() -> pathlib.Path:
    raw = os.environ.get(DATA_DIR_ENV)
    if not raw:
        raise ToolError(_NOT_ENABLED_MESSAGE)
    return pathlib.Path(raw)


def _user_dir(user_id) -> pathlib.Path:
    """`<data dir>/users/<user id>`, after the id passed the strict check."""
    return _data_dir() / "users" / _check_user_id(user_id)


def _sqlite_code(exc: BaseException) -> str:
    name = getattr(exc, "sqlite_errorname", "") or ""
    if name:
        return name
    text = str(exc).lower()  # Python before 3.11 has no error name
    if "disk is full" in text:
        return "SQLITE_FULL"
    if "readonly database" in text:
        return "SQLITE_READONLY"
    return ""


def _is_full_error(exc: BaseException) -> bool:
    """True when the store is out of room: the folder is locked read-only (CollHive says so in the
    environment), the disk or quota is full. A plain permission problem is NOT fullness."""
    if isinstance(exc, OSError):
        return exc.errno in (errno.EROFS, errno.ENOSPC, errno.EDQUOT)
    code = _sqlite_code(exc)
    if code == "SQLITE_FULL":
        return True
    return code.startswith("SQLITE_READONLY") and os.environ.get(READONLY_ENV) == "1"


def _is_unwritable_error(exc: BaseException) -> bool:
    return _sqlite_code(exc).startswith("SQLITE_READONLY") and os.environ.get(READONLY_ENV) != "1"


def _schema_version(con: sqlite3.Connection) -> int:
    try:
        row = con.execute("SELECT MAX(version) FROM schema_version").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return 0
        raise
    return row[0] if row and row[0] is not None else 0


def _check_version(current: int) -> None:
    if current > SCHEMA_VERSION:
        raise ToolError("The store's database was written by a newer version of this service.")


def _migrate(con: sqlite3.Connection) -> None:
    """Create or upgrade the schema. A file that is already current is checked without a write lock."""
    current = _schema_version(con)
    _check_version(current)
    if current >= SCHEMA_VERSION:
        return
    con.execute("BEGIN IMMEDIATE")
    try:
        current = _schema_version(con)  # another call may have done it meanwhile
        _check_version(current)
        if current < 1:
            for statement in _SCHEMA:
                con.execute(statement)
            con.execute("INSERT INTO schema_version (version) VALUES (?)", (1,))
        con.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            con.execute("ROLLBACK")
        raise


def _empty_store() -> sqlite3.Connection:
    """An in-memory store with no records, for an employee who has never saved anything."""
    con = sqlite3.connect(":memory:", isolation_level=None)
    for statement in _SCHEMA:
        con.execute(statement)
    return con


def _ensure_wal(con: sqlite3.Connection) -> None:
    """Switch to WAL mode if needed. The switch needs an exclusive lock and SQLite does not wait
    out the busy timeout for it, so it is retried here for a short while (two first calls of a new
    employee can race)."""
    deadline = time.monotonic() + WAL_SWITCH_SECONDS
    while True:
        try:
            if str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal":
                return
            con.execute("PRAGMA journal_mode = WAL")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            if time.monotonic() >= deadline:
                raise
        else:
            return
        time.sleep(0.02)


def _connect_writable(path: pathlib.Path, create: bool = True) -> sqlite3.Connection:
    if not path.exists():
        if not create:
            return _empty_store()  # a read creates nothing
        path.parent.mkdir(parents=True, exist_ok=True)
        # Create the file group read-write: the runtime's umask 007 would make SQLite create it 0640,
        # and the employee's next call runs as another user of the same group. -wal and -shm copy the
        # mode of the database file.
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o660))
        except FileExistsError:
            pass
    con = sqlite3.connect(path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
    try:
        con.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_SECONDS * 1000}")
        _ensure_wal(con)
        con.execute("PRAGMA foreign_keys = ON")
        _migrate(con)
    except BaseException:
        con.close()
        raise
    return con


def _connect_readonly(path: pathlib.Path) -> sqlite3.Connection:
    """The folder is read-only: read the file without locking or creating anything. A file that
    does not exist (nothing was ever saved) reads as an empty store."""
    if not path.exists():
        return _empty_store()
    # Committed data may still sit in the -wal file (a call killed before it checkpointed). SQLite
    # ignores the WAL of an immutable database, so immutable is used only when there is no WAL data;
    # otherwise the file is opened plain read-only so that SQLite reads the WAL as well.
    wal = pathlib.Path(f"{path}-wal")
    has_wal = wal.exists() and wal.stat().st_size > 0
    flags = "mode=ro" if has_wal else "mode=ro&immutable=1"
    con = None
    try:
        con = sqlite3.connect(f"{path.as_uri()}?{flags}", uri=True, isolation_level=None)
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
        if has_wal:
            con.execute("SELECT COUNT(*) FROM records").fetchone()
    except sqlite3.Error as exc:
        if con is not None:
            con.close()
        raise ToolError(
            "The store cannot be read while it is full. "
            "Ask an administrator to raise the store's size or to delete data."
        ) from exc
    return con


@contextlib.contextmanager
def _db(context, write: bool = False):
    """THE function from a call's context to a database connection (closed when the call ends)."""
    readonly = os.environ.get(READONLY_ENV) == "1"
    if write and readonly:
        raise ToolError(_FULL_MESSAGE)
    path = _user_dir(context.user.id) / "store.db"
    try:
        con = _connect_readonly(path) if readonly else _connect_writable(path, create=write)
    except (sqlite3.OperationalError, OSError) as exc:
        if isinstance(exc, FileNotFoundError):
            raise ToolError(_NOT_ENABLED_MESSAGE) from exc
        raise _translate(exc) from exc
    try:
        yield con
    except (sqlite3.OperationalError, OSError) as exc:
        raise _translate(exc) from exc
    finally:
        con.close()


def _translate(exc: BaseException) -> BaseException:
    if _is_full_error(exc):
        return ToolError(_FULL_MESSAGE)
    if _is_unwritable_error(exc):
        return ToolError(
            "The store's file cannot be written by this call; this is a fault in the service's "
            "data folder, report it to an administrator."
        )
    if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
        return ToolError("The store is busy with another call. Try again in a moment.")
    return exc


@contextlib.contextmanager
def _transaction(con: sqlite3.Connection):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
        con.execute("COMMIT")
    except BaseException:
        with contextlib.suppress(sqlite3.Error):
            con.execute("ROLLBACK")
        raise


# --- validation and parsing -----------------------------------------------------------------


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")


def _collection(name) -> str:
    text = name.strip() if isinstance(name, str) else ""
    if not text or len(text) > MAX_COLLECTION_CHARS or not _COLLECTION.fullmatch(text):
        raise ToolError(
            f"A collection name is 1 to {MAX_COLLECTION_CHARS} characters: letters, digits, spaces and "
            "'_ . : -', starting with a letter or digit (for example 'customers' or 'follow-ups')."
        )
    return text


def _key(key) -> str:
    text = key.strip() if isinstance(key, str) else ""
    if not text or len(text) > MAX_KEY_CHARS or _CONTROL.search(text):
        raise ToolError(
            f"A key is 1 to {MAX_KEY_CHARS} characters without control characters "
            "(for example 'acme-corp' or '2026-03-14-call')."
        )
    return text


def _loads(text, what: str):
    try:
        return json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise ToolError(f"{what} is not valid JSON text ({exc}).") from None


def _serialize(value) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (ValueError, TypeError) as exc:
        raise ToolError(f"The value cannot be stored as JSON ({exc}).") from None
    if len(text.encode("utf-8")) > MAX_VALUE_BYTES:
        raise ToolError(
            f"The value is too large: at most {MAX_VALUE_BYTES // 1024} KiB of JSON per record. "
            "Split it into several records or keep a summary."
        )
    return text


def _parse_value(text) -> object:
    """JSON text. A plain sentence that is not JSON is kept as a string; text that starts like an
    object or array but does not parse is refused (it is almost certainly a typo)."""
    if not isinstance(text, str):
        raise ToolError("value must be text: JSON text, or plain text to store as a string.")
    if len(text) > MAX_VALUE_BYTES * 4:
        _serialize("x" * (MAX_VALUE_BYTES + 1))  # raises the "too large" error
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        if text.lstrip()[:1] in ("{", "["):
            raise ToolError(
                "value looks like a JSON object or array but is not valid JSON. Fix it, or pass a "
                "JSON string (in double quotes) to store it as text."
            ) from None
        return text


def _parse_object(text, what: str) -> dict:
    if not isinstance(text, str):
        raise ToolError(f"{what} must be a JSON object given as text, for example {{\"status\": \"open\"}}.")
    parsed = _loads(text, what)
    if not isinstance(parsed, dict):
        raise ToolError(f"{what} must be a JSON object, for example {{\"status\": \"open\"}}.")
    return parsed


def _tags(tags) -> list[str]:
    """A JSON array of strings or a comma separated list; lower-cased, de-duplicated, sorted."""
    if tags is None or (isinstance(tags, str) and not tags.strip()):
        return []
    if not isinstance(tags, str):
        raise ToolError("tags must be text: a comma separated list such as 'vip, renewal'.")
    items = _loads(tags, "tags") if tags.lstrip().startswith("[") else tags.split(",")
    if not isinstance(items, list) or not all(isinstance(t, str) for t in items):
        raise ToolError("tags must be a list of words, for example 'vip, renewal'.")
    out = set()
    for item in items:
        tag = item.strip().lower()
        if not tag:
            continue
        if len(tag) > MAX_TAG_CHARS or _CONTROL.search(tag) or "," in tag:
            raise ToolError(f"A tag is 1 to {MAX_TAG_CHARS} characters without commas or control characters.")
        out.add(tag)
    if len(out) > MAX_TAGS:
        raise ToolError(f"At most {MAX_TAGS} tags per record.")
    return sorted(out)


def _limit(limit, default: int = DEFAULT_LIMIT) -> int:
    if limit is None:
        return default
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ToolError(f"limit must be a whole number from 1 to {MAX_LIMIT}.")
    return min(limit, MAX_LIMIT)


def _timestamp(text: str) -> str:
    raw = text.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        moment = datetime.datetime.fromisoformat(raw)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=datetime.timezone.utc)
        return moment.astimezone(datetime.timezone.utc).isoformat(timespec="microseconds")
    except (ValueError, OverflowError):
        raise ToolError("updated_after must be a date or date-time such as '2026-03-01' or '2026-03-01T09:30:00Z'.") from None


def _encode_cursor(updated_at: str, key: str) -> str:
    return base64.urlsafe_b64encode(json.dumps([updated_at, key]).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, str]:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if isinstance(data, list) and len(data) == 2 and all(isinstance(x, str) for x in data):
            return data[0], data[1]
    except (ValueError, TypeError):
        pass
    raise ToolError("The cursor is not valid. Use the next_cursor of the previous page unchanged.")


def _typed_test(operand, operator: str) -> tuple[str, list]:
    """SQL (path placeholders first, then operand placeholders) of `field <operator> operand`, true
    only for a value of the operand's JSON type: numbers compare with numbers, text with text."""
    if operand is None:
        return "(json_type(value, ?) IS NULL OR json_type(value, ?) = 'null')", []
    if isinstance(operand, bool):
        return f"json_type(value, ?) = '{'true' if operand else 'false'}'", []
    if isinstance(operand, str):
        return f"(json_type(value, ?) = 'text' AND json_extract(value, ?) {_OPERATORS[operator]} ?)", [operand]
    return (
        f"(json_type(value, ?) IN ('integer', 'real') AND json_extract(value, ?) {_OPERATORS[operator]} ?)",
        [operand],
    )


def _where_clauses(where: dict) -> tuple[list[str], list]:
    """SQL for `where`: field paths and operands are always bound parameters, never text in the SQL."""
    if len(where) > MAX_FILTERS:
        raise ToolError(f"At most {MAX_FILTERS} fields in where.")
    clauses: list[str] = []
    params: list = []
    for field, condition in where.items():
        if not isinstance(field, str) or len(field) > MAX_FIELD_CHARS or not _FIELD.fullmatch(field):
            raise ToolError(
                f"Field name {str(field)[:40]!r} is not allowed in where: use a top-level field or a "
                "dotted path of letters, digits and underscores, such as 'status' or 'address.city'."
            )
        tests = condition if isinstance(condition, dict) and condition else {"=": condition}
        if isinstance(condition, dict) and not condition:
            raise ToolError(f"The condition for {field!r} is empty.")
        for operator, operand in tests.items():
            if operator not in _OPERATORS:
                raise ToolError(
                    f"Unknown operator {str(operator)[:20]!r} for {field!r}; use =, !=, <, <=, > or >=."
                )
            if operand is not None and not isinstance(operand, (str, int, float)):
                raise ToolError(f"The value to compare {field!r} with must be text, a number, true, false or null.")
            if operand is None and operator not in ("=", "!="):
                raise ToolError(f"null can only be used with = or != (field {field!r}).")
            if isinstance(operand, bool) and operator not in ("=", "!="):
                raise ToolError(f"true and false can only be used with = or != (field {field!r}).")
            if isinstance(operand, int) and not isinstance(operand, bool) and not -(2**63) <= operand < 2**63:
                raise ToolError(f"The number to compare {field!r} with is too large.")
            if isinstance(operand, float) and operand != operand:
                raise ToolError(f"The number to compare {field!r} with is not valid.")
            positive, more = _typed_test(operand, "=" if operator == "!=" else operator)
            path = "$." + field
            if operator == "!=":
                # not equal also holds when the field is missing or has another type
                clauses.append(f"NOT COALESCE(({positive}), 0)")
            else:
                clauses.append(positive)
            params += [path] * positive.count("json_type(") + [path] * positive.count("json_extract(")
            params += more
    return clauses, params


def _public(row) -> dict:
    return {
        "collection": row["collection"],
        "key": row["key"],
        "value": json.loads(row["value"]),
        "tags": json.loads(row["tags"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row(con, collection: str, key: str):
    con.row_factory = sqlite3.Row
    return con.execute(
        "SELECT * FROM records WHERE collection = ? AND key = ?", (collection, key)
    ).fetchone()


def _missing(collection: str, key: str) -> ToolError:
    return ToolError(
        f"There is no record '{key}' in the collection '{collection}'. "
        "Use store_list or store_search to find the right key, or store_save to create it."
    )


# --- tools ----------------------------------------------------------------------------------


@tool
def store_save(context, collection: str, key: str, value: str, tags: str | None = None):
    """Remember something: create a record, or replace the record with the same collection and key.
    Use it after the employee tells you a fact or agrees something that should survive this conversation (a customer's preferences, a follow-up, a decision). Name the collection after the kind of thing ("customers", "follow-ups", "decisions") and the key after the thing itself ("acme-corp", "2026-03-14-call"). The value can be any JSON: an object such as {"phone": "555-0100", "status": "open"} is best because its fields can be filtered and updated later. Never store passwords or other secrets.

    Args:
        collection: Kind of record, for example "customers". Letters, digits, spaces and _ . : - only.
        key: Name of the record inside the collection, for example "acme-corp".
        value: The content as JSON text (an object, array, number, ...). Plain text that is not JSON is stored as a string.
        tags: Optional labels as a comma separated list, for example "vip, renewal".
    """
    collection, key, tag_list = _collection(collection), _key(key), _tags(tags)
    text = _serialize(_parse_value(value))
    with _db(context, write=True) as con:
        with _transaction(con):
            exists = con.execute(
                "SELECT 1 FROM records WHERE collection = ? AND key = ?", (collection, key)
            ).fetchone()
            if not exists and con.execute("SELECT COUNT(*) FROM records").fetchone()[0] >= MAX_RECORDS:
                raise ToolError(
                    f"The store holds the maximum of {MAX_RECORDS} records. Delete records that are "
                    "no longer needed (store_delete, store_delete_collection) before saving more."
                )
            now = _now()
            con.execute(
                "INSERT INTO records (collection, key, value, tags, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (collection, key) DO UPDATE SET "
                "value = excluded.value, tags = excluded.tags, updated_at = excluded.updated_at",
                (collection, key, text, json.dumps(tag_list), now, now),
            )
    return {"collection": collection, "key": key, "status": "replaced" if exists else "created"}


@tool
def store_update(context, collection: str, key: str, fields: str):
    """Change some fields of an existing record without rewriting the rest. The fields are merged into the record's top-level JSON object: listed fields are set (or added), all other fields stay as they are. Use it to move a follow-up to "done" or to add a phone number. It fails if the record does not exist or its value is not a JSON object; use store_save to replace a whole record.

    Args:
        collection: Collection of the record, for example "customers".
        key: Key of the record.
        fields: JSON object text with the fields to set, for example {"status": "done"}.
    """
    collection, key = _collection(collection), _key(key)
    changes = _parse_object(fields, "fields")
    with _db(context, write=True) as con:
        with _transaction(con):
            row = _row(con, collection, key)
            if row is None:
                raise _missing(collection, key)
            current = json.loads(row["value"])
            if not isinstance(current, dict):
                raise ToolError(
                    f"The record '{key}' does not hold a JSON object, so its fields cannot be merged. "
                    "Use store_save to replace it."
                )
            current.update(changes)
            text = _serialize(current)
            con.execute(
                "UPDATE records SET value = ?, updated_at = ? WHERE collection = ? AND key = ?",
                (text, _now(), collection, key),
            )
    return {"collection": collection, "key": key, "status": "updated", "value": current}


@tool(read_only=True)
def store_get(context, collection: str, key: str):
    """Read one record when you know its collection and key. Returns the value, tags and the times it was created and last changed. If you do not know the key, use store_search or store_list instead.

    Args:
        collection: Collection of the record, for example "customers".
        key: Key of the record.
    """
    collection, key = _collection(collection), _key(key)
    with _db(context) as con:
        row = _row(con, collection, key)
        if row is None:
            raise _missing(collection, key)
        return _public(row)


@tool(read_only=True)
def store_list(
    context,
    collection: str,
    prefix: str | None = None,
    tags: str | None = None,
    where: str | None = None,
    updated_after: str | None = None,
    limit: int | None = None,
    cursor: str | None = None,
):
    """List the records of one collection, most recently changed first, a page at a time. Narrow the list with a key prefix, tags (records must have all of them), field filters or a date. When the answer has next_cursor, pass it back as cursor to get the next page. To find something by its words use store_search instead.

    Args:
        collection: Collection to list, for example "follow-ups".
        prefix: Only records whose key starts with this text.
        tags: Only records that have all these tags, as a comma separated list.
        where: JSON object text filtering on fields of the value, for example {"status": "open", "amount": {">": 100}}. A plain value means equals; the operators are =, !=, <, <=, > and >=; a field may be a dotted path such as "address.city". Compare numbers with numbers and text with text: 150 does not match "150", and true does not match 1. A record without the field (or with another type) matches only != and null.
        updated_after: Only records changed after this date or date-time (ISO 8601, for example 2026-03-01).
        limit: How many records at most (default 20, maximum 100).
        cursor: The next_cursor of the previous page.
    """
    collection = _collection(collection)
    clauses, params = ["collection = ?"], [collection]
    if prefix:
        if len(prefix) > MAX_PREFIX_CHARS:
            raise ToolError(f"prefix is at most {MAX_PREFIX_CHARS} characters.")
        clauses.append("substr(key, 1, length(?)) = ?")
        params += [prefix, prefix]
    for tag in _tags(tags):
        clauses.append("EXISTS (SELECT 1 FROM json_each(records.tags) WHERE json_each.value = ?)")
        params.append(tag)
    if where and where.strip():
        more, more_params = _where_clauses(_parse_object(where, "where"))
        clauses += more
        params += more_params
    if updated_after and updated_after.strip():
        clauses.append("updated_at > ?")
        params.append(_timestamp(updated_after))
    if cursor:
        at, after_key = _decode_cursor(cursor)
        clauses.append("(updated_at < ? OR (updated_at = ? AND key > ?))")
        params += [at, at, after_key]
    size = _limit(limit, DEFAULT_LIMIT)
    sql = (
        "SELECT * FROM records WHERE " + " AND ".join(clauses)
        + " ORDER BY updated_at DESC, key ASC LIMIT ?"
    )
    with _db(context) as con:
        con.row_factory = sqlite3.Row
        try:
            rows = con.execute(sql, params + [size + 1]).fetchall()
        except sqlite3.OperationalError as exc:
            translated = _translate(exc)
            if translated is not exc:
                raise translated from None
            raise ToolError(f"The filter could not be applied ({exc}).") from None
    more = len(rows) > size
    records, used = [], 0
    for row in rows[:size]:
        record = _public(row)
        used += len(row["value"])
        if records and used > MAX_LIST_RESPONSE_BYTES:
            more = True
            break
        records.append(record)
    result = {"records": records, "count": len(records), "next_cursor": None}
    if more and records:
        last = records[-1]
        result["next_cursor"] = _encode_cursor(last["updated_at"], last["key"])
    return result


@tool(read_only=True)
def store_collections(context):
    """List the collections that exist and how many records each holds. Use it to see what has been remembered before choosing where to look or save."""
    with _db(context) as con:
        rows = con.execute(
            "SELECT collection, COUNT(*) FROM records GROUP BY collection ORDER BY collection"
        ).fetchall()
    return {"collections": [{"collection": c, "records": n} for c, n in rows]}


@tool(read_only=True)
def store_search(context, text: str, collection: str | None = None, limit: int | None = None):
    """Find records by the words they contain (in the collection name, key, tags and value, including the names of the value's fields: \"status\" finds records that have a status field). Run it BEFORE answering a question about a customer, project or agreement the employee may have told you about earlier. Every word must match; the last word also matches as a prefix. Returns the collection, key and a short snippet of each hit, best match first; use store_get for the whole record.

    Args:
        text: Words to look for, for example "acme renewal". Punctuation is ignored.
        collection: Only search this collection.
        limit: How many hits at most (default 10, maximum 100).
    """
    if not isinstance(text, str):
        raise ToolError("text must be words to search for.")
    terms = _TERM.findall(text[:MAX_SEARCH_CHARS])[:MAX_SEARCH_TERMS]
    if not terms:
        raise ToolError("Give at least one word to search for.")
    query = " ".join(f'"{term}"' for term in terms[:-1]) + (" " if len(terms) > 1 else "")
    query += f'"{terms[-1]}"*'  # every term is a quoted string, so no input is FTS5 syntax
    sql = (
        "SELECT collection, key, snippet(records_fts, 3, '[', ']', '...', 12) AS snippet "
        "FROM records_fts WHERE records_fts MATCH ?"
    )
    params: list = [query]
    if collection is not None and collection.strip():
        sql += " AND collection = ?"
        params.append(_collection(collection))
    sql += " ORDER BY rank LIMIT ?"
    params.append(_limit(limit, 10))
    with _db(context) as con:
        try:
            rows = con.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            translated = _translate(exc)
            if translated is not exc:
                raise translated from None
            raise ToolError("That search could not be run; try plain words.") from None
    return {"hits": [{"collection": c, "key": k, "snippet": s} for c, k, s in rows], "count": len(rows)}


@tool(destructive=True)
def store_delete(context, collection: str, key: str):
    """Permanently delete one record. Use it only when the employee asks to forget something or the record is clearly obsolete. It cannot be undone.

    Args:
        collection: Collection of the record.
        key: Key of the record.
    """
    collection, key = _collection(collection), _key(key)
    with _db(context, write=True) as con:
        with _transaction(con):
            cur = con.execute("DELETE FROM records WHERE collection = ? AND key = ?", (collection, key))
    if cur.rowcount == 0:
        raise _missing(collection, key)
    return {"collection": collection, "key": key, "status": "deleted"}


@tool(destructive=True)
def store_delete_collection(context, collection: str):
    """Permanently delete a whole collection with every record in it, and say how many records were removed. It cannot be undone; ask the employee first unless they clearly requested it.

    Args:
        collection: Name of the collection to delete.
    """
    collection = _collection(collection)
    with _db(context, write=True) as con:
        with _transaction(con):
            cur = con.execute("DELETE FROM records WHERE collection = ?", (collection,))
    return {"collection": collection, "removed": cur.rowcount}


# --- forgetting a deleted employee ------------------------------------------------------------


@forget_user
def forget(context, user_id: str) -> None:
    """Remove the deleted employee's whole folder (idempotent: no folder is fine)."""
    folder = _user_dir(user_id)
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        pass
