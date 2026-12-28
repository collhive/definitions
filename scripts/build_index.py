#!/usr/bin/env python3
"""Generate ``index.json`` for this repository (PyYAML, pinned in requirements.txt).

Walks ``workspaces/<id>/<version>/`` and ``services/<id>/<version>/``. For each version folder it
checks, minimally, that ``definition.yaml`` agrees with where it sits (``kind`` matches the top
folder, ``id`` the id folder, ``version`` the version folder), lists the folder's files with their
sha256 and size, and writes ``index.json`` deterministically (sorted keys, no timestamps), so the
same tree always gives the same bytes. CI fails when the committed ``index.json`` differs.

``catalog.yml`` at the root holds the category list and which definitions are in which (1 to 3
each); the index carries both (``categories`` at the top and on every definition). It is validated
here: see ``load_catalog``.

Needs PyYAML (``pip install -r requirements.txt``) so that a definition is read exactly as
CollHive reads it. Usage: ``python scripts/build_index.py [--check] [--root DIR]``
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
from pathlib import Path

import yaml

INDEX_SCHEMA = 1
# The rules CollHive applies to an index and to the files of a definition.
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._~+@=-]+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
YAML_FILE, README_FILE = "definition.yaml", "README.md"
MAX_YAML_BYTES = MAX_README_BYTES = 128 * 1024
MAX_ENTRY_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 400 * 1024
MAX_FILES = 8
# Helper files: small UTF-8 text files a definition ships under ``helpers/`` of its version folder.
# Mirrored from CollHive, except in two deliberate places (marked "stricter" below), and checked
# against it by the tests (backend/constants.py: HELPER_FILES_MAX_COUNT, HELPER_FILE_MAX_BYTES,
# HELPER_FILES_MAX_TOTAL_BYTES, HELPER_FILES_MAX_WIRE_BYTES, HELPER_PATH_MAX_LENGTH,
# HELPER_PATH_MAX_SEGMENTS, DEFINITION_HELPERS_DIR, WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA,
# SERVICE_HELPERS_MIN_CONTEXT_API, SERVICE_SOURCE_FILE_*; the path rules are
# backend/environments/helper_files.py, the index file name is IndexFile/FileName in
# backend/schemas/definition_sources.py, the archive rules backend/definitions/package.py).
HELPERS_DIR = "helpers"
HELPER_MAX_COUNT = 32
HELPER_MAX_BYTES = 256 * 1024
HELPER_MAX_TOTAL_BYTES = 1024 * 1024
HELPER_MAX_WIRE_BYTES = 3 * 1024 * 1024
HELPER_PATH_MAX_LENGTH = 200
HELPER_PATH_MAX_SEGMENTS = 4
WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA = 3
SERVICE_HELPERS_MIN_CONTEXT_API = 6
HELPER_SEGMENT_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*")
_HELPER_NAME = HELPER_SEGMENT_RE.pattern
HELPER_INDEX_NAME_RE = re.compile(rf"^{HELPERS_DIR}/{_HELPER_NAME}(?:/{_HELPER_NAME}){{0,3}}$")
HELPER_INDEX_NAME_MAX = HELPER_PATH_MAX_LENGTH + len(HELPERS_DIR) + 1
SERVICE_SOURCE_FILES = {"node": "service.mjs"}  # any other runtime: service.py
DEFAULT_SERVICE_SOURCE_FILE = "service.py"
KINDS = {"workspaces": "workspace", "services": "service"}
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
CATALOG_FILE = "catalog.yml"
MIN_CATEGORIES, MAX_CATEGORIES = 1, 3
MAX_LABEL_LENGTH = 60


class IndexError_(Exception):
    pass


class _Loader(yaml.SafeLoader):
    """``safe_load`` as CollHive reads a definition: a key written twice is refused, and a
    date-looking value stays text."""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            if key in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f"a key appears twice ({key!r})", key_node.start_mark
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


_Loader.yaml_implicit_resolvers = {
    key: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def load_definition(path: Path, where: str) -> dict:
    try:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        problem = getattr(exc, "problem", None) or type(exc).__name__
        raise IndexError_(f"{where}/definition.yaml: not valid YAML ({problem})") from exc
    if not isinstance(document, dict):
        raise IndexError_(f"{where}/definition.yaml: not a mapping")
    return document


def load_catalog(root: Path) -> tuple[list[dict], dict[str, list[str]]]:
    """Read ``catalog.yml``: ``(categories, {"<kind>/<id>": [category ids]})``. Shape and category
    rules are checked here; whether the definitions exist is checked by ``build``."""
    path = root / CATALOG_FILE
    if not path.is_file():
        raise IndexError_(f"{CATALOG_FILE}: the file is missing")
    try:
        document = yaml.load(path.read_text(encoding="utf-8"), Loader=_Loader)  # noqa: S506
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        problem = getattr(exc, "problem", None) or type(exc).__name__
        raise IndexError_(f"{CATALOG_FILE}: not valid YAML ({problem})") from exc
    if not isinstance(document, dict):
        raise IndexError_(f"{CATALOG_FILE}: not a mapping")
    unknown = sorted(str(k) for k in set(document) - {"categories", "definitions"})
    if unknown:
        raise IndexError_(f"{CATALOG_FILE}: unknown field {unknown[0]!r}; only categories and definitions")
    raw_categories, raw_definitions = document.get("categories"), document.get("definitions")
    if not isinstance(raw_categories, list) or not raw_categories:
        raise IndexError_(f"{CATALOG_FILE}: categories must be a non-empty list of id and label")
    if not isinstance(raw_definitions, dict):
        raise IndexError_(f"{CATALOG_FILE}: definitions must be a mapping of <kind>/<id> to a list of category ids")
    categories: list[dict] = []
    seen_ids: set[str] = set()
    seen_labels: dict[str, str] = {}
    for position, item in enumerate(raw_categories, 1):
        if (
            not isinstance(item, dict)
            or set(item) != {"id", "label"}
            or not isinstance(item["id"], str)
            or not ID_RE.match(item["id"])
            or not isinstance(item["label"], str)
            or not item["label"].strip()
            or len(item["label"].strip()) > MAX_LABEL_LENGTH
        ):
            raise IndexError_(
                f"{CATALOG_FILE}: category {position} must be an id (lower-case letters, digits, "
                f"hyphens) and a label of 1 to {MAX_LABEL_LENGTH} characters, nothing else"
            )
        cid, label = item["id"], item["label"].strip()
        if cid in seen_ids:
            raise IndexError_(f"{CATALOG_FILE}: the category id {cid!r} is defined twice")
        if label.casefold() in seen_labels:
            raise IndexError_(
                f"{CATALOG_FILE}: the label {label!r} is used by both {seen_labels[label.casefold()]!r} "
                f"and {cid!r}"
            )
        seen_ids.add(cid)
        seen_labels[label.casefold()] = cid
        categories.append({"id": cid, "label": label})
    assigned: dict[str, list[str]] = {}
    for key, ids in raw_definitions.items():
        if not isinstance(key, str) or "/" not in key:
            raise IndexError_(f"{CATALOG_FILE}: {key!r} must be written <kind>/<id>, e.g. service/fetch-page")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise IndexError_(f"{CATALOG_FILE}: {key} must be a list of category ids")
        if not MIN_CATEGORIES <= len(ids) <= MAX_CATEGORIES:
            raise IndexError_(
                f"{CATALOG_FILE}: {key} has {len(ids)} categories; a definition has "
                f"{MIN_CATEGORIES} to {MAX_CATEGORIES}"
            )
        if len(set(ids)) != len(ids):
            raise IndexError_(f"{CATALOG_FILE}: {key} lists a category twice")
        for cid in ids:
            if cid not in seen_ids:
                raise IndexError_(f"{CATALOG_FILE}: {key} uses the category {cid!r}, which is not defined")
        assigned[key] = ids
    for category in categories:
        if not any(category["id"] in ids for ids in assigned.values()):
            raise IndexError_(
                f"{CATALOG_FILE}: the category {category['id']!r} has no definition; remove it, or "
                f"add it with the first definition that needs it"
            )
    return categories, assigned


def semver_key(version: str):
    major, minor, patch, pre, _ = SEMVER.match(version).groups()
    pre_key = (1, ()) if pre is None else (0, tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre[1:].split(".")))
    return (int(major), int(minor), int(patch), pre_key)


def build(root: Path) -> dict:
    definitions: dict[tuple[str, str], dict] = {}
    for top, kind in KINDS.items():
        base = root / top
        if not base.is_dir():
            continue
        for id_dir in sorted(p for p in base.iterdir() if p.is_dir()):
            if not ID_RE.match(id_dir.name):
                raise IndexError_(f"{id_dir}: the folder name is not a definition id")
            for version_dir in sorted(p for p in id_dir.iterdir() if p.is_dir()):
                entry = definitions.setdefault(
                    (kind, id_dir.name),
                    {"id": id_dir.name, "kind": kind, "name": "", "summary": "", "versions": []},
                )
                entry_version = version_entry(root, version_dir, kind, id_dir.name)
                entry["versions"].append(entry_version[0])
                if semver_key(entry_version[0]["version"]) >= max(
                    semver_key(v["version"]) for v in entry["versions"]
                ):
                    entry["name"], entry["summary"] = entry_version[1], entry_version[2]
    for entry in definitions.values():
        entry["versions"].sort(key=lambda v: semver_key(v["version"]))
    categories, assigned = load_catalog(root)
    keys = {f"{kind}/{id_}" for kind, id_ in definitions}
    for key in sorted(keys - set(assigned)):
        raise IndexError_(f"{key} is not in {CATALOG_FILE}; list it there with 1 to {MAX_CATEGORIES} categories")
    for key in sorted(set(assigned) - keys):
        raise IndexError_(f"{CATALOG_FILE}: {key} is listed but no such definition exists")
    for (kind, id_), entry in definitions.items():
        entry["categories"] = assigned[f"{kind}/{id_}"]
    return {
        "index_schema": INDEX_SCHEMA,
        "categories": categories,
        "definitions": [definitions[k] for k in sorted(definitions)],
    }


def _helper_error(where: str, path: str, reason: str) -> IndexError_:
    shown = path if len(path) <= 80 else path[:79] + "…"
    return IndexError_(f"{where}/{HELPERS_DIR}/{shown}: {reason}")


def check_helper_path(where: str, path: str, reserved: set[str]) -> None:
    """One helper's path (relative to ``helpers/``) by CollHive's rules: relative, ``/``-separated,
    at most 4 names of ``[A-Za-z0-9._-]`` none starting with ``.``, at most 200 characters, and
    never a definition file name or the service's entry file at the top."""
    if not path or len(path) > HELPER_PATH_MAX_LENGTH:
        raise _helper_error(where, path, f"the path must be 1 to {HELPER_PATH_MAX_LENGTH} characters")
    segments = path.split("/")
    if len(segments) > HELPER_PATH_MAX_SEGMENTS:
        raise _helper_error(
            where, path, f"the path has more than {HELPER_PATH_MAX_SEGMENTS} folders and file name"
        )
    for segment in segments:
        if segment.startswith("."):
            raise _helper_error(where, path, "a name in the path starts with '.' (no hidden files)")
        if not HELPER_SEGMENT_RE.fullmatch(segment):
            raise _helper_error(
                where, path, "names use only letters, digits, '.', '_' and '-' ('/' separates folders)"
            )
    # Stricter than CollHive in two places, on purpose: CollHive reserves definition.yaml and
    # README.md only as a whole path, here they are reserved as a first folder too (a helper
    # `README.md/x` would sit under a name the version folder uses), and a service that declares
    # no requires.context_api is refused (CollHive lets an absent one through; a published
    # definition should always say which API it was written for).
    if segments[0].lower() in reserved or (len(segments) == 1 and path.lower() in reserved):
        raise _helper_error(where, path, "that name belongs to the definition or the service's own code")


