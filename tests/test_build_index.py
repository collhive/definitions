import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

SPEC = importlib.util.spec_from_file_location(
    "build_index", Path(__file__).resolve().parent.parent / "scripts" / "build_index.py"
)
build_index = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build_index)

YAML = """kind: {kind}
id: {id}
name: Example thing
description: Does a thing for
  the people who ask.
version: {version}
requires:
  definition_schema: 1
  context_api: 1
runtime: python
entry: {entry}
"""


def register(root: Path, key: str, ids=("misc",)):
    """Put a definition in ``root/catalog.yml`` (creating it with a ``misc`` category)."""
    path = root / "catalog.yml"
    catalog = yaml.safe_load(path.read_text()) if path.exists() else {"categories": [], "definitions": {}}
    for cid in ids:
        if cid not in [c["id"] for c in catalog["categories"]]:
            catalog["categories"].append({"id": cid, "label": cid.title()})
    catalog["definitions"][key] = list(ids)
    path.write_text(yaml.safe_dump(catalog))


def write_catalog(root: Path, text: str):
    (root / "catalog.yml").write_text(text)


def make(root: Path, top: str, id_: str, version: str, **fields):
    register(root, f"{top[:-1]}/{id_}")
    folder = root / top / id_ / version
    folder.mkdir(parents=True)
    values = {"kind": top[:-1], "id": id_, "version": version, "entry": "service.py", **fields}
    (folder / "definition.yaml").write_text(YAML.format(**values))
    if top == "services" and values["entry"] == "service.py":
        (folder / "service.py").write_text("print(1)\n")
    return folder


def test_builds_the_index_with_hashes_sizes_and_paths(tmp_path):
    folder = make(tmp_path, "services", "demo", "1.0.0")
    index = build_index.build(tmp_path)
    assert index["index_schema"] == 1
    (entry,) = index["definitions"]
    assert (entry["id"], entry["kind"], entry["name"]) == ("demo", "service", "Example thing")
    assert entry["summary"] == "Does a thing for the people who ask."
    (version,) = entry["versions"]
    assert version["path"] == "services/demo/1.0.0"
    assert version["requires"] == {"definition_schema": 1, "context_api": 1}
    assert [f["path"] for f in version["files"]] == ["definition.yaml", "service.py"]
    data = (folder / "service.py").read_bytes()
    assert version["files"][1] == {
        "path": "service.py",
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
    }


def test_output_is_deterministic_and_versions_sorted(tmp_path):
    for v in ("1.10.0", "1.2.0", "1.2.0-rc.1"):
        make(tmp_path, "services", "demo", v)
    make(tmp_path, "workspaces", "alpha", "1.0.0")
    first = build_index.render(build_index.build(tmp_path))
    assert first == build_index.render(build_index.build(tmp_path))
    index = json.loads(first)
    assert [(d["kind"], d["id"]) for d in index["definitions"]] == [
        ("service", "demo"),
        ("workspace", "alpha"),
    ]
    assert [v["version"] for v in index["definitions"][0]["versions"]] == [
        "1.2.0-rc.1",
        "1.2.0",
        "1.10.0",
    ]


@pytest.mark.parametrize(
    "fields,message",
    [({"id": "other"}, "id is"), ({"kind": "workspace"}, "kind is"), ({"version": "2.0.0"}, "version is")],
)
def test_mismatch_with_the_folder_is_refused(tmp_path, fields, message):
    folder = tmp_path / "services" / "demo" / "1.0.0"
    folder.mkdir(parents=True)
    values = {"kind": "service", "id": "demo", "version": "1.0.0", "entry": "service.py", **fields}
    (folder / "definition.yaml").write_text(YAML.format(**values))
    with pytest.raises(build_index.IndexError_, match=message):
        build_index.build(tmp_path)


def test_missing_yaml_and_bad_folder_names_are_refused(tmp_path):
    (tmp_path / "services" / "demo" / "1.0.0").mkdir(parents=True)
    with pytest.raises(build_index.IndexError_, match="missing"):
        build_index.build(tmp_path)
    make(tmp_path, "services", "Bad_ID", "1.0.0")
    with pytest.raises(build_index.IndexError_):
        build_index.build(tmp_path)


