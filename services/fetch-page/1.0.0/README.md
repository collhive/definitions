# Web page reader (text browser)

Fetches a public web page and returns its text, rendered by the [w3m](https://w3m.sourceforge.net/)
text browser. It is for reading articles, documentation and other mostly-text pages.

**It runs no JavaScript.** It returns the text of the HTML the server sends, so a page built in the
browser (single-page apps, content loaded after the page opens) may come back nearly empty or as an
"enable JavaScript" shell. Logins, cookie walls and bot checks are not handled. When the text is
very short or asks for JavaScript, the result carries a `note` saying so; the call does not fail.

## Tool

`fetch_page(url, max_chars=20000)` (read-only)

- `url`: an `http://` or `https://` address. Other schemes, addresses with a user name or
  password, and addresses without a host are refused before anything runs.
- `max_chars`: the most text to return, clamped to 1000-100000. A longer page is cut and the result
  says so.
- Returns `{"url", "text"}` and, when cut, `"truncated"`, and, when the page may need JavaScript, `"note"`. The HTTP status and the address after redirects are not reported (w3m can print them only with a raw, unrendered body, or in a second request). An HTTP error page comes back as its text. A failed fetch (unreachable host, timeout, empty page) is an error message the model can read.

## Network

The service reaches **any public website on ports 80 and 443** (`network_access: public_web`).
Because it is open to the whole web, CollHive does not let it hold secrets or employee credentials
(auth none, no secrets); it enforces this on import and on every edit. The service sends the URL
and nothing else to the sites it fetches. Addresses on private networks are not reachable: the
egress proxy refuses them.

Requires context API 1. The sandbox's proxy is applied to the w3m process by the runtime; the
service configures none.
