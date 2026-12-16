"""Headless-browser "eyes" for the agent: open sites, interact, see screens.

One shared Chromium page per process, serialized behind an asyncio lock.
Used by the ``browser_open`` / ``browser_act`` / ``browser_look`` tools in
``bot/tools.py``:

- ``open_url``   — navigate (JS rendered) and dump title/visible text/items
- ``act``        — click/type/keys/scroll/wait/back/refresh/state/reset
- ``screenshot`` — PNG bytes for vision captioning and sending to the user

Interactive elements get a fresh ``data-adh="eN"`` ref on every state dump so
the model can click them by ref, by visible text, or by pixel coordinates
(canvas games). Navigation URLs are anti-SSRF validated, including the final
URL after redirects.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

VIEWPORT: dict[str, int] = {"width": 1280, "height": 720}
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
NAV_TIMEOUT_MS = 20_000
ACTION_TIMEOUT_MS = 5_000
SETTLE_MS = 400
AFTER_ACT_MS = 250
MAX_TEXT = 6_000
MAX_ITEMS = 40

VALID_ACTIONS = ("click", "type", "key", "scroll", "wait", "back", "refresh", "state", "reset")

# Assigns fresh eN refs to visible interactive elements and returns the visible state.
_DUMP_JS = """() => {
  try { document.querySelectorAll('[data-adh]').forEach(el => el.removeAttribute('data-adh')); } catch (e) {}
  const sel = 'a[href], button, input, select, textarea, [role="button"], [role="link"], [role="tab"], [onclick]';
  const els = Array.from(document.querySelectorAll(sel));
  const items = [];
  let n = 0;
  for (const el of els) {
    if (items.length >= 40) break;
    let r;
    try { r = el.getBoundingClientRect(); } catch (e) { continue; }
    if (r.width < 2 || r.height < 2) continue;
    n++;
    const ref = 'e' + n;
    try { el.setAttribute('data-adh', ref); } catch (e) { continue; }
    let text = '';
    try {
      text = (el.innerText || el.value || el.getAttribute('aria-label') ||
              el.getAttribute('placeholder') || el.title || '');
    } catch (e) {}
    text = String(text).replace(/\\s+/g, ' ').trim().slice(0, 80);
    const item = { ref: ref, tag: String(el.tagName || '').toLowerCase(), text: text };
    try {
      const href = el.getAttribute('href');
      if (href) item.href = href.slice(0, 160);
    } catch (e) {}
    try {
      if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') item.type = el.type || 'text';
    } catch (e) {}
    items.push(item);
  }
  let text = '';
  try { text = (document.body && document.body.innerText) || ''; } catch (e) {}
  text = String(text).replace(/\\n{3,}/g, '\\n\\n').replace(/[ \\t]+\\n/g, '\\n').trim().slice(0, 6000);
  return { url: location.href, title: document.title || '', text: text, items: items };
}"""

_FIND_REF_JS = """(query) => {
  const q = String(query || '').toLowerCase();
  if (!q) return null;
  const els = Array.from(document.querySelectorAll('[data-adh]'));
  for (const el of els) {
    let t = '';
    try {
      t = (el.innerText || el.value || el.getAttribute('aria-label') ||
           el.getAttribute('placeholder') || el.title || '');
    } catch (e) {}
    if (String(t).toLowerCase().includes(q)) return el.getAttribute('data-adh');
  }
  return null;
}"""


class BrowserError(RuntimeError):
    """User-facing browser failure (safe to return as a tool result)."""


@dataclass
class PageState:
    url: str = ""
    title: str = ""
    text: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)


_lock = asyncio.Lock()
_pw: Any = None
_browser: Any = None
_context: Any = None
_page: Any = None


def engine_status() -> str | None:
    """None when Playwright is importable, otherwise a user-facing message."""
    try:
        import importlib

        importlib.import_module("playwright.async_api")
    except ImportError:
        return (
            "Playwright is not installed on this server. "
            "Install it with: pip install playwright && playwright install --with-deps chromium"
        )
    return None


def page_is_open() -> bool:
    return _page is not None and not _page.is_closed()


async def _teardown() -> None:
    global _pw, _browser, _context, _page
    for obj, closer in (
        (_page, "close"),
        (_context, "close"),
        (_browser, "close"),
        (_pw, "stop"),
    ):
        if obj is not None:
            try:
                result = getattr(obj, closer)()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001 — best effort
                pass
    _pw = _browser = _context = _page = None


async def _ensure_page() -> Any:
    global _pw, _browser, _context, _page
    if page_is_open():
        return _page
    status = engine_status()
    if status:
        raise BrowserError(status)
    from playwright.async_api import async_playwright

    try:
        if _pw is None:
            _pw = await async_playwright().start()
        if _browser is None or not _browser.is_connected():
            launch_kwargs: dict[str, Any] = {
                "headless": True,
                "args": [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            }
            # Optional custom engine (e.g. a system Chromium); when unset,
            # Playwright uses the browser installed by `playwright install`.
            executable = (os.environ.get("BROWSER_EXECUTABLE") or "").strip()
            if executable:
                launch_kwargs["executable_path"] = executable
            _browser = await _pw.chromium.launch(**launch_kwargs)
        if _context is None:
            _context = await _browser.new_context(
                viewport=dict(VIEWPORT),
                user_agent=USER_AGENT,
                locale="en-US",
            )
        if _page is None or _page.is_closed():
            _page = await _context.new_page()
        return _page
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        await _teardown()
        lowered = msg.lower()
        if "executable doesn't exist" in lowered or "playwright install" in lowered:
            raise BrowserError(
                "The browser engine binary is not installed on this server. "
                "Run: playwright install --with-deps chromium"
            ) from exc
        raise BrowserError(f"Could not start the browser engine: {msg}") from exc


def _validate(url: str) -> str:
    from .tools import validate_public_url  # deferred: avoids import cycle

    return validate_public_url(url)


async def _dump(page: Any) -> PageState:
    data = await page.evaluate(_DUMP_JS)
    if not isinstance(data, dict):
        return PageState()
    items = data.get("items") or []
    return PageState(
        url=str(data.get("url") or page.url or ""),
        title=str(data.get("title") or ""),
        text=str(data.get("text") or "")[:MAX_TEXT],
        items=[it for it in items[:MAX_ITEMS] if isinstance(it, dict)],
    )


async def open_url(url: str) -> PageState:
    """Validate, navigate, settle, and return the rendered page state."""
    target = await asyncio.to_thread(_validate, url)
    async with _lock:
        page = await _ensure_page()
        nav_error: Exception | None = None
        try:
            await page.goto(target, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
        except Exception as exc:  # noqa: BLE001 — timeout etc.; dump anyway if content arrived
            nav_error = exc
        try:
            await page.wait_for_timeout(SETTLE_MS)
        except Exception:  # noqa: BLE001
            pass

        # Redirects must not land on blocked internal addresses either.
        final = page.url or ""
        if final and not final.startswith("about:"):
            try:
                await asyncio.to_thread(_validate, final)
            except ValueError as exc:
                try:
                    await page.goto("about:blank")
                except Exception:  # noqa: BLE001
                    pass
                raise BrowserError(f"Navigation blocked after redirect: {exc}") from exc

        state = await _dump(page)
        if nav_error is not None and not state.title and not state.text:
            raise BrowserError(
                f"The site did not respond within {NAV_TIMEOUT_MS // 1000}s "
                f"({type(nav_error).__name__}). Try again or use browser_act action=wait."
            ) from nav_error
        return state


async def get_state() -> PageState:
    """Re-read the current page without navigating (no-op if no page yet)."""
    async with _lock:
        if not page_is_open():
            raise BrowserError("No page is open yet — use browser_open first.")
        return await _dump(_page)


async def _find_ref(page: Any, target: str) -> str | None:
    ref = await page.evaluate(_FIND_REF_JS, target)
    if ref:
        return str(ref)
    # Refs may be missing (e.g. after a full reload before any dump) — refresh once.
    state = await _dump(page)
    lowered = target.strip().lower()
    for item in state.items:
        if lowered in str(item.get("text", "")).lower():
            return str(item.get("ref") or "") or None
    return None


def _items_hint(state: PageState) -> str:
    if not state.items:
        return "(no interactive items on this page — use x/y coords for canvas games)"
    return " | ".join(
        f"{it.get('ref', '?')}:{str(it.get('text', ''))[:40] or it.get('tag', '')}"
        for it in state.items[:12]
    )


async def act(
    action: str,
    *,
    target: str | None = None,
    text: str | None = None,
    key: str | None = None,
    hold_ms: int | None = None,
    x: int | None = None,
    y: int | None = None,
    amount: int | None = None,
    enter: bool = False,
) -> tuple[PageState | None, str]:
    """Perform one interaction; returns (fresh state or None, note)."""
    action = (action or "").strip().lower()
    if action not in VALID_ACTIONS:
        raise BrowserError(f"Unknown action {action!r}. Use one of: {', '.join(VALID_ACTIONS)}")

    async with _lock:
        if action == "reset":
            await _teardown()
            return None, "Browser session reset — fresh page and cookies."

        if not page_is_open():
            raise BrowserError("No page is open yet — use browser_open first.")
        page = _page
        note = ""

        try:
            if action == "click":
                if x is not None and y is not None:
                    await page.mouse.click(float(x), float(y))
                elif target:
                    ref = (
                        target
                        if re.fullmatch(r"e\d+", target.strip())
                        else await _find_ref(page, target)
                    )
                    if not ref:
                        raise BrowserError(
                            f"No clickable item matches {target!r}. "
                            f"Latest items: {_items_hint(await _dump(page))}"
                        )
                    await page.locator(f'[data-adh="{ref}"]').click(timeout=ACTION_TIMEOUT_MS)
                else:
                    raise BrowserError(
                        "click needs a target (eN ref or visible text) or x/y pixel coordinates."
                    )

            elif action == "type":
                if not text and not enter:
                    raise BrowserError("type needs text= (what to type).")
                if target:
                    ref = (
                        target
                        if re.fullmatch(r"e\d+", target.strip())
                        else await _find_ref(page, target)
                    )
                    if not ref:
                        raise BrowserError(
                            f"No input matches {target!r}. Latest items: {_items_hint(await _dump(page))}"
                        )
                    loc = page.locator(f'[data-adh="{ref}"]')
                    tag = str(await loc.evaluate("el => (el.tagName || '').toLowerCase()"))
                    if tag in {"input", "textarea"}:
                        await loc.fill(text or "", timeout=ACTION_TIMEOUT_MS)
                    else:
                        await loc.click(timeout=ACTION_TIMEOUT_MS)
                        if text:
                            await page.keyboard.type(text, delay=25)
                elif text:
                    await page.keyboard.type(text, delay=25)
                if enter:
                    await page.keyboard.press("Enter")

            elif action == "key":
                if not key:
                    raise BrowserError("key needs key= (e.g. ArrowLeft, Space, Enter, w).")
                if hold_ms and hold_ms > 0:
                    await page.keyboard.down(key)
                    await page.wait_for_timeout(min(int(hold_ms), 3000))
                    await page.keyboard.up(key)
                else:
                    await page.keyboard.press(key)

            elif action == "scroll":
                await page.mouse.wheel(0, float(amount or 600))

            elif action == "wait":
                await page.wait_for_timeout(min(int(amount or 500), 5000))

            elif action == "back":
                try:
                    await page.go_back(wait_until="domcontentloaded", timeout=5000)
                except Exception:  # noqa: BLE001
                    note = "could not go back (no history, or the page blocked it)"

            elif action == "refresh":
                try:
                    await page.reload(wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
                except Exception:  # noqa: BLE001
                    note = "reload timed out; the previous page may still be usable"

            # action == "state": fall through to the dump below
        except BrowserError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BrowserError(f"{action} failed: {exc}") from exc

        if action not in {"state", "wait"}:
            try:
                await page.wait_for_timeout(AFTER_ACT_MS)
            except Exception:  # noqa: BLE001
                pass
        return await _dump(page), note


async def screenshot() -> bytes:
    """PNG bytes of the current viewport."""
    async with _lock:
        if not page_is_open():
            raise BrowserError("No page is open yet — use browser_open first.")
        return await _page.screenshot(type="png")


async def shutdown() -> None:
    """Close the engine (called on reset and available for process teardown)."""
    async with _lock:
        await _teardown()


def format_state(state: PageState, *, note: str = "") -> str:
    lines = [f"URL: {state.url}", f"Title: {state.title or '(none)'}"]
    if note:
        lines.append(f"Note: {note}")
    if state.text:
        lines.extend(["", "--- visible text ---", state.text])
    if state.items:
        lines.extend(["", "--- interactive items (refs for browser_act; refs refresh every action) ---"])
        for item in state.items:
            desc = f"{item.get('ref', '?')} {item.get('tag', '?')}"
            if item.get("text"):
                desc += f" “{item['text']}”"
            if item.get("href"):
                desc += f" -> {item['href']}"
            if item.get("type"):
                desc += f" type={item['type']}"
            lines.append(desc)
    else:
        lines.extend(["", "(no interactive items found)"])
    return "\n".join(lines)