def test_check_mode_detects_a_stale_index(tmp_path):
    make(tmp_path, "services", "demo", "1.0.0")
    assert build_index.main(["--root", str(tmp_path), "--check"]) == 1  # no index yet
    assert build_index.main(["--root", str(tmp_path)]) == 0
    assert build_index.main(["--root", str(tmp_path), "--check"]) == 0
    (tmp_path / "services" / "demo" / "1.0.0" / "service.py").write_text("print(2)\n")
    assert build_index.main(["--root", str(tmp_path), "--check"]) == 1


def test_the_committed_index_matches_the_tree():
    root = Path(__file__).resolve().parent.parent
    assert build_index.main(["--root", str(root), "--check"]) == 0


def test_a_stray_file_fails_the_build_naming_it(tmp_path):
    folder = make(tmp_path, "services", "demo", "1.0.0")
    (folder / ".DS_Store").write_bytes(b"x")
    with pytest.raises(build_index.IndexError_, match=r"\.DS_Store"):
        build_index.build(tmp_path)


def test_only_the_definition_the_readme_and_the_named_entry_are_listed(tmp_path):
    folder = make(tmp_path, "services", "demo", "1.0.0", entry="service.py")
    (folder / "README.md").write_text("# demo\n")
    names = [f["path"] for f in build_index.build(tmp_path)["definitions"][0]["versions"][0]["files"]]
    assert names == ["definition.yaml", "README.md", "service.py"]


def test_a_directory_in_a_version_folder_is_refused(tmp_path):
    folder = make(tmp_path, "services", "demo", "1.0.0")
    (folder / "tests").mkdir()
    with pytest.raises(build_index.IndexError_, match="tests"):
        build_index.build(tmp_path)


def test_a_service_needs_its_entry_file(tmp_path):
    folder = make(tmp_path, "services", "demo", "1.0.0")
    (folder / "service.py").unlink()
    with pytest.raises(build_index.IndexError_, match="service.py"):
        build_index.build(tmp_path)


def test_the_entry_must_be_a_plain_file_name(tmp_path):
    folder = make(tmp_path, "services", "demo", "1.0.0", entry="../evil.py")
    with pytest.raises(build_index.IndexError_, match="entry"):
        build_index.build(tmp_path)
    assert folder


def test_validate_index_applies_collhives_rules():
    good = {
        "index_schema": 1,
        "definitions": [
            {
                "id": "demo",
                "kind": "service",
                "name": "n",
                "summary": "",
                "versions": [
                    {
                        "version": "1.0.0",
                        "requires": {"definition_schema": 1},
                        "path": "services/demo/1.0.0",
                        "files": [
                            {"path": "definition.yaml", "sha256": "a" * 64, "size": 10},
                        ],
                    }
                ],
            }
        ],
    }
    build_index.validate_index(good)
    import copy

    for mutate in (
        lambda d: d["definitions"][0]["versions"][0].update(path="../x"),
        lambda d: d["definitions"][0]["versions"][0].update(path="/abs"),
        lambda d: d["definitions"][0]["versions"][0]["files"][0].update(path=".DS_Store"),
        lambda d: d["definitions"][0]["versions"][0]["files"][0].update(sha256="A" * 64),
        lambda d: d["definitions"][0]["versions"][0]["files"][0].update(sha256="abc"),
        lambda d: d["definitions"][0]["versions"][0]["files"][0].update(size=10**7),
        lambda d: d.update(index_schema=2),
    ):
        bad = copy.deepcopy(good)
        mutate(bad)
        with pytest.raises(build_index.IndexError_):
            build_index.validate_index(bad)


def test_check_mode_validates_the_committed_index(tmp_path):
    make(tmp_path, "services", "demo", "1.0.0")
    assert build_index.main(["--root", str(tmp_path)]) == 0
    index = json.loads((tmp_path / "index.json").read_text())
    index["definitions"][0]["versions"][0]["files"][0]["sha256"] = "Z" * 64
    (tmp_path / "index.json").write_text(json.dumps(index))
    assert build_index.main(["--root", str(tmp_path), "--check"]) == 1


