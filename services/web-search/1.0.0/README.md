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
    the category; an unknown or disabled name is an error that lists the valid ones.
  - `time_range` (`day`, `week`, `month`, `year`) skips the engines that cannot filter by date.
  - Returns `results` (`title`, `url`, `snippet`, `engines`, and `published` when the engine gave a date),
    at most `max_results` (1 to 30), and `unresponsive_engines` (the engines that did not answer, with the
    reason). No results from engines that did answer is an empty list, not an error; if every engine asked
    failed, the call fails and says why.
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
- Nothing about the employee is sent: the service runs with no sign-in and passes no user information to SearXNG.
- SearXNG itself keeps no history of searches here (it has no database in this setup), and its server only
  listens on the container's loopback.
- Using search engines through an automated tool may be against an engine's terms of service. Whoever
  enables this service is responsible for checking that these terms allow the use they intend.
  Wikipedia and Wikidata are asked with a contact address (the project page of these definitions),
  as Wikimedia's user-agent policy requires.

## Limits

- One search takes a few seconds (the engines are asked in parallel, each for up to 5 s, and the slowest
  decides); a call is limited to 45 s.
- The first call after the container starts waits for SearXNG to start (about 2 s in a test with the pinned
  packages; the wait is up to 90 s).
- Only the first page of results is returned. Up to 30 results, snippets of up to 500 characters.
- The daemon uses about 130 MiB of data memory once warm; 384 MiB is reserved for it.
- SearXNG's own bot limiter is off, because the only client is the tool code in the same container.

## How it is built

- **SearXNG** is not on PyPI. The definition lists its source archive as a pinned build-time file:
  commit `24d2ed53d4df3d2693700beae5c2db3a610e67e3` of the default branch (12 December 2026), unpacked to
  `/opt/searxng`, checked by its sha256. It is the newest commit that was on the default branch when this
  version was made; moving to a newer SearXNG is a new version of this definition.
- **Its Python packages** are installed from `pip_packages`, with exactly the versions that commit's
  `requirements.txt` pins (wheels only). They are all permissively licensed (BSD, MIT, PSF, MPL-2.0 for
  `certifi`). `granian`, which SearXNG's own container uses, is not installed.
- **The daemon** is the Python of the service's environment (`/opt/collhive/python`). It writes SearXNG's
  settings (as JSON, which YAML accepts) to a private file in the daemon's own temporary folder, and then
  becomes `python -m searx.webapp`, SearXNG's built-in server. That server is meant for development, but
  here its only client is the tool code on the loopback, and it avoids a second server package.
  The settings keep only the engines above, bind `127.0.0.1:8888`, turn the limiter, the image proxy and the
  public-instance mode off, turn the JSON format on, and use a new random `secret_key` at every start.

## Licence

SearXNG is released under the **GNU Affero General Public License, version 3** (AGPL-3.0). This definition
only downloads the unmodified SearXNG source and runs it; it does not change or bundle it. The AGPL also
applies to anyone who offers a modified SearXNG to users over a network. The tool code in `service.py`
belongs to this repository and its licence.
