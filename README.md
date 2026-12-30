# CollHive definitions

Importable **definitions** for [CollHive](https://github.com/collhive/collhive): complete
workspaces (execution environments) and services, kept outside CollHive and versioned on their own.

## What a definition is

A definition describes everything an admin would otherwise set up by hand:

- a **workspace**: the base image, packages, Python and Node settings, declared tools, limits;
- a **service**: its code (the entry file), packages, network allowlist, sign-in mode, limits and the
  *names* of the secrets it reads.

A definition never holds a secret value, an OAuth client, an API key or an "enabled" switch. What
you import starts **disabled** (a service also unpublished); you fill in the secrets, try it,
and enable or publish it yourself.

A definition is a folder:

```
workspaces/<id>/<version>/definition.yaml
services/<id>/<version>/definition.yaml, the entry file (e.g. service.py), README.md
either of them: helpers/<path>   (optional helper files, see below)
```

`schema/definition.v1.json` is the JSON Schema every `definition.yaml` is validated against. It is
generated from CollHive's own models and copied here.

## The browser workspace

`workspaces/browser` is a Chromium that the model drives (open, read, click, type, download, upload, tabs)
while the employee watches a live view. Passwords and one-time codes are typed by a dedicated tool from a
secret question the employee answers: the model never sees them, the tool refuses any origin but the one
asked and any field but a password or code field, and a form is submitted only by `browser_submit`
(CollHive asks first). Programs are deleted when downloaded, by extension and by their first bytes, unless an
admin allows them. It needs a runner that allows 2 CPUs and 3 GiB. Known limits (a page's own script can still send data with fetch or XHR, with form.submit() on a GET form,
or from a frame or tab it opens during an action; the profile does not survive a restart; at most 4 tabs) and the reasons for each size
are in `workspaces/browser/1.0.0/README.md`.

## Importing

**By adding this repository as a source** (needs the backend to reach the internet):
in **CollHive Studio** go to **System -> Definition sources**, add a source with the base URL

```
https://raw.githubusercontent.com/collhive/definitions/master/
```

then use **Start from a definition** on the Environments or Services page. CollHive downloads exactly
the files `index.json` lists, refuses any whose size or sha256 differs, shows a preview, and creates
the record only when you press Use. It records the source and version, and offers "Update available"
when a newer version appears (an update never applies itself).

**From a file**: zip the contents of a version folder (`definition.yaml`, the entry file, the optional README and `helpers/`) and use
**Import definition** on the same pages. CollHive refuses an archive that holds folder entries
(`zip_directory_entry`), and `zip -r`, `shutil.make_archive`, Finder and Explorer all write them.
Zip from inside the version folder without them: `cd <version> && zip -rD ../name.zip .`. An air-gapped install can serve a copy of this repository
from an internal web server and add that URL as a source.

## Helper files

A definition may ship small text files next to its code: a shared script, a Python or Node module,
a config. CollHive places them in the workspace image (under `/opt/collhive/definition`) or beside
a service's entry file (under `/work`), read-only, or executable when declared.

- **Layout**: each file sits under `helpers/` in the version folder, e.g. `helpers/lib/wrap.py`.
  `definition.yaml` lists every one in `helpers:` with its `path` (relative to `helpers/`), `sha256`
  and `size`, and `executable: true` when it must be executable (absent means false). A file under
  `helpers/` that the list omits, or a listed file that is missing or differs, fails the build.
- **Format version**: a workspace with helper files declares `requires.definition_schema: 3`; a
  service declares `requires.context_api: 6` (and not `runtime: stdio_mcp`, which has none).
- **Limits** (the same CollHive enforces on import): at most 32 files, 256 KiB each, 1 MiB in all;
  paths of 1 to 4 names (letters, digits, `.`, `_`, `-`; none starting with `.`), up to 200
  characters, unique ignoring case, no file that is also another's folder; UTF-8 text only (no NUL
  byte); never `definition.yaml` or `README.md`, nor a service's entry file (`service.py`,
  `service.mjs`) at the top; and the list must stay under 3 MiB once JSON-escaped for the sandbox
  runner: that is the JSON of every file's path, content and executable flag, where `"` and `\`
  cost two bytes and control characters six. Symlinks and any other file are refused.