def write_yaml(tmp_path, body):
    register(tmp_path, "service/demo")
    folder = tmp_path / "services" / "demo" / "1.0.0"
    folder.mkdir(parents=True)
    (folder / "definition.yaml").write_text(body)
    (folder / "service.py").write_text("x\n")
    return folder


BASE = "kind: service\nid: demo\nversion: 1.0.0\nentry: service.py\nrequires:\n  definition_schema: 1\n"


def test_a_doubled_quote_is_read_as_yaml_reads_it(tmp_path):
    write_yaml(tmp_path, BASE + "name: 'Bob''s tool: v2'\n")
    assert build_index.build(tmp_path)["definitions"][0]["name"] == "Bob's tool: v2"


def test_a_folded_block_scalar_is_the_text_not_the_indicator(tmp_path):
    write_yaml(tmp_path, BASE + "name: n\ndescription: >-\n  Reads files\n  as you.\n")
    assert build_index.build(tmp_path)["definitions"][0]["summary"] == "Reads files as you."


def test_a_comment_after_a_value_is_ignored(tmp_path):
    write_yaml(
        tmp_path,
        "kind: service\nid: demo\nversion: 1.0.0 # first\nname: n\nentry: service.py\n"
        "requires:\n  definition_schema: 1 # the format\n  context_api: 1\n",
    )
    version = build_index.build(tmp_path)["definitions"][0]["versions"][0]
    assert version["requires"] == {"definition_schema": 1, "context_api": 1}


def test_a_duplicate_key_is_refused(tmp_path):
    write_yaml(tmp_path, BASE + "name: a\nname: b\n")
    with pytest.raises(build_index.IndexError_, match="twice"):
        build_index.build(tmp_path)


def test_invalid_yaml_is_a_clear_message_not_a_traceback(tmp_path):
    write_yaml(tmp_path, "kind: [unclosed\n")
    with pytest.raises(build_index.IndexError_, match="definition.yaml"):
        build_index.build(tmp_path)


# --- catalog.yml: categories ---


def two_definitions(tmp_path):
    make(tmp_path, "services", "demo", "1.0.0")
    make(tmp_path, "workspaces", "alpha", "1.0.0")
    write_catalog(
        tmp_path,
        "categories:\n  - {id: files, label: Files & storage}\n  - {id: web, label: Web}\n"
        "definitions:\n  service/demo: [web, files]\n  workspace/alpha: [files]\n",
    )


def test_the_index_carries_the_categories_in_catalog_order(tmp_path):
    two_definitions(tmp_path)
    index = build_index.build(tmp_path)
    assert index["index_schema"] == 1
    assert index["categories"] == [
        {"id": "files", "label": "Files & storage"},
        {"id": "web", "label": "Web"},
    ]
    by_id = {d["id"]: d for d in index["definitions"]}
    assert by_id["demo"]["categories"] == ["web", "files"]
    assert by_id["alpha"]["categories"] == ["files"]
    build_index.validate_index(index)


def with_catalog(tmp_path, body, match):
    if not (tmp_path / "services" / "demo").exists():
        make(tmp_path, "services", "demo", "1.0.0")
    write_catalog(tmp_path, body)
    with pytest.raises(build_index.IndexError_, match=match):
        build_index.build(tmp_path)


CATS = "categories:\n  - {id: a, label: A}\n  - {id: b, label: B}\n"


def test_a_category_used_but_not_defined_is_refused(tmp_path):
    with_catalog(tmp_path, CATS + "definitions:\n  service/demo: [a, b, nope]\n", "'nope'.*not defined")


def test_a_category_with_no_definition_is_refused(tmp_path):
    with_catalog(tmp_path, CATS + "definitions:\n  service/demo: [a]\n", "'b' has no definition")


