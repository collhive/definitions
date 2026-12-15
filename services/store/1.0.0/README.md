# Store: remember information

A schemaless notebook for the assistant, on SQLite. It lets the assistant **remember facts and agreements between conversations**: save a record, change a field, find it again by its words, list the open follow-ups, forget it.

- **Records** live in named **collections** (`customers`, `follow-ups`, `decisions`) under a **key** (`acme-corp`, `2026-03-14-call`). A value is any JSON, ideally an object so that its fields can be filtered and updated. Records can carry up to 20 short tags.
- **Tools:** `store_save`, `store_update` (merge fields into an object), `store_get`, `store_list` (newest first, paged by a cursor; filter by key prefix, tags, `where` on fields of the value, `updated_after`), `store_collections`, `store_search` (full text, FTS5), `store_delete`, `store_delete_collection`.
- **Parameters are text.** CollHive's Python runtime describes scalar parameters only, so `value`, `fields` and `where` are JSON given as text, and `tags` is a comma separated list. A `value` that is not JSON (a plain sentence) is stored as a string.
- **Filters:** `where` is an object such as `{"status": "open", "amount": {">": 100}}`; plain values mean equals, the operators are `=`, `!=`, `<`, `<=`, `>`, `>=`, and a field may be a dotted path (`address.city`). Numbers compare with numbers and text with text (`150` does not match `"150"`). Field names are validated and, like the compared values, passed to SQLite as bound parameters.
- **Needs a CollHive with service context API 2** (the persistent data folder and the `forget_user` hook); older versions list it as needing an update.
- **No package, no network, no sign-in** (`auth_type: none`): the service uses only Python's standard library.

## What it is not

- **Not for secrets.** Do not store passwords, API keys or card numbers. The data is plain SQLite.
- **Not a backup target.** The data lives on the disk of the runner host that runs the service, in the service's data folder. CollHive does not back it up, and encryption at rest is that disk's job.
- **Not shared.** One employee's records are never visible to another.

## How the data is kept

- **One database file per employee:** `<data folder>/users/<employee id>/store.db`. The employee id is checked against a strict pattern (letters, digits, `_`, `-`) before it becomes part of a path, and one function builds every path. Employees are kept apart by the service's code, not by CollHive.
- The file uses WAL mode, a 10 second busy timeout and foreign keys; the schema is versioned (`schema_version`) and created on first use. A full-text index follows every write. Search also matches the names of a value's fields ("status" finds records that have a status field).
- **Per-employee caps are a guard, not a quota:** 10,000 records, 64 KiB of JSON per record and 20 tags per record stop a runaway loop. A call that breaks a cap fails with a message the assistant can act on. They do not reserve any space for an employee.
- **When the folder is full.** The service asks for 512 MB (`storage.size_mb`) by default, and that size is **shared by all the employees of the service**. CollHive measures the whole folder, and above the limit it turns it read-only: from then on every employee's writes stop until an administrator raises the size or deletes data. Reads keep working, and every write tool answers that the store is full and an administrator must raise its size or delete data.
- **Deleting an employee** runs the service's `forget_user` hook, which removes that employee's whole folder (running it twice is harmless). The hook is not a tool; the assistant cannot call it.

## Approvals

- The read-only tools (`store_get`, `store_list`, `store_collections`, `store_search`) never ask, unless an administrator sets them to Ask on the service's page.
- `store_save` and `store_update` are writes: with the default workspace setting the employee is asked first, until they choose "Approve and don't ask again". An administrator can instead set them to "Don't ask" on the service's page.
- `store_delete` and `store_delete_collection` are marked destructive, and are treated with more caution than ordinary writes.

## Example skill

> Before answering a question about a customer, project or agreement, call `store_search` with the name. When the employee tells you a fact or you agree something with them (a price, a date, a follow-up), save it with `store_save` in a collection named for the kind of thing (`customers`, `follow-ups`), under a short key, as a JSON object with a `status` field where it makes sense. To change one field later use `store_update`. Never store secrets.
