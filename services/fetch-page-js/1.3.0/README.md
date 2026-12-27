# Web page reader (with JavaScript)

Fetches a public web page in headless Chromium, lets the page's JavaScript run and returns the text
the page shows: by default only its main content, or the whole page. It is for pages the text-browser reader (`fetch-page`) cannot read: single-page apps
and pages whose content loads after they open.

**Prefer `fetch-page` when the page is plain HTML.** It is fast; this one takes about **6 seconds a
page** (starting a browser dominates) and needs a much larger sandbox. Attach both: the tool
descriptions tell the model to try the fast one first.

## Requires a CollHive with "threads per call"

This definition sets `call_nproc: 256` (the threads and processes one call may hold). Chromium needs
about 130 per call; CollHive's default of 64 makes the browser fail to start (`pthread_create:
Resource temporarily unavailable`). **Only a CollHive that has the `call_nproc` setting
can import it.** An older CollHive refuses the file
by name (and one that predates the live view lists it as needing context API 4): its definition model forbids unknown fields, and it reports `call_nproc` as one. A CollHive
that accepts it must also run an updated sandbox-runner: an older runner refuses a service whose
threads per call are not 64 and says it predates the setting.

## Tool

`fetch_page_js(url, max_chars=20000, wait=1, mode="main")` (read-only)

- `url`: an `http://` or `https://` address. Other schemes, addresses with a user name or password,
  and addresses without a host are refused before the browser starts.
- `max_chars`: the most text to return, clamped to 1000-100000. In `full` mode menus and banners count toward it, so use a larger value for long articles (`main` leaves them out). A longer page is cut, and a
  `[Cut: ...]` line after the text says how much was shown and how to read more.
- `wait`: extra seconds to wait after the page has loaded, for content that appears late (0-10, default 1).
- `mode`: the same as in `fetch-page`.
  - `main` (default): [trafilatura](https://trafilatura.readthedocs.io/) extracts the article or main
    text from the page's HTML **after the JavaScript has run** (`page.content()`), as **Markdown**
    (links are left out to save tokens), with `title`, `author` and `date` when the page has them.
  - `full`: the browser's own `innerText`, as in 1.0.1 (better than any HTML converter, since the
    browser knows what is visible). Use it for pages that are not articles: search results,
    listings, tables, forums.
  - **Fallback:** when `main` finds fewer than 200 non-whitespace characters of main text (the
    constant `MAIN_MIN_CHARS`), the tool returns the `full` text and adds a `note` saying so. The
    `main` logic is the same code as in `fetch-page` (a test checks the two copies are identical).
- Returns `{"text", "final_url", "status", "mode"}`: the text, the address after redirects, the HTTP
  status of the page itself and the mode actually used; plus `title`, `author`, `date` when `main`
  found them, and a `note` after a fallback or when the HTML was cut. A text cut by `max_chars` ends
  with a `[Cut: ...]` line. An HTTP error page comes back as its text with its status (empty text, mode `full`,
  for an error status with no body).
- Same as `fetch-page`: `mode`, the fallback and its note, and `title`, `author`, `date`. Different:
  `fetch-page` returns `url` (not `final_url`), no `status`, and reports a cut in `truncated`; it
  turns an error status into an error and never returns the page's text for one.
- Only the first 1,000,000 characters of the page's HTML are given to trafilatura; the `note` says
  when the rest was left out (`full` is unaffected).
- Errors the model can read: a bad address, a page that took too long to load (25 seconds), a host
  name that does not exist, a connection that was refused, a TLS error, a redirect loop, a file
  download or any content that is not HTML or text (PDFs, images), and a page that shows no text.

Images, fonts and media are not downloaded (the text does not need them). Logins, cookie walls, bot
checks and anything that needs clicking are not handled. The browser starts fresh for every call, and
keeps no cookies between calls.

## Packages and licences

`pip_packages` pins `playwright` and `trafilatura`; their dependencies are not pinned by this file.
trafilatura 2.4.0 is Apache-2.0 (its main dependencies, lxml, courlan, htmldate and
dateparser, are BSD or Apache-2.0); the Playwright Python package is Apache-2.0.

## Resources

- **Image: about 1.1 GB** (Debian's `chromium` package plus the `playwright` Python package; Playwright's
  own browsers are not downloaded, it drives the Debian one). The first build takes a few minutes.