def test_a_definition_missing_from_the_catalog_is_refused(tmp_path):
    make(tmp_path, "services", "demo", "1.0.0")
    make(tmp_path, "services", "extra", "1.0.0")
    write_catalog(tmp_path, CATS.split("  - {id: b")[0] + "definitions:\n  service/demo: [a]\n")
    with pytest.raises(build_index.IndexError_, match="service/extra is not in catalog.yml"):
        build_index.build(tmp_path)


def test_a_catalog_entry_for_a_missing_definition_is_refused(tmp_path):
    with_catalog(
        tmp_path,
        CATS + "definitions:\n  service/demo: [a]\n  service/ghost: [b]\n",
        "service/ghost is listed but no such definition",
    )


def test_a_definition_needs_one_to_three_categories(tmp_path):
    four = "categories:\n" + "".join(f"  - {{id: c{i}, label: C{i}}}\n" for i in range(4))
    with_catalog(tmp_path, four + "definitions:\n  service/demo: []\n", "service/demo has 0 categories")
    with_catalog(tmp_path, four + "definitions:\n  service/demo: [c0, c1, c2, c3]\n", "has 4 categories")


def test_a_category_listed_twice_for_one_definition_is_refused(tmp_path):
    with_catalog(tmp_path, CATS + "definitions:\n  service/demo: [a, a, b]\n", "lists a category twice")


def test_duplicate_category_ids_and_labels_are_refused(tmp_path):
    body = "definitions:\n  service/demo: [a]\n"
    with_catalog(tmp_path, "categories:\n  - {id: a, label: A}\n  - {id: a, label: Other}\n" + body, "'a' is defined twice")
    with_catalog(tmp_path, "categories:\n  - {id: a, label: Same}\n  - {id: b, label: same}\n" + body, "label 'same' is used by both")


@pytest.mark.parametrize(
    "body,match",
    [
        ("- just\n- a list\n", "not a mapping"),
        ("categories: [unclosed\n", "not valid YAML"),
        ("categories: x\ndefinitions: {}\n", "categories must be"),
        ("categories: [{id: a, label: A}]\ndefinitions: [x]\n", "definitions must be"),
        ("categories: [{id: A_b, label: A}]\ndefinitions: {service/demo: [A_b]}\n", "category 1 must be"),
        ("categories: [{id: a}]\ndefinitions: {service/demo: [a]}\n", "category 1 must be"),
        ("categories: [{id: a, label: A}]\ndefinitions: {demo: [a]}\n", "<kind>/<id>"),
        ("categories: [{id: a, label: A}]\ndefinitions: {service/demo: a}\n", "must be a list"),
        ("categories: [{id: a, label: A}]\ndefinitions: {service/demo: [a]}\nextra: 1\n", "unknown field"),
        ("categories: [{id: a, label: A}]\ncategories: []\ndefinitions: {}\n", "twice"),
    ],
)
def test_a_malformed_catalog_is_a_clear_message(tmp_path, body, match):
    with_catalog(tmp_path, body, match)


def test_a_missing_catalog_is_refused(tmp_path):
    make(tmp_path, "services", "demo", "1.0.0")
    (tmp_path / "catalog.yml").unlink()
    with pytest.raises(build_index.IndexError_, match="catalog.yml: the file is missing"):
        build_index.build(tmp_path)


def test_check_mode_includes_the_categories(tmp_path):
    two_definitions(tmp_path)
    assert build_index.main(["--root", str(tmp_path)]) == 0
    assert build_index.main(["--root", str(tmp_path), "--check"]) == 0
    catalog = (tmp_path / "catalog.yml").read_text().replace("service/demo: [web, files]", "service/demo: [web]")
    write_catalog(tmp_path, catalog)
    assert build_index.main(["--root", str(tmp_path), "--check"]) == 1
    assert build_index.main(["--root", str(tmp_path)]) == 0
    index = json.loads((tmp_path / "index.json").read_text())
    assert index["definitions"][0]["categories"] == ["web"]


# --- helper files -------------------------------------------------------------------------------

HELPER_YAML = """kind: {kind}
id: demo
name: Helper demo
version: 1.0.0
requires:
  definition_schema: {schema}
{context}{runtime}{entry}{helpers}"""


