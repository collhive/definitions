# Web search

Searches the web for a persona, with no API key and no paid search service. A private
[SearXNG](https://github.com/searxng/searxng) metasearch server runs inside the service's container as a
daemon (`searxng`, on `127.0.0.1:8888`, never reachable from outside). It asks several public search engines
at once, merges and de-duplicates their answers, and the tools below return titles, addresses and snippets.
It does not read the pages: pair it with a page reader (`fetch-page`, or `fetch-page-js` for pages that need
JavaScript) to read the results worth opening.

## Tools

- `web_search(query, max_results=10, language?, time_range?, categories="general", engines?)`
  - `categories` is one of `general` (default), `news`, `science`, `it`.
  - `engines` is a comma-separated string of engine names (for example `"wikipedia,brave"`) and replaces
    the category (at most 8 names); an unknown or disabled name is an error that lists the valid ones.
  - `time_range` (`day`, `week`, `month`, `year`) skips the engines that cannot filter by date.
  - `language` is a code such as `en`, `de` or `en-US` (with a hyphen), or `all`.
  - Returns `results` (`title`, `url`, `snippet`, `engines`, and `published` when the engine gave a date),
    at most `max_results` (1 to 30), and `unresponsive_engines` (the engines that did not answer, with the
    reason). No results from engines that did answer is an empty list, not an error; if every engine asked
    failed, the call fails and says why. Wikipedia and Wikidata answer with an "infobox" rather than a result
    list; those are returned as results too, after the regular ones, without repeating an address.
- `list_search_engines()` returns the enabled engines with their categories, short codes and whether they
  can filter by date.

## Engines

The default list, set in the daemon's settings:

| Category | Engines |
| --- | --- |
| general | DuckDuckGo, Brave, Wikipedia, Wikidata |
| news | DuckDuckGo news, Brave news, Wikinews |
| science | arXiv, PubMed, Crossref, OpenAlex |
| it | Stack Overflow, GitHub, MDN, PyPI, Hacker News |

Mojeek is left out: the pinned SearXNG ships it switched off because it asks for a proof-of-work
captcha. **These are public websites that do not offer an official, free, unlimited search API.** SearXNG
reads their result pages, which they change without notice, and they may answer an automated client with
"access denied", a captcha, a rate limit or an unusable result. Expect some engines to be missing
(`unresponsive_engines` says which) and quality to vary with the network the server runs on; when one engine
is blocked the others still answer, and SearXNG suspends a blocking engine for a while. While testing from a
cloud host, DuckDuckGo refused the requests, and Brave's general web search returned result addresses with
no host (`http:///go/...`), which the tool drops because they open nothing. The engines that did answer
were Wikipedia, arXiv, Stack Overflow, Brave news and Hacker News.

## Privacy and terms of use

- Every query you search for is sent to the public engines (and its words to every engine in the chosen
  category), from the CollHive server, through the egress proxy and its allowlist. The engines see the
  server's address, not the employee's, but they see the text of the query: tell employees not to put
  confidential text in a search.
- **How the requests leave.** CollHive gives the daemon `HTTPS_PROXY` (the egress proxy), and the launcher then
  sets SearXNG's `outgoing.proxies` to it, so every engine request is a `CONNECT <engine host>:443` to the proxy.
  The proxy resolves the engine's name and applies the service's network policy (`public_web`: any public
  website on ports 80 and 443); SearXNG's HTTP client (curl_cffi) resolves no names itself, which would not
  work inside the sandbox. An engine the proxy refuses or cannot reach shows up in `unresponsive_engines`. Without `HTTPS_PROXY` nothing
  is set and SearXNG connects directly. The tool's own call to `127.0.0.1:8888` never uses a proxy.
- Nothing about the employee is sent: the service runs with no sign-in and passes no user information to SearXNG.
- SearXNG keeps no search history or user database here, but it does keep small caches in the daemon's private
  temporary folder (for example SQLite files; DuckDuckGo's holds keyed hashes of queries for about an hour). They
  go away with the container, and only the daemon's own user can read them. Its server only listens on the
  container's loopback.
- The daemon's log, which administrators can see, never holds a query: the launcher cuts the query string
  off every URL SearXNG logs (for example when an engine answers with an error). Engine names and hosts stay.
- No SearXNG plugin is active. In particular the tracker-URL remover, which downloads its rules from
  third-party hosts at startup, is off.
- Using search engines through an automated tool may be against an engine's terms of service. Whoever
  enables this service is responsible for checking that these terms allow the use they intend.
  Wikipedia and Wikidata require a contact address in the requests (Wikimedia's user-agent policy), so the
  settings give the project page of these definitions: it identifies this definitions project to Wikimedia,
  not your organisation or any employee.

## Limits

- One search takes a few seconds (the engines are asked in parallel, each for up to 5 s, and the slowest
  decides); a call is limited to 45 s.
- The first call after the container starts waits for SearXNG to start (about 2 s in a test with the pinned
  packages). The ready check allows it up to 90 s, but a call never waits longer than its own limit of 45 s.
- Only the first page of results is returned. Up to 30 results, snippets of up to 500 characters.
- Memory: SearXNG starts one thread per engine per search, and the daemon's limit counts the thread stacks, so
  the launcher uses 1 MiB stacks. Measured under a 512 MiB data limit: one search at a time needs about 130 MiB;
  24 searches at once (6 in each category) peaked at about 390 MiB and 122 threads without errors. 512 MiB and
  160 processes are reserved for the daemon. A call may name at most 8 engines.
- SearXNG's own bot limiter is off, because the only client is the tool code in the same container.

## How it is built

- **SearXNG** is not on PyPI. The definition lists its source archive as a pinned build-time file:
  commit `24d2ed53d4df3d2693700beae5c2db3a610e67e3` of the default branch (12 December 2026), unpacked to
  `/opt/searxng`, checked by its sha256. It is the newest commit that was on the default branch when this
  version was made; moving to a newer SearXNG is a new version of this definition.
- **Its Python packages** are installed from `pip_packages`, with exactly the versions that commit's
  `requirements.txt` pins, plus the packages they pull in, all pinned to the versions a wheel-only install
  resolved (35 in all, so a rebuild installs the same set). They are permissively licensed (BSD, MIT,
  PSF, Apache-2.0, MPL-2.0 for `certifi`). `granian`, which SearXNG's own container uses, is not installed.
- **The daemon** is the Python of the service's environment (`/opt/collhive/python`) running a short
  launcher kept in the daemon's `env` (a command token is limited to 1024 characters). It writes SearXNG's
  settings (as JSON, which YAML accepts) to a private file in the daemon's own temporary folder and runs
  SearXNG's built-in server (`python -m searx.webapp`) in the same process. That server is meant for
  development, but here its only client is the tool code on the loopback, and it avoids a second server
  package. Because the image has no git, the launcher provides SearXNG's `searx.version_frozen` module itself;
  SearXNG would otherwise run `git` at import and fail. It also sets the thread stack size and removes queries
  from logged URLs (see above).
  The settings keep only the engines above, bind `127.0.0.1:8888`, turn the limiter, the image proxy,
  the public-instance mode and all plugins off, allow only the JSON output format, and use a new random
  `secret_key` at every start. Its outgoing requests can later be sent through a proxy by adding
  `outgoing.proxies` to the same settings.

## Licence

SearXNG is released under the **GNU Affero General Public License, version 3** (AGPL-3.0). This definition
only downloads the unmodified SearXNG source and runs it; it does not change or bundle it. The AGPL also
applies to anyone who offers a modified SearXNG to users over a network. The tool code in `service.py`
belongs to this repository and its licence.