- **Memory: `memory_mib: 2048` with `max_concurrent_calls: 2`.** Each call needs at least about
  700 MiB (the Playwright driver alone reserves about that), so more concurrent calls need more
  memory.
- **`call_nproc: 256`.** 64 fails and 128 is borderline. The container's process limit follows it
  (64 + 2 x 256 = 576).
- **Time: about 6 seconds a page**, up to 25 seconds to load plus the `wait`. `call_timeout_seconds` is 60.

## Network

The service reaches **any public website on ports 80 and 443** (`network_access: public_web`).
Because it is open to the whole web, CollHive does not let it hold secrets or employee credentials
(auth none, no secrets); it enforces this on import and on every edit. The service sends the URL
and nothing else to the sites it fetches. Addresses on private networks, including
127.0.0.1, localhost, ::1 and 169.254.169.254, are not reachable: Chromium's implicit proxy bypass
for them is switched off (`<-loopback>`), so they go to the egress proxy, which refuses and logs
them, and the tool reports the refusal as an error.

Chromium does not work under the sandbox's proxychains preload, so the service starts it without
the preload and gives it the same egress proxy as an explicit `--proxy-server`, read from the
sandbox's proxychains config (`/tmp/collhive-proxychains.conf`). The proxy, not the service, decides
what may be reached. Chromium's own background hosts (Google's sign-in, update and safe-browsing services, which it contacts even in headless mode) are kept off the proxy with a proxy bypass list, where there is no route, so the only hosts contacted are the page's (the tool therefore cannot fetch those Google hosts themselves). Chromium runs with `--no-sandbox` (the container is the sandbox: it cannot
create namespaces without privileges), `--disable-gpu` and `--disable-dev-shm-usage`.

## Live view (new in 1.2.0; the flag it reads is new in 1.3.0)

While a call runs the employee can watch it: the definition's `stream` block names `fetch_page_js`
(`max_fps: 4`, `max_frame_bytes: 262144`), and the service sends

- **Pictures of the page while it loads.** Chromium's screencast (Chrome DevTools Protocol, JPEG quality 55, scaled
  to fit 800x600) gives a picture for every 10th repaint (`everyNthFrame`, so Chromium does not JPEG-encode each one); the service acknowledges each one, forwards at most
  one in 0.3 s and drops one over the frame limit. This costs one small callback per repaint and a
  decode only for the pictures sent, instead of a screenshot on a timer, which would hold up the very page it is
  watching. Pictures are taken in the same calls that wait for the page (`goto`, the `wait`), so there is no thread.
  Images, fonts and media are still not downloaded, so the page looks as bare as the text the tool reads.
- **The rendered page.** After the wait, one `page.screenshot` (JPEG quality 70, the viewport) is the last picture, the one
  kept with the answer.
- **Status lines:** `Starting the browser to open <host>`, `Loading the page`, `Running the page's scripts` (during
  the `wait`; `The page has loaded` when it is 0), `Extracting the text`. A line asked for sooner than the stream's rate allows
  waits for it (at most 0.3 s each, about a second in all).

With the live view off (the tool has none, an admin switched it off, or the channel could not start), nothing of this runs:
no screencast session is opened, no screenshot taken, nothing slept, and the result is identical. The screencast is stopped, and
its session detached, in a `finally` on every exit, before the browser is closed. None of it can raise into the tool.
Whether the call may stream is the public `context.streaming` flag (read-only, context API 5); see 1.3.0 below.
The pictures show what the page shows: the tool opens public pages, holds no credentials and no one's data.

Requires context API 4 (the live view); the reading itself needs only API 1.

## What changed in 1.3.0

The only change is how the service tells whether the call has a live view. 1.2.0 read the runtime's private
`context._stream.enabled`; 1.3.0 reads the public, documented `context.streaming` (a read-only bool, `True` whenever
the call has a live-view channel that may stream, even with nobody watching). Everything else, the tool, its result
and the `stream` block, is unchanged.

- `getattr(context, "streaming", None)`: when the flag is missing (a CollHive that predates it) the call is treated as
  streaming. The runtime's live-view helpers do nothing when nothing streams, so that costs only speed (a screencast
  session and a screenshot nobody receives), never correctness.
- **This version still declares `requires.context_api: 4`, deliberately.** The code works with or without the flag, so
  requiring 5 would only hide this version from a CollHive still on 4, which can run it. A CollHive's own export of code that
  reads `.streaming` declares 5; a version that falls back when the flag is missing may stay at 4.
- Nothing reads `context._stream` any more.