def make_with_helpers(
    root: Path,
    files: dict[str, bytes | str],
    *,
    kind="service",
    schema=1,
    context_api=6,
    runtime="python",
    listed: dict | None = None,
    executable=(),
    unlisted=(),
):
    """A version folder with *files* under ``helpers/`` and a ``helpers`` list pinning them (what
    ``listed`` overrides, by path, with a replacement entry; ``unlisted``: paths left out)."""
    top = kind + "s"
    register(root, f"{kind}/demo")
    folder = root / top / "demo" / "1.0.0"
    folder.mkdir(parents=True)
    entries = []
    for path, content in files.items():
        data = content.encode() if isinstance(content, str) else content
        target = folder / "helpers" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        if path in unlisted:
            continue
        entry = {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
        if path in executable:
            entry["executable"] = True
        entries.append((listed or {}).get(path, entry))
    helpers = "helpers:\n" + "".join(
        "".join(f"  {'-' if i == 0 else ' '} {k}: {json.dumps(v)}\n" for i, (k, v) in enumerate(e.items()))
        for e in entries
    ) if entries else ""
    text = HELPER_YAML.format(
        kind=kind,
        schema=schema,
        context=f"  context_api: {context_api}\n" if kind == "service" and context_api else "",
        runtime=f"runtime: {runtime}\n" if kind == "service" else "",
        entry="entry: service.py\n" if kind == "service" else "",
        helpers=helpers,
    )
    (folder / "definition.yaml").write_text(text)
    if kind == "service":
        (folder / "service.py").write_text("print(1)\n")
    return folder


def helper_names(index):
    (definition,) = index["definitions"]
    (version,) = definition["versions"]
    return [f["path"] for f in version["files"]]


def test_a_workspace_with_helpers_is_indexed(tmp_path):
    make_with_helpers(tmp_path, {"lib/wrap.sh": "echo hi\n", "config.json": "{}"}, kind="workspace", schema=3, executable=("lib/wrap.sh",))
    (definition,) = build_index.build(tmp_path)["definitions"]
    files = definition["versions"][0]["files"]
    assert [f["path"] for f in files] == ["definition.yaml", "helpers/config.json", "helpers/lib/wrap.sh"]
    assert files[2] == {
        "path": "helpers/lib/wrap.sh",
        "sha256": hashlib.sha256(b"echo hi\n").hexdigest(),
        "size": 8,
    }


def test_a_service_with_helpers_is_indexed(tmp_path):
    make_with_helpers(tmp_path, {"util.py": "X = 1\n"})
    index = build_index.build(tmp_path)
    assert helper_names(index) == ["definition.yaml", "service.py", "helpers/util.py"]
    build_index.validate_index(index)


def test_helpers_are_listed_in_a_deterministic_order(tmp_path):
    names = ["b.txt", "a/z.txt", "a/b.txt", "B2.txt", "_c.txt"]
    make_with_helpers(tmp_path, {n: "x" for n in names})
    first = build_index.render(build_index.build(tmp_path))
    assert first == build_index.render(build_index.build(tmp_path))
    listed = helper_names(json.loads(first))[2:]
    assert listed == sorted(f"helpers/{n}" for n in names)


def test_a_definition_without_helpers_is_unchanged(tmp_path):
    make(tmp_path, "services", "demo", "1.0.0")
    assert helper_names(build_index.build(tmp_path)) == ["definition.yaml", "service.py"]


def refuses(tmp_path, match, **kwargs):
    files = kwargs.pop("files")
    make_with_helpers(tmp_path, files, **kwargs)
    with pytest.raises(build_index.IndexError_, match=match):
        build_index.build(tmp_path)


def test_too_deep_a_path_is_refused(tmp_path):
    refuses(tmp_path, "more than 4 folders", files={"a/b/c/d/e.txt": "x"})


def test_four_segments_are_allowed(tmp_path):
    make_with_helpers(tmp_path, {"a/b/c/d.txt": "x"})
    assert helper_names(build_index.build(tmp_path))[-1] == "helpers/a/b/c/d.txt"


@pytest.mark.parametrize("path", ["bad name.txt", "dir/ü.txt", "a/b$.txt"])
def test_a_bad_segment_is_refused(tmp_path, path):
    refuses(tmp_path, "names use only", files={path: "x"})


@pytest.mark.parametrize("path", [".hidden", "dir/.env"])
def test_a_dot_file_is_refused(tmp_path, path):
    refuses(tmp_path, "starts with '.'", files={path: "x"})


def test_too_long_a_path_is_refused(tmp_path):
    refuses(tmp_path, "1 to 200 characters", files={"a/" * 3 + "n" * 200: "x"})


def test_too_many_files_are_refused(tmp_path):
    refuses(tmp_path, "at most 32", files={f"f{i}.txt": "x" for i in range(33)})


def test_thirty_two_files_are_allowed(tmp_path):
    make_with_helpers(tmp_path, {f"f{i}.txt": "x" for i in range(32)})
    index = build_index.build(tmp_path)
    build_index.validate_index(index)
    assert len(helper_names(index)) == 34


def test_a_file_over_256_kib_is_refused(tmp_path):
    refuses(tmp_path, "at most 256 KiB", files={"big.txt": "x" * (256 * 1024 + 1)})


def test_a_file_of_exactly_256_kib_is_allowed(tmp_path):
    make_with_helpers(tmp_path, {"big.txt": "x" * (256 * 1024)})
    assert helper_names(build_index.build(tmp_path))[-1] == "helpers/big.txt"


def test_over_1_mib_in_all_is_refused(tmp_path):
    refuses(tmp_path, "in all; at most 1024 KiB", files={f"f{i}.txt": "x" * (256 * 1024) for i in range(4)} | {"g.txt": "x"})


def test_a_nul_byte_is_refused(tmp_path):
    refuses(tmp_path, "NUL byte", files={"bin.dat": b"ab\x00cd"})


def test_invalid_utf8_is_refused(tmp_path):
    refuses(tmp_path, "not UTF-8", files={"latin.txt": b"caf\xe9"})


def test_the_escaped_size_for_the_runner_is_bounded(tmp_path):
    # 600 KiB of control characters escape to 6 bytes each: under the 1 MiB total, over 3 MiB wired.
    refuses(tmp_path, "once escaped", files={"a.txt": "\x01" * (256 * 1024), "b.txt": "\x01" * (256 * 1024), "c.txt": "\x01" * (100 * 1024)})


@pytest.mark.parametrize("path", ["definition.yaml", "README.md", "readme.md", "service.py", "Service.py/x.txt"])
def test_a_reserved_name_is_refused(tmp_path, path):
    refuses(tmp_path, "belongs to the definition", files={path: "x"})


def test_a_node_services_entry_is_reserved_too(tmp_path):
    make_with_helpers(tmp_path, {"service.mjs": "x"}, runtime="node")
    with pytest.raises(build_index.IndexError_, match="belongs to the definition"):
        build_index.build(tmp_path)


def test_names_differing_only_by_case_are_refused(tmp_path):
    refuses(tmp_path, "ignoring case", files={"a.txt": "x", "A.TXT": "y"})


def test_a_file_that_is_also_a_folder_is_refused(tmp_path):
    refuses(tmp_path, "also a folder", files={"a/b.txt": "x", "A": "y"})


def test_a_workspace_needs_definition_schema_3(tmp_path):
    refuses(tmp_path, "definition_schema must be 3", files={"a.txt": "x"}, kind="workspace", schema=2)


def test_a_service_needs_context_api_6(tmp_path):
    refuses(tmp_path, "context_api must be 6", files={"a.txt": "x"}, context_api=5)


def test_a_service_without_a_context_api_is_refused(tmp_path):
    refuses(tmp_path, "context_api must be 6", files={"a.txt": "x"}, context_api=None)


def test_a_stdio_mcp_service_has_no_helpers(tmp_path):
    refuses(tmp_path, "stdio_mcp", files={"a.txt": "x"}, runtime="stdio_mcp")


def test_a_helper_not_listed_in_the_definition_is_refused(tmp_path):
    refuses(tmp_path, "not listed", files={"a.txt": "x", "b.txt": "y"}, unlisted=("b.txt",))


def test_a_listed_helper_that_is_missing_is_refused(tmp_path):
    folder = make_with_helpers(tmp_path, {"a.txt": "x", "b.txt": "y"})
    (folder / "helpers" / "b.txt").unlink()
    with pytest.raises(build_index.IndexError_, match="listed in helpers .* but missing"):
        build_index.build(tmp_path)


def test_a_helper_whose_hash_or_size_differs_is_refused(tmp_path):
    folder = make_with_helpers(tmp_path, {"a.txt": "x"})
    (folder / "helpers" / "a.txt").write_text("changed")
    with pytest.raises(build_index.IndexError_, match="size and sha256"):
        build_index.build(tmp_path)


def test_an_executable_flag_must_be_a_boolean(tmp_path):
    refuses(
        tmp_path,
        "executable must be",
        files={"a.txt": "x"},
        listed={"a.txt": {"path": "a.txt", "sha256": hashlib.sha256(b"x").hexdigest(), "size": 1, "executable": "yes"}},
    )


def test_a_symlink_in_helpers_is_refused(tmp_path):
    folder = make_with_helpers(tmp_path, {"a.txt": "x"})
    (folder / "helpers" / "link.txt").symlink_to(folder / "helpers" / "a.txt")
    text = (folder / "definition.yaml").read_text()
    item = f"  - path: link.txt\n    sha256: {hashlib.sha256(b'x').hexdigest()}\n    size: 1\n"
    (folder / "definition.yaml").write_text(text + item)
    with pytest.raises(build_index.IndexError_, match="symlink"):
        build_index.build(tmp_path)


def test_helpers_itself_a_symlink_is_refused(tmp_path):
    folder = make_with_helpers(tmp_path, {"a.txt": "x"})
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.txt").write_text("x")
    for child in (folder / "helpers").iterdir():
        child.unlink()
    (folder / "helpers").rmdir()
    (folder / "helpers").symlink_to(outside, target_is_directory=True)
    with pytest.raises(build_index.IndexError_, match="symlink"):
        build_index.build(tmp_path)


def test_a_path_listed_twice_in_the_yaml_is_refused(tmp_path):
    folder = make_with_helpers(tmp_path, {"a.txt": "x"})
    text = (folder / "definition.yaml").read_text()
    item = f"  - path: a.txt\n    sha256: {hashlib.sha256(b'x').hexdigest()}\n    size: 1\n"
    (folder / "definition.yaml").write_text(text + item)
    with pytest.raises(build_index.IndexError_, match="twice"):
        build_index.build(tmp_path)


@pytest.mark.parametrize("name", ["README.md", "service.py"])
def test_a_symlinked_root_file_is_refused(tmp_path, name):
    folder = make(tmp_path, "services", "demo", "1.0.0")
    target = tmp_path / "target.txt"
    target.write_text("x")
    (folder / name).unlink(missing_ok=True)
    (folder / name).symlink_to(target)
    with pytest.raises(build_index.IndexError_, match="symlink"):
        build_index.build(tmp_path)


def test_the_wire_size_counts_the_whole_object_not_only_the_content(tmp_path):
    # 32 files of control characters: the contents alone are under 3 MiB once escaped, the
    # {path, content, executable} objects CollHive measures are over.
    k = 16380
    files = {f"d{i:02d}/" + "a" * 180 + f"{i:02d}.txt": "\x01" * k for i in range(32)}
    content_only = len(json.dumps(list(files.values()), ensure_ascii=False, separators=(",", ":")).encode())
    assert content_only <= 3 * 1024 * 1024
    refuses(tmp_path, "once escaped", files=files)


def test_a_symlinked_helpers_folder_is_refused(tmp_path):
    folder = make_with_helpers(tmp_path, {"a.txt": "x"})
    (tmp_path / "elsewhere").mkdir()
    (folder / "helpers" / "d").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(build_index.IndexError_, match="symlink"):
        build_index.build(tmp_path)


def test_a_stray_file_next_to_the_helpers_still_fails(tmp_path):
    folder = make_with_helpers(tmp_path, {"a.txt": "x"})
    (folder / "extra.txt").write_text("x")
    with pytest.raises(build_index.IndexError_, match="extra.txt"):
        build_index.build(tmp_path)


def test_helpers_must_be_a_folder(tmp_path):
    folder = make(tmp_path, "services", "demo", "1.0.0")
    (folder / "helpers").write_text("x")
    with pytest.raises(build_index.IndexError_, match="helpers"):
        build_index.build(tmp_path)


def test_check_mode_passes_for_a_tree_with_helpers(tmp_path):
    make_with_helpers(tmp_path, {"lib/a.py": "x = 1\n"})
    assert build_index.main(["--root", str(tmp_path)]) == 0
    assert build_index.main(["--root", str(tmp_path), "--check"]) == 0


# CollHive's own reading of an index file (backend/schemas/definition_sources.py: FileName,
# IndexFile, IndexVersion; constants HELPER_FILE_MAX_BYTES, HELPER_PATH_MAX_LENGTH,
# DEFINITION_ZIP_MAX_FILES, DEFINITION_UNPACKED_MAX_BYTES), restated so the entries this script
# writes are checked against what the importer will accept.
import re as _re  # noqa: E402

_NAME = r"[A-Za-z0-9_-][A-Za-z0-9._-]*"
_COLLHIVE_FILE_NAME = _re.compile(rf"^(?:[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}|helpers/{_NAME}(?:/{_NAME}){{0,3}})$")
_COLLHIVE_SHA256 = _re.compile(r"^[0-9a-f]{64}$")


def collhive_accepts(version: dict) -> None:
    files = version["files"]
    assert 1 <= len(files) <= 8 + 32
    names = [f["path"] for f in files]
    assert len(set(names)) == len(names) and "definition.yaml" in names
    for f in files:
        assert _COLLHIVE_FILE_NAME.match(f["path"]) and len(f["path"]) <= 200 + len("helpers") + 1
        assert _COLLHIVE_SHA256.match(f["sha256"])
        cap = 256 * 1024 if f["path"].startswith("helpers/") else 128 * 1024 if f["path"] in ("definition.yaml", "README.md") else 256 * 1024
        assert 0 <= f["size"] <= cap
        assert not any(seg in (".", "..") for seg in f["path"].split("/"))
    assert sum(f["size"] for f in files) <= 400 * 1024 + 1024 * 1024


def test_the_entries_written_for_helpers_pass_collhives_index_rules(tmp_path):
    files = {f"d{i}/n.txt": "x" * 1000 for i in range(3)} | {"a/b/c/d.py": "y", "top-1_x.cfg": "z"}
    make_with_helpers(tmp_path, files, executable=("a/b/c/d.py",))
    index = json.loads(build_index.render(build_index.build(tmp_path)))
    (definition,) = index["definitions"]
    collhive_accepts(definition["versions"][0])
    assert sum(f["path"].startswith("helpers/") for f in definition["versions"][0]["files"]) == 5


def test_validate_index_refuses_helper_entries_collhive_would_refuse():
    good = {"path": "helpers/a.txt", "sha256": "0" * 64, "size": 1}
    base = {"path": "services/demo/1.0.0", "version": "1.0.0", "requires": {}, "files": [
        {"path": "definition.yaml", "sha256": "0" * 64, "size": 1}, good]}

    def check(*extra, replace=None):
        files = [base["files"][0], replace or good, *extra]
        build_index.validate_index({"index_schema": 1, "definitions": [{"id": "demo", "versions": [{**base, "files": files}]}]})

    check()
    for bad in ("helpers/.hidden", "helpers/a/b/c/d/e.txt", "helpers/", "helpers//a", "helpers/../a", "other/a.txt"):
        with pytest.raises(build_index.IndexError_):
            check(replace={**good, "path": bad})
    with pytest.raises(build_index.IndexError_):
        check(replace={**good, "size": 256 * 1024 + 1})
