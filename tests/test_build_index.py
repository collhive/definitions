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