- **Index**: `build_index.py` writes each helper into the version's `files` as `helpers/<path>`
  with its sha256 and size, sorted by path after the root files.

## Versioning

- A version is a folder named by a semantic version (`1.0.0`).
- **A released version is immutable.** Never edit the files of a version folder once it is merged: a
  change is a new version folder. `id` and `version` inside `definition.yaml` must match the folders.
- A definition that uses a newer CollHive feature (for example `storage`) declares the context API that introduced it in `requires.context_api` (2 for `storage` and the `forget_user` hook, 3 for `daemons` and a service's build-time `files`, 4 for the live view: a `stream` block, 5 for the public `context.streaming` flag; code that reads it may still declare 4 if it falls back when the flag is missing, as `fetch-page-js` 1.3.0 does), so older CollHives list it as needing an update.
- A workspace that streams (a tool with `live_view: true`, or a `stream` block) declares `requires.definition_schema: 2` instead, which only a CollHive with the live view reads (context API 4 is what introduced the live view for services).
- Helper files need `requires.definition_schema: 3` (workspace) or `requires.context_api: 6` (service).
- `index.json` pins each version by its path and the sha256 and size of every file.

## Contributing

1. Copy the latest version folder of a definition (or start a new `services/<id>/1.0.0/`).
2. Edit `definition.yaml` (see the schema) and the code; put the new version in its own folder.
3. Run `pip install -r requirements.txt -r tests/requirements.txt` (the latter is for the page-reader tests), then `python scripts/build_index.py` to regenerate `index.json`, and `python -m pytest tests`.
4. Open a pull request. CI validates every `definition.yaml` against the schema, runs the tests and
   fails if `index.json` is stale.

`scripts/build_index.py` reads each `definition.yaml` with PyYAML, exactly as CollHive does (`pip install -r requirements.txt`), and refuses any file in a version folder other than `definition.yaml`, `README.md`, the entry file and the helper files under `helpers/`.

## Categories (`catalog.yml`)

CollHive's catalogue can be filtered by category. The categories are catalogue metadata kept in one
file at the root, `catalog.yml`, not in `definition.yaml`; so changing a definition's categories
never needs a new version, and CollHive versions that don't know categories still import every
definition. `build_index.py` copies the list into `index.json` (a top-level `categories` and, on each
definition, its category ids; `index_schema` stays `1`, the fields are additive).

```yaml
categories:
  - id: files
    label: Files & storage
definitions:
  service/smb-share: [files]
```

- **Add a definition**: add a line under `definitions:` keyed `<kind>/<id>` (`service/...` or
  `workspace/...`) listing **1 to 3** category ids. Every definition in the tree must be listed.
- **Add a category**: together with the first definition that needs it, add `{id, label}` under
  `categories:` (an id of lower-case letters, digits and hyphens; a label of up to 60 characters).
  The order there is the order CollHive shows. A category nobody uses is not kept.
- **Checks** (`python scripts/build_index.py`, and CI's `--check`) refuse, naming the offender: a
  category used but not defined; a defined category with no definition; a definition missing from
  `catalog.yml`; an entry for a definition that does not exist; 0 or more than 3 categories; a
  category id or label defined twice; a malformed file. CI also validates the file's shape against
  `schema/catalog.v1.json`.

## Licence

The definitions in this repository are licensed under the [Apache License 2.0](LICENSE)
(`Apache-2.0`): you may use, copy, change and share them, in your own CollHive or anywhere else,
including privately changed copies. A contribution is accepted under the same licence (section 5).

The licence covers the definitions themselves. The software a definition installs when it is
built (packages, base images, extensions such as Blender's) keeps its own licence; where a
definition pins third-party files, its README says what they are and how they are licensed.
CollHive itself is a separate project under the GNU AGPL v3.0.
