# Browser automation workspace

A real Chromium that the model drives through fifteen tools: open pages, read them, fill forms, click,
take screenshots, download and upload files, use several tabs. The employee watches what happens in a live
view while a tool runs. Passwords and one-time codes are never seen by the model: it asks the employee for
them and a dedicated tool types them into the page.

The browser runs as a **daemon** of the workspace (`browser`, started when the session starts, restarted if it
dies). Each tool is a short Python program that connects to it over Chromium's debugging port (Playwright
`connect_over_cdp`), acts, prints its answer and disconnects, so pages, logins and tabs last from one call to
the next. The Chromium profile lives in the daemon's private temporary folder, never in `/work`, so no other
program of the sandbox can read it and nothing of it is delivered.

## Tools

| Tool | Does |
|---|---|
| `browser_open` | Opens an address (http or https only), in this tab or a new one. |
| `browser_read` | The page as numbered elements (`e3`, `e4`, ...) or as text; the value of a password, code or card field is shown as `(filled)` or `(empty)`. Prints the page's origin. |
| `browser_screenshot` | A PNG of the page or of one element, sent to the employee. |
| `browser_click` | Clicks an element. **Refuses a control that submits a form** (also through its label, or a wrapper around it): use `browser_submit`. A click that starts a download is followed to the end and the file checked like `browser_download` does. |
| `browser_type` | Fills a text field. Never presses Enter. Refuses password, code and card fields. |
| `browser_select`, `browser_check` | Choose an option; tick (`state=checked`, the default) or untick (`state=unchecked`). |
| `browser_submit` | Submits a form (click on its submit control, or Enter in a field of the form). Marked destructive, so CollHive asks the employee first. |
| `browser_fill_secret` | Types a secret the employee gave into a password or one-time-code field. See below. |
| `browser_wait_for` | Waits for text to appear, an element (a ref) to become visible, or the page to be quiet. |
| `browser_tabs`, `browser_back` | List, switch and close tabs (at most 4); history back and forward. |
| `browser_download` | Downloads a file (by clicking a link, by address, or what a click already started). |
| `browser_upload` | Puts a file the employee attached (`/work/in`) into a file input. |
| `browser_deliver` | Sends a file kept in `/work/downloads` to the employee (when delivery is off). |

The workspace has **no command tool** (`exec_tool_enabled: false`). CollHive requires that of a workspace
that takes secrets: a command could otherwise read the page, or the process list, while a secret is in use.

## Secrets

`browser_fill_secret` has a secret input. The model asks the employee with `ask_user` (`secret` with the
label, `tool: "browser_fill_secret"` and the **origin** copied from the result of `browser_read` or
`browser_open`), and passes the answer (`secret:N`) as the input. CollHive hands the value to the tool on
standard input only: never in a command line, an environment variable or a file. The tool then:

- refuses a field that is not a password or a one-time-code field (type `password`, `autocomplete="one-time-code"`),
  and refuses to type unless the page and **every frame above the field** are on exactly the origin the
  employee was told (scheme, host and port). That check uses the browser's own record of the frames
  (Playwright's and Chromium's, never what a page's script reports), and runs **before** the value is sent
  anywhere; an `about:blank`, `srcdoc` or `data:` frame has no such address and is refused. The value is then
  typed from an **isolated world** of that frame (`Page.createIsolatedWorld`, `Runtime.callFunctionOn`, the
  value as a plain argument): the page's scripts have their own copies of every built-in, so a page that
  overrides `Array.prototype.push` or puts a setter on `Object.prototype` sees nothing. The same isolated
  function checks the field's kind, the frame's origin and every ancestor's origin again, in the same step as
  the typing, so a navigation between the check and the typing cannot send the secret elsewhere;
- marks the field it typed into (`data-collhive-secret`): `browser_read` shows it as `(filled)` and masks it
  whatever its type becomes afterwards (a "show password" button), and `browser_type` refuses it;
- masks one-time-code fields (`-webkit-text-security: disc`, applied through the page's style objects so a
  strict content security policy cannot block it) before anything is typed, so a screenshot or the live
  view shows dots, never digits;
- prints nothing of the value, not in an answer, an error or a status line. Any unexpected failure while it
  holds a secret prints one fixed sentence and none of the exception's text;
- keeps nothing: Chromium's password manager and autofill are off in the profile, and the tests check the
  profile after a login (including `Login Data`, `Preferences` and the downloads folder) for the password.

## Settings (Studio, per workspace)

| Setting | Default | Meaning |
|---|---|---|
| Allow executable downloads (`ALLOW_EXECUTABLE_DOWNLOADS`) | off | Programs and scripts are deleted when downloaded. A file is a program by its extension (`exe`, `msi`, `dll`, `bat`, `ps1`, `sh`, `jar`, `deb`, `apk`, ...) **or** by its first bytes (Windows PE, ELF, Mach-O, `#!` scripts), so a renamed program is still caught. Archives and disc images (`.iso`, `.img`) are not opened. Besides the common program extensions, the shortcut and launcher kinds that run something (`url`, `msc`, `chm`, `application`, `pif`, `scf`, `gadget`, `workflow`) count as programs, and trailing dots and spaces in a name do not hide an extension. |
| Largest download (MB) | 50 (1 to 2000) | A larger download is cancelled while it streams, or deleted. |
| Most downloads per call (`MAX_DOWNLOADS_PER_CALL`) | 10 (1 to 100) | The rest of a call's downloads are deleted. CollHive itself delivers at most 10 files, 32 MiB each and 64 MiB per answer. |
| Page load timeout (seconds) | 30 (5 to 300) | |
| Action timeout (seconds) | 15 (1 to 120) | |
| Deliver downloads automatically (`DELIVER_DOWNLOADS`) | on | On: a download goes to `/work/out` and reaches the employee. Off: it stays in `/work/downloads` until `browser_deliver` sends it. |

A value that cannot be read, or is out of range, falls back to the default and the call says so once.

## Size, and why

| | | Why |
|---|---|---|
| `memory_mib` | 3072 | Chromium with four tabs takes 1 to 1.5 GiB; the daemon is given 2048, which leaves CollHive's 256 MiB for commands. |
| `work_mib` | 2048 | Downloads are staged in `/work` (memory-backed). With the 256 MiB `/tmp`, 3072 - 2048 - 256 leaves exactly the 768 MiB CollHive requires for programs. |
| `cpus` | 2 | One for the renderer, one for the page's own scripts and the tools. |
| `idle_timeout_seconds` | 1800 | A login should survive a pause in the conversation. |
| `max_lifetime_seconds` | 14400 | Four hours: a long task, but an open browser does not live for ever. |
| `max_instances` | 4 | Each instance reserves 3 GiB. |
| daemon `max_processes` | 192 | The sandbox has 256 processes and CollHive keeps 64 for commands. Chromium takes about 11 processes and 130 threads idle and 170 to 180 with four tabs on different sites, so the tab limit is 4. |

The runner's maximum size must allow 2 CPUs and 3 GiB, or the workspace is refused at enable time.

## Network

The workspace has internet access. CollHive's egress proxy decides where it can go (an allowlist, if the
admin sets one). Chromium is started with `--proxy-server` from the sandbox's proxy variables and
`--proxy-bypass-list=<-loopback>`, so even `localhost` goes through the proxy, which refuses it: **a web page
cannot reach Chromium's debugging port**. The tools reach the port themselves with the proxy turned off for
loopback.

