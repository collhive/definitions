# Web page reader

Fetches a public web page with [httpx](https://www.python-httpx.org/) and returns its text. It is for
reading articles, documentation and other mostly-text pages. It replaces the w3m text browser of
1.0.0: no system package is installed, the page is fetched and converted in Python.

**It runs no JavaScript.** It returns the text of the HTML the server sends, so a page built in the
browser (single-page apps, content loaded after the page opens) may come back nearly empty or as an
"enable JavaScript" shell. Logins, cookie walls and bot checks are not handled. When the text is
very short or asks for JavaScript, the result carries a `note` saying so (use `fetch-page-js` then);
the call does not fail.

## Tool

`fetch_page(url, max_chars=20000, mode="main")` (read-only)

- `url`: an `http://` or `https://` address. Other schemes, addresses with a user name or
  password, and addresses without a host are refused before anything runs.
- `max_chars`: the most text to return, clamped to 1000-100000. A longer page is cut and the result
  says so.
- `mode`:
  - `main` (default): [trafilatura](https://trafilatura.readthedocs.io/) extracts the article or main
    text and drops menus, banners, sidebars and footers. The text is **Markdown** (headings, lists,
    tables, emphasis; links are left out to save tokens), and `title`, `author` and `date` are
    returned when the page has them.
  - `full`: [inscriptis](https://github.com/weblyzard/inscriptis) renders the whole page as text,
    keeping lists and table columns (close to what w3m printed). Use it for pages that are not
    articles: search results, listings, tables, forums.
- **Fallback:** when `main` finds fewer than 200 non-whitespace characters of main text (the
  constant `MAIN_MIN_CHARS`; a short real article is still above it, while the leftovers of a
  listing or table page are below), the tool returns the whole page as `full` would and adds a
  `note` saying so, so a non-article page never comes back empty. The result's `mode` is the mode
  actually used.
- Returns `{"url", "text", "mode"}`, plus `title`, `author`, `date` when found (`main` only),
  `truncated` when the text or the page was cut, and `note` when the page fell back to `full` or may
  need JavaScript. `url` is the address after redirects.

### Fetching

- Total budget 25 s (the call limit is 30), with separate connect (6 s) and read (10 s) timeouts.
- At most 5 HTTP redirects, each hop checked like the first address, plus **one**
  `<meta http-equiv="refresh">` redirect, which the tool follows itself.
- The body is streamed and cut at 5 MB; the result says when that happened.
- Only HTML, XHTML and plain text are read; any other content type is an error naming it. Plain
  text is returned as it is.
- An error status (4xx, 5xx) is an error ("returned HTTP 404"), never returned as if it were the
  content.
- The body is decoded with the charset the server declares, else the one the page declares in a
  `<meta>` tag, else UTF-8 (invalid bytes are replaced).

## Which tool to use

Try `fetch-page` first: it is fast. When its `note` says the page may need JavaScript, use
`fetch-page-js`, which has the same `mode` parameter and result fields.

## Network

The service reaches **any public website on ports 80 and 443** (`network_access: public_web`).
Because it is open to the whole web, CollHive does not let it hold secrets or employee credentials
(auth none, no secrets); it enforces this on import and on every edit. The service sends the URL
and nothing else to the sites it fetches. Addresses on private networks are not reachable: the
egress proxy refuses them. The sandbox's proxy (proxychains) catches Python's connections; the
service configures none.

## Packages and licences

`pip_packages` pins exact versions; the packages pulled in with them are not pinned by this file.

| Package | Version | Licence |
| --- | --- | --- |
| httpx | 0.29.0 | BSD-3-Clause |
| trafilatura | 2.4.0 | Apache-2.0 |
| inscriptis | 2.9.0 | Apache-2.0 |

Their main dependencies are permissively licensed too (lxml BSD-3-Clause, courlan and htmldate
Apache-2.0, dateparser BSD-3-Clause, charset-normalizer MIT, certifi MPL-2.0).

Requires context API 1.