def read_helper_files(folder: Path, where: str) -> dict[str, bytes]:
    """The bytes of every file under ``folder/helpers``, by path relative to it. A symlink, a
    special file or a path CollHive would refuse stops the build, naming the file."""
    root = folder / HELPERS_DIR
    found: dict[str, bytes] = {}
    for current, dirs, names in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in list(dirs):
            if (current_path / name).is_symlink():
                rel = (current_path / name).relative_to(root).as_posix()
                raise _helper_error(where, rel, "a symlink; only plain files are allowed")
        dirs.sort()
        for name in sorted(names):
            path = current_path / name
            rel = path.relative_to(root).as_posix()
            if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
                raise _helper_error(where, rel, "not a regular file (a symlink or special file)")
            found[rel] = path.read_bytes()
    return found


def check_helpers(
    where: str, document: dict, kind: str, requires: dict, entry: str | None, found: dict[str, bytes]
) -> list[dict]:
    """The helper files of one version folder, checked as CollHive checks a definition archive:
    the files under ``helpers/`` and the ``helpers`` list in ``definition.yaml`` must agree (path,
    sha256, size), every path, size and total within the limits, text only, the format version
    new enough. Returns the index entries (``helpers/<path>``), sorted by path."""
    listed = document.get("helpers")
    if listed is None:
        listed = []
    if not isinstance(listed, list) or not all(isinstance(h, dict) for h in listed):
        raise IndexError_(f"{where}/definition.yaml: helpers must be a list of path, sha256 and size")
    if not found and not listed:
        return []
    if kind == "workspace":
        declared = requires.get("definition_schema")
        if declared is None or declared < WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA:
            raise IndexError_(
                f"{where}/definition.yaml: requires.definition_schema must be "
                f"{WORKSPACE_HELPERS_MIN_DEFINITION_SCHEMA} or more for a workspace with helper "
                f"files (it declares {declared})"
            )
    else:
        if document.get("runtime") == "stdio_mcp":
            raise IndexError_(f"{where}: a stdio_mcp service has no helper files")
        declared = requires.get("context_api")
        if declared is None or declared < SERVICE_HELPERS_MIN_CONTEXT_API:
            raise IndexError_(
                f"{where}/definition.yaml: requires.context_api must be "
                f"{SERVICE_HELPERS_MIN_CONTEXT_API} or more for a service with helper files "
                f"(it declares {declared})"
            )
    if len(found) > HELPER_MAX_COUNT or len(listed) > HELPER_MAX_COUNT:
        raise IndexError_(
            f"{where}: at most {HELPER_MAX_COUNT} helper files are allowed "
            f"({max(len(found), len(listed))} given)"
        )
    reserved = {YAML_FILE.lower(), README_FILE.lower()}
    if kind == "service":
        reserved.add(str(entry).lower())
        reserved.add(SERVICE_SOURCE_FILES.get(document.get("runtime"), DEFAULT_SERVICE_SOURCE_FILE))
    folded: dict[str, str] = {}
    for path in sorted(found):
        check_helper_path(where, path, reserved)
        if path.lower() in folded:
            raise _helper_error(
                where, path, f"the path is already used by {folded[path.lower()]!r} (compared ignoring case)"
            )
        folded[path.lower()] = path
    folders = {"/".join(p.split("/")[:i]) for p in folded for i in range(1, len(p.split("/")))}
    for low, path in folded.items():
        if low in folders:
            raise _helper_error(where, path, "the path is also a folder of another helper file")
    total = 0
    for path in sorted(found):
        data = found[path]
        if b"\x00" in data:
            raise _helper_error(where, path, "only text is allowed: the file has a NUL byte (binary)")
        try:
            data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _helper_error(where, path, "only UTF-8 text is allowed: the file is not UTF-8") from exc
        if len(data) > HELPER_MAX_BYTES:
            raise _helper_error(
                where, path, f"the file is {len(data)} bytes; at most {HELPER_MAX_BYTES // 1024} KiB"
            )
        total += len(data)
    if total > HELPER_MAX_TOTAL_BYTES:
        raise IndexError_(
            f"{where}: the helper files hold {total} bytes in all; at most {HELPER_MAX_TOTAL_BYTES // 1024} KiB"
        )
    # The list in definition.yaml pins exactly these files.
    by_path: dict[str, dict] = {}
    for item in listed:
        path = item.get("path")
        if not isinstance(path, str) or path in by_path:
            raise IndexError_(f"{where}/definition.yaml: helpers lists {path!r} twice or without a path")
        by_path[path] = item
        executable = item.get("executable", False)
        if not isinstance(executable, bool):
            raise _helper_error(where, path, "executable must be true or false")
    for path in sorted(found):
        item = by_path.get(path)
        if item is None:
            raise _helper_error(where, path, "not listed in helpers of definition.yaml")
        data = found[path]
        if item.get("size") != len(data) or item.get("sha256") != hashlib.sha256(data).hexdigest():
            raise _helper_error(
                where, path, "is not the size and sha256 listed for it in helpers of definition.yaml"
            )
    for path in sorted(set(by_path) - set(found)):
        raise _helper_error(where, path, "listed in helpers of definition.yaml but missing")
    # What CollHive's wire_bytes measures (backend/environments/helper_files.py): the list sorted
    # by path as {path, content, executable} objects, JSON, compact, not ASCII-escaped.
    wire_size = len(
        json.dumps(
            [
                {
                    "path": path,
                    "content": found[path].decode("utf-8"),
                    "executable": by_path[path].get("executable", False),
                }
                for path in sorted(found)
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    )
    if wire_size > HELPER_MAX_WIRE_BYTES:
        raise IndexError_(
            f"{where}: the helper files take {wire_size} bytes once escaped for the sandbox runner; "
            f"at most {HELPER_MAX_WIRE_BYTES // 1024} KiB"
        )
    return [
        {"path": f"{HELPERS_DIR}/{path}", "sha256": hashlib.sha256(found[path]).hexdigest(), "size": len(found[path])}
        for path in sorted(found)
    ]


def version_entry(root: Path, folder: Path, kind: str, definition_id: str):
    where = folder.relative_to(root).as_posix()
    yaml_path = folder / YAML_FILE
    if not yaml_path.is_file():
        raise IndexError_(f"{where}: definition.yaml is missing")
    if not SEMVER.match(folder.name):
        raise IndexError_(f"{where}: the folder name is not a semantic version")
    document = load_definition(yaml_path, where)
    for field, expected in (("kind", kind), ("id", definition_id), ("version", folder.name)):
        if str(document.get(field)) != expected:
            raise IndexError_(
                f"{where}/definition.yaml: {field} is {document.get(field)!r}, the folder says "
                f"{expected!r}"
            )
    name = document.get("name")
    if not isinstance(name, str) or not name:
        raise IndexError_(f"{where}/definition.yaml: name is missing")
    requires = document.get("requires")
    if not isinstance(requires, dict) or not isinstance(requires.get("definition_schema"), int):
        raise IndexError_(f"{where}/definition.yaml: requires.definition_schema is missing")
    requires = {k: v for k, v in requires.items() if isinstance(v, int) and not isinstance(v, bool)}

    allowed = [YAML_FILE, README_FILE]
    if kind == "service":
        entry = document.get("entry")
        if not isinstance(entry, str) or not FILE_NAME_RE.match(entry) or entry in allowed:
            raise IndexError_(f"{where}/definition.yaml: entry is not a plain file name")
        allowed.append(entry)
    present = {p.name: p for p in folder.iterdir()}
    has_helpers = HELPERS_DIR in present
    if has_helpers and (present[HELPERS_DIR].is_symlink() or not present[HELPERS_DIR].is_dir()):
        raise IndexError_(
            f"{where}/{HELPERS_DIR}: must be a plain folder of helper files (not a symlink or file)"
        )
    for stray in sorted(set(present) - set(allowed) - {HELPERS_DIR}):
        raise IndexError_(
            f"{where}/{stray}: not part of a definition; only {', '.join(allowed)} (and a {HELPERS_DIR}/ folder of helper files) may be here"
        )
    if kind == "service" and allowed[-1] not in present:
        raise IndexError_(f"{where}: the entry file {allowed[-1]} is missing")
    files = []
    for file_name in allowed:
        path = present.get(file_name)
        if path is None:
            continue
        if path.is_symlink() or not stat.S_ISREG(path.lstat().st_mode):
            raise IndexError_(f"{where}/{file_name}: not a regular file (a symlink or special file)")
        data = path.read_bytes()
        files.append(
            {"path": file_name, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        )
    helper_entries = check_helpers(
        where,
        document,
        kind,
        requires,
        allowed[-1] if kind == "service" else None,
        read_helper_files(folder, where) if has_helpers else {},
    )
    files.extend(helper_entries)
    version = {"version": folder.name, "requires": requires, "path": where, "files": files}
    return version, name, str(document.get("description", "") or "").strip()


def validate_index(index: dict) -> None:
    """The rules CollHive applies when it reads index.json: a version path of safe segments, bare
    file names (or ``helpers/<path>``), a lower-case sha256, bounded sizes and counts."""
    if index.get("index_schema") != INDEX_SCHEMA:
        raise IndexError_("index_schema must be 1")
    for definition in index.get("definitions", []):
        for version in definition.get("versions", []):
            label = f"{definition.get('id')} {version.get('version')}"
            path = version.get("path", "")
            segments = path.split("/")
            if not path or not all(PATH_SEGMENT_RE.match(x) and x not in (".", "..") for x in segments):
                raise IndexError_(f"{label}: the version path {path!r} is not allowed")
            files = version.get("files", [])
            if not files or len(files) > MAX_FILES + HELPER_MAX_COUNT:
                raise IndexError_(f"{label}: a version lists 1 to {MAX_FILES + HELPER_MAX_COUNT} files")
            names = [f.get("path") for f in files]
            if len(set(names)) != len(names) or YAML_FILE not in names:
                raise IndexError_(f"{label}: files repeat or definition.yaml is not listed")
            total = 0
            for f in files:
                name, size = f.get("path", ""), f.get("size", -1)
                is_helper = isinstance(name, str) and name.startswith(f"{HELPERS_DIR}/")
                if not isinstance(name, str) or not (
                    (HELPER_INDEX_NAME_RE.match(name) and len(name) <= HELPER_INDEX_NAME_MAX)
                    if is_helper
                    else FILE_NAME_RE.match(name)
                ):
                    raise IndexError_(f"{label}: the file name {name!r} is not allowed")
                if not SHA256_RE.match(str(f.get("sha256", ""))):
                    raise IndexError_(f"{label}: {name} has a bad sha256")
                cap = HELPER_MAX_BYTES if is_helper else {YAML_FILE: MAX_YAML_BYTES, README_FILE: MAX_README_BYTES}.get(name, MAX_ENTRY_BYTES)
                if not isinstance(size, int) or size < 0 or size > cap:
                    raise IndexError_(f"{label}: {name} has a size that is not allowed")
                total += size
            if total > MAX_TOTAL_BYTES + HELPER_MAX_TOTAL_BYTES:
                raise IndexError_(f"{label}: the files are larger than a definition may be")


def render(index: dict) -> str:
    return json.dumps(index, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--check", action="store_true", help="fail if index.json is stale")
    args = parser.parse_args(argv)
    try:
        index = build(args.root)
        validate_index(index)
        text = render(index)
    except IndexError_ as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    target = args.root / "index.json"
    if args.check:
        try:
            validate_index(json.loads(target.read_text(encoding="utf-8")))
        except (OSError, ValueError, IndexError_) as exc:
            print(f"error: the committed index.json is not valid ({exc})", file=sys.stderr)
            return 1
        if not target.is_file() or target.read_text(encoding="utf-8") != text:
            print("error: index.json is stale; run python scripts/build_index.py", file=sys.stderr)
            return 1
        return 0
    target.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
