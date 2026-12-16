# Browser eyes — setup

The agent has three browser tools backed by a real headless Chromium
(Playwright), so ADHITHIYA can open live sites, interact with them, and
**see** the screen:

| Tool | What it does |
|---|---|
| `browser_open(url)` | Navigate a JS-rendered page; returns title, visible text, and clickable items with refs (`e1`, `e2`, …) |
| `browser_act(...)` | Click (by ref, by text, or by x/y pixel coords for canvas games), type, press/hold keys (game controls), scroll, wait, back, refresh, re-read state, reset session |
| `browser_look(question?)` | Screenshot → sent to the user as a photo **and** captioned by a vision model with pixel positions, so the model can plan its next move |

Good targets: JS apps and games (e.g. a GitHub Pages game, perchance.org
generators), shopping/listing pages to fetch items from, and any research
site `fetch_webpage` cannot read because it needs JavaScript.

## Install the browser engine

The `playwright` Python package installs from PyPI with the normal
requirements, but the Chromium binary is a separate download.

**Docker (this repo's Dockerfile):** already handled —
`python -m playwright install --with-deps chromium` runs during the image
build, and the image sets `PLAYWRIGHT_BROWSERS_PATH=/ms-playwright` so the
browser installed by root at build time is discoverable by the unprivileged
runtime user. Nothing to do.

**Render native (non-Docker) service:** set the build command to:

```sh
pip install -r requirements.txt && playwright install --with-deps chromium
```

**Locally:**

```sh
pip install -r requirements.txt
playwright install --with-deps chromium
```

## Configuration

- `BROWSER_ENABLED=true|false` — set `false` to hide the browser tools from
  the model entirely (default `true`).
- `BROWSER_EXECUTABLE=/path/to/chromium` — optional override to drive a
  custom Chromium build instead of the Playwright-managed one (when set,
  export `LD_LIBRARY_PATH` / `FONTCONFIG_PATH` in the same environment if
  that build needs bundled libraries).
- If the engine binary is missing, the tools stay registered but return a
  clear message telling you the install command; nothing else breaks.

## Behavior & safety notes

- **Anti-SSRF:** `browser_open` runs the same `validate_public_url` check as
  `fetch_webpage` — localhost, `.local`/`.internal` hosts, and non-public IPs
  are blocked, including the final URL after redirects.
- **One shared session:** a single page per process, serialized with a lock.
  Cookies persist between calls — use `browser_act action=reset` for a fresh
  session. This bot is passcode-gated; don't expose it publicly with the
  browser enabled if that matters.
- **Viewport** is 1280×720 (matches the video engine); screenshots are that
  size, and pixel coordinates in `browser_look` descriptions refer to it.
- **Refs refresh** after every action — always use refs from the latest state.
  Canvas games have no DOM items; use `x`/`y` clicks and `key` presses.
- **Memory:** Chromium adds ~200–300 MB RSS. On a 512 MB free-tier instance
  this can be tight alongside the ML libraries — if the service gets killed,
  set `BROWSER_ENABLED=false` or upgrade the instance.
- Timeouts: navigation 20 s, individual actions 5 s, `wait` capped at 5 s.

## Verify

1. In Telegram: `/image` still works; then ask the bot to
   *"open https://example.com and tell me what you see"* — it should call
   `browser_open` → `browser_look` and send you a screenshot photo.
2. Server-side: `python -c "from playwright.sync_api import sync_playwright; p = sync_playwright().start(); b = p.chromium.launch(); print('chromium ok'); b.close(); p.stop()"`