## Live view

All tools but `browser_deliver` show the employee the page (Chromium's screencast, at most the stream's
`max_fps` and `max_frame_bytes`, 5 pictures a second and 512 KiB) and a status line. A picture over the limit is
re-encoded smaller or dropped. The live view is for watching: the employee cannot type into it.

## Known limits

- **Only a form submission is guarded.** While a click, typing, a choice, a tick, an upload or a download
  runs, a form is not sent, two ways: every frame refuses a `submit` event (a listener installed from an
  isolated world, so the page cannot remove it), and every browser session fails a request for a document
  that is not a GET (`Fetch`), which also catches `form.submit()` and a page that hid the event from the
  listener with its own earlier capturing listener. What the action did stays done (a typed value stays in
  its field); the result says `submit_stopped` and points to `browser_submit`. Not caught: `form.submit()` on a form
  whose method is GET (its `submit` event is stopped, but `form.submit()` raises none and a GET is let
  through), and data a page sends with `fetch` or XHR from its scripts. Those cannot be told from an
  ordinary click; `browser_click` is a write for CollHive's ask-before-running rule (workspace default),
  which is the safeguard there.
- A frame or tab that the page creates during an action is not guarded, by either guard: a new cross-origin
  iframe that calls `form.submit()`, or `form.submit()` on a `target="_blank"` form (it opens a new tab), sends
  its data. This is page-script behaviour of the same kind as `fetch` and XHR. The new document after a
  navigation is covered only by the request guard.
- A page can remove the `data-collhive-secret` mark from a field it took a secret into; the field is then
  redacted and masked by its type alone (`password`, `one-time-code`), as before the mark existed.
- Downloads are denied by the browser unless a tool is watching (`download_restrictions`), so a page cannot
  download between calls, with no size limit; a click or submit follows a download it started for at most a
  minute (use `browser_download` for a longer one).
- The browser's private profile can hold what was typed, one-time codes included, in its `Sessions` file
  (restoring tabs). The file is readable only by the browser's own user and is gone at a restart; passwords
  are not stored anywhere. The site's own scripts may copy a value elsewhere on its page.
- The profile (cookies, logins) is lost when the daemon restarts or the session ends.
- At most 4 tabs. JavaScript dialogs (alert, confirm) are not handled by a tool, no extensions, no printing.
- Uploads are limited to 25 MB and to files in `/work/in`.
- Archives are delivered but not looked into; a program inside a zip is not detected.
- A secret question is for a chat: an automation has nobody to ask.
- Pages are read as text; a page that only draws on a canvas has to be read from a screenshot.
- GPU, audio and video capture are off.
- Cross-uid file permissions (daemon and sandbox user) and the proxy path were not run in a real
  CollHive sandbox when this version was written: the tests run the real launcher and tools against a real
  Chromium on one user, with a stand-in proxy.

## Tests

`tests/test_browser_workspace.py` (Playwright mocked) and `tests/test_browser_workspace_real.py` (a real
Chromium, local pages, no internet; skipped when there is no Chromium or no `playwright`). Set
`BROWSER_TEST_CHROMIUM` to use a particular binary.
