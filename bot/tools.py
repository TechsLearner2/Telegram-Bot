"""Agent-grade LLM tool-calling: web search, webpage & PDF URL reader, Python
sandbox (with chart/file delivery), document generator (.pdf/.docx/.xlsx),
any-file sender, workspace paging & search, scientific math, weather, reminders.
"""
from __future__ import annotations

import ast
import asyncio
import base64
import datetime as dt
import ipaddress
import json
import logging
import math
import operator
import os
import re
import socket
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import httpx

from . import browser
from .config import Settings

log = logging.getLogger(__name__)

# ── Tool schemas (OpenAI function-calling format) ─────────
TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_datetime",
            "description": "Get the current date and time. Optionally specify an IANA timezone.",
            "parameters": {
                "type": "object",
                "properties": {
                    "timezone": {
                        "type": "string",
                        "description": "IANA timezone, e.g. Asia/Kuala_Lumpur.",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "calculate",
            "description": (
                "Evaluate scientific/mathematical expressions accurately (supports "
                "+,-,*,/,**,%, sqrt, sin, cos, tan, asin, acos, atan, log, log10, exp, "
                "factorial, comb, perm, pi, e)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "Math expression, e.g. 'sqrt(2*9.81*15)' or 'comb(10, 3) * 0.4**3 * 0.6**7'.",
                    }
                },
                "required": ["expression"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the live web for current facts, news, syllabus info, docs, "
                "or references. Works out of the box with no extra API key."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query."}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_webpage",
            "description": (
                "Fetch any http(s) URL (web page, JSON API, plain text, or online PDF) "
                "and return its readable content."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full http(s) URL to fetch."}
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_open",
            "description": (
                "Open a URL in a real headless browser (renders JavaScript — use for web apps, "
                "games, and JS-heavy directories that fetch_webpage cannot read). Returns the page "
                "title, visible text, and clickable items with refs (e1, e2…). Follow up with "
                "browser_look to actually see the screen, and browser_act to interact."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Full http(s) URL to open."}
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_act",
            "description": (
                "Interact with the currently open browser page. Refs (e1, e2…) come from the "
                "latest browser_open/browser_act state and refresh after every action. Actions: "
                "click (target = ref or visible text, or x/y pixel coords for canvas games), "
                "type (text into target or the focused element), key (e.g. ArrowLeft, Space, "
                "Enter, w — great for games; optional hold_ms holds the key down), scroll, wait, "
                "back, refresh, state (re-read the page without acting), reset (fresh session)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "click", "type", "key", "scroll", "wait",
                            "back", "refresh", "state", "reset",
                        ],
                    },
                    "target": {
                        "type": "string",
                        "description": "Element ref (e3) or visible text to click / type into.",
                    },
                    "text": {"type": "string", "description": "Text to type (action=type)."},
                    "key": {
                        "type": "string",
                        "description": "Key name (action=key), e.g. ArrowLeft, Space, Enter, w.",
                    },
                    "hold_ms": {"type": "integer", "description": "Hold the key this long (action=key)."},
                    "x": {"type": "integer", "description": "Pixel X for action=click (canvas games)."},
                    "y": {"type": "integer", "description": "Pixel Y for action=click (canvas games)."},
                    "amount": {
                        "type": "integer",
                        "description": "Scroll pixels (action=scroll) or milliseconds (action=wait).",
                    },
                    "enter": {"type": "boolean", "description": "Press Enter after typing."},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_look",
            "description": (
                "Take a screenshot of the open page — your eyes. The PNG is sent to the user and "
                "a vision model describes the exact screen (elements with pixel positions) so you "
                "can plan the next click or key press. Use after browser_open and after important "
                "browser_act calls, especially for games, popups, and anything visual."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "What to look for, e.g. 'what is my score and where is the start button?'",
                    },
                    "share": {
                        "type": "boolean",
                        "description": "Send the screenshot to the user too (default true). false = look silently.",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Get current weather conditions for a city or location.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "City name, e.g. 'Petaling Jaya' or 'Kuala Lumpur'.",
                    }
                },
                "required": ["location"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_python",
            "description": (
                "Execute Python 3 in an isolated sandbox and return stdout. "
                "User's uploaded files are available in './uploads/'. "
                "Installed libraries include machine learning & data science "
                "(numpy, scipy, pandas, scikit-learn / sklearn, joblib, matplotlib, Pillow) "
                "plus math, statistics, csv, sqlite3, pypdf, docx, openpyxl, pptx, bs4, "
                "and reportlab. Any files saved in the current directory (e.g. "
                "plt.savefig('plot.png'), 'model.joblib', 'predictions.csv', 'report.pdf') "
                "are automatically sent to the user in Telegram!"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Complete Python script to run."},
                    "timeout": {
                        "type": "number",
                        "description": "Optional seconds (1-60). Default 20.",
                    },
                },
                "required": ["code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_document",
            "description": (
                "Create a formatted PDF (.pdf), Word (.docx), or Excel (.xlsx) "
                "document and send it directly to the user in Telegram chat."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "format": {"type": "string", "enum": ["pdf", "docx", "xlsx"]},
                    "spec": {
                        "type": "object",
                        "description": (
                            "pdf/docx: {title, sections:[{heading, paragraphs:[], bullets:[], table:[[]]}]}. "
                            "xlsx: {title, sheets:[{name, headers:[], rows:[[]]}]}."
                        ),
                    },
                },
                "required": ["format", "spec"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_file",
            "description": (
                "Send any file (.py, .html, .md, .txt, .csv, .json, .sql, etc.) "
                "to the user in Telegram — either from new text `content` or an "
                "existing `workspace_path`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "File name to deliver, e.g. 'notes.md' or 'index.html'.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Text/code content to write into the file (omit if sending workspace_path).",
                    },
                    "workspace_path": {
                        "type": "string",
                        "description": "Existing relative path in workspace (e.g. 'uploads/report.pdf').",
                    },
                },
                "required": ["filename"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_list",
            "description": "List all uploaded and saved files in the user's persistent workspace.",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_read",
            "description": (
                "Read text from a file in the user's workspace (works on uploaded PDFs, "
                "DOCX, XLSX, PPTX, HTML, ZIPs, and code files too!). Pass `offset` to "
                "page through very large files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path, e.g. 'uploads/paper.pdf'."},
                    "offset": {
                        "type": "integer",
                        "description": "Character offset to start reading from (default 0).",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Max characters to return (default 20000, max 40000).",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_search",
            "description": (
                "Search (case-insensitive keyword or regex) inside an uploaded/saved "
                "file or across all files in the user's workspace. Ideal for finding "
                "specific questions, formulas, functions, or sections in large files."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Keyword or regex pattern to find."},
                    "path": {
                        "type": "string",
                        "description": "Optional relative file/folder path (empty = search entire workspace).",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_write",
            "description": "Save or update a text/code file in the user's persistent workspace.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path, e.g. 'notes/todo.md'."},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_delete",
            "description": "Delete a file from the user's workspace. Confirm with the user first.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_video",
            "description": (
                "Generate and send an MP4 video directly to the user in Telegram "
                "from a visual description. Call this ONCE whenever the user asks to create, render, "
                "make, or animate a video clip."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": (
                            "Visual & motion description of the scene, "
                            "camera movement, lighting, and atmosphere."
                        ),
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": (
                "Generate and send an AI image/illustration directly to the user "
                "in Telegram when the user asks in chat to draw, paint, or generate a picture/photo/logo. "
                "Call this ONCE per requested image (do not loop)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": (
                            "Detailed visual prompt describing the subject, scene, style, and lighting."
                        ),
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_reminder",
            "description": (
                "Set a reminder ONLY when the user explicitly asks to be reminded. "
                "Sends a Telegram message after `minutes`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "minutes": {
                        "type": "number",
                        "description": "Delay in minutes from now (e.g. 15).",
                    },
                    "text": {"type": "string", "description": "What to remind the user about."},
                },
                "required": ["minutes", "text"],
            },
        },
    },
]

# ── Safe scientific expression evaluator ─────────────────
_BIN_OPS: dict[type, Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Mod: operator.mod,
    ast.FloorDiv: operator.floordiv,
    ast.Pow: operator.pow,
}
_UNARY_OPS: dict[type, Callable[[Any], Any]] = {
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}
_MATH_FUNCS: dict[str, Callable[..., Any]] = {
    "sqrt": math.sqrt,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "radians": math.radians,
    "degrees": math.degrees,
    "log": math.log,
    "ln": math.log,
    "log10": math.log10,
    "log2": math.log2,
    "exp": math.exp,
    "abs": abs,
    "round": round,
    "floor": math.floor,
    "ceil": math.ceil,
    "factorial": math.factorial,
    "comb": math.comb,
    "perm": math.perm,
    "gcd": math.gcd,
}
_MATH_CONSTS: dict[str, float] = {
    "pi": math.pi,
    "e": math.e,
    "tau": math.tau,
}
_MAX_EXPR_LEN = 300
_MAX_POW_BASE = 1_000_000
_MAX_POW_EXP = 200


def safe_calculate(expression: str) -> str:
    """Evaluate a scientific math expression safely without arbitrary code execution."""
    expression = expression.strip().replace("^", "**")
    if not expression:
        raise ValueError("Empty expression.")
    if len(expression) > _MAX_EXPR_LEN:
        raise ValueError("Expression too long.")

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.Name) and node.id in _MATH_CONSTS:
            return _MATH_CONSTS[node.id]
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left, right = _eval(node.left), _eval(node.right)
            if isinstance(node.op, ast.Pow) and (
                abs(left) > _MAX_POW_BASE or abs(right) > _MAX_POW_EXP
            ):
                raise ValueError("Exponent too large.")
            return _BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in _MATH_FUNCS
            and not node.keywords
        ):
            args = [_eval(a) for a in node.args]
            return _MATH_FUNCS[node.func.id](*args)
        raise ValueError("Unsupported syntax (use run_python for complex algebra).")

    tree = ast.parse(expression, mode="eval")
    result = _eval(tree)
    if isinstance(result, float) and result.is_integer():
        result = int(result)
    return str(result)


# ── Remote lookups (Tavily + keyless DuckDuckGo + Wikipedia fallback) ──
def _opt_int(value: Any) -> int | None:
    """Coerce an optional tool argument to int (None when absent/invalid)."""
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


async def _web_search(query: str, settings: Settings) -> str:
    # 1. Paid/configured Tavily lane if present
    if settings.tavily_api_key:
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await client.post(
                    "https://api.tavily.com/search",
                    json={
                        "api_key": settings.tavily_api_key,
                        "query": query,
                        "max_results": 6,
                        "search_depth": "basic",
                    },
                )
                resp.raise_for_status()
                data = resp.json()
            results = data.get("results") or []
            if results:
                lines = []
                for item in results[:6]:
                    snippet = (item.get("content") or "")[:320].replace("\n", " ")
                    lines.append(f"- {item.get('title', 'Untitled')} — {item.get('url', '')}\n  {snippet}")
                return "\n".join(lines)
        except Exception:  # noqa: BLE001
            log.warning("Tavily failed; falling back to keyless search")

    # 2. Keyless DuckDuckGo HTML search
    lines: list[str] = []
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
        )
    }
    try:
        from bs4 import BeautifulSoup

        async with httpx.AsyncClient(timeout=20, follow_redirects=True, headers=headers) as client:
            resp = await client.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query},
            )
            if resp.status_code == 200:
                soup = BeautifulSoup(resp.text, "html.parser")
                for res in soup.select(".result")[:6]:
                    a = res.select_one(".result__a")
                    snip = res.select_one(".result__snippet")
                    if not a:
                        continue
                    title = a.get_text(" ", strip=True)
                    href = a.get("href", "")
                    if "uddg=" in href:
                        parsed = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                        href = parsed.get("uddg", [href])[0]
                    snippet = snip.get_text(" ", strip=True) if snip else ""
                    lines.append(f"- {title} — {href}\n  {snippet[:320]}")
    except Exception:  # noqa: BLE001
        log.warning("DuckDuckGo HTML search failed; trying Wikipedia")

    if lines:
        return "\n".join(lines)

    # 3. Wikipedia API fallback (great for concepts, formulas, history, definitions)
    try:
        async with httpx.AsyncClient(
            timeout=15,
            headers={"User-Agent": "ADHITHIYA-TelegramBot/1.0"},
        ) as client:
            resp = await client.get(
                "https://en.wikipedia.org/w/api.php",
                params={
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "format": "json",
                    "srlimit": 5,
                },
            )
            resp.raise_for_status()
            items = resp.json().get("query", {}).get("search", [])
        for it in items:
            title = it.get("title", "")
            snippet = re.sub(r"<[^>]+>", "", it.get("snippet", ""))
            url = f"https://en.wikipedia.org/wiki/{urllib.parse.quote(title.replace(' ', '_'))}"
            lines.append(f"- {title} — {url}\n  {snippet}")
    except Exception:  # noqa: BLE001
        pass

    return "\n".join(lines) if lines else "No web results found for that query."


async def _get_weather(location: str) -> str:
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await client.get(
            f"https://wttr.in/{location}",
            params={"format": "j1"},
            headers={"User-Agent": "telegram-ai-bot/1.0"},
        )
        resp.raise_for_status()
        data = resp.json()
    current = (data.get("current_condition") or [{}])[0]
    desc = ((current.get("weatherDesc") or [{}])[0].get("value") or "unknown").strip()
    return (
        f"Weather in {location}: {desc}, {current.get('temp_C', '?')}°C "
        f"(feels like {current.get('FeelsLikeC', '?')}°C), "
        f"humidity {current.get('humidity', '?')}%, "
        f"wind {current.get('windspeedKmph', '?')} km/h."
    )


def _get_datetime(timezone: Optional[str]) -> str:
    tz_name = timezone or "Asia/Kuala_Lumpur"
    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name)
        now = dt.datetime.now(tz)
        return now.strftime(f"%A, %d %B %Y, %H:%M (%Z) — {tz_name}")
    except Exception:  # noqa: BLE001
        now = dt.datetime.now().astimezone()
        return now.strftime("%A, %d %B %Y, %H:%M (%Z)")


# ── Dispatcher ───────────────────────────────────────────
class Toolbox:
    """Executes tool calls, given the chat context they belong to."""

    def __init__(
        self,
        settings: Settings,
        user_id: int | None = None,
        *,
        allowed_tools: set[str] | None = None,
        privacy_mode: bool = False,
    ) -> None:
        self.settings = settings
        self.user_id = user_id
        self.allowed_tools = set(allowed_tools) if allowed_tools is not None else None
        self.privacy_mode = privacy_mode
        self._workspace = None
        self._google = None
        self._images_generated: int = 0
        self._videos_generated: int = 0
        self._seen_image_prompts: set[str] = set()
        self._seen_video_prompts: set[str] = set()

    @property
    def workspace(self):
        """Lazy, per-user persistent workspace."""
        if self._workspace is None and self.user_id is not None:
            from .workspace import Workspace

            root = self.settings.workspace_dir
            if not root.is_absolute():
                root = Path.cwd() / root
            self._workspace = Workspace(root, self.user_id)
        return self._workspace

    def _user_can_use_google(self) -> bool:
        """Restrict personal Gmail/Calendar OAuth credentials strictly to bot owners."""
        if self.user_id is None:
            return False
        owners: set[int] = set(self.settings.admin_ids)
        try:
            from .deps import get_services

            owners.update(get_services().db.list_owner_ids())
        except Exception:  # noqa: BLE001
            pass
        return bool(owners) and self.user_id in owners

    @property
    def google(self):
        if not self._user_can_use_google():
            return None
        if self._google is None:
            from .google_apps import get_google_toolbox

            token = self.settings.google_token_file
            if not Path(token).is_absolute():
                token = Path.cwd() / token
            self._google = get_google_toolbox(
                Path(token), read_only=self.settings.google_read_only
            )
        return self._google

    def schemas(self) -> list[dict[str, Any]]:
        if not self.settings.tools_enabled:
            return []
        schemas = [
            schema for schema in TOOL_SCHEMAS
            if self.allowed_tools is None or schema["function"]["name"] in self.allowed_tools
        ]
        if self.user_id is None or not self.settings.workspace_enabled:
            schemas = [s for s in schemas if not s["function"]["name"].startswith("workspace_")]
        if not self.settings.browser_enabled:
            schemas = [s for s in schemas if not s["function"]["name"].startswith("browser_")]
        if self.google is not None:
            schemas.extend(self.google.schemas())
        return schemas

    async def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        send_message: Optional[Callable[[str], Awaitable[None]]] = None,
        send_document: Optional[Callable[[str, str], Awaitable[None]]] = None,
    ) -> str:
        """Run one tool call and return its result as text for the model."""
        if not self.settings.tools_enabled:
            return "Tool execution is disabled by bot configuration."
        if self.allowed_tools is not None and name not in self.allowed_tools:
            return "This tool is disabled in the current restricted mode."
        try:
            if name == "calculate":
                return safe_calculate(str(arguments.get("expression", "")))
            if name == "get_datetime":
                return _get_datetime(arguments.get("timezone"))
            if name == "get_weather":
                location = str(arguments.get("location", "")).strip()
                return await _get_weather(location) if location else "No location provided."
            if name == "web_search":
                query = str(arguments.get("query", "")).strip()
                return await _web_search(query, self.settings) if query else "No query provided."
            if name == "fetch_webpage":
                url = str(arguments.get("url", "")).strip()
                if not url.startswith(("http://", "https://")):
                    return "URL must start with http:// or https://"
                return await _fetch_webpage(url)
            if name == "browser_open":
                return await self._browser_open(arguments)
            if name == "browser_act":
                return await self._browser_act(arguments)
            if name == "browser_look":
                return await self._browser_look(arguments, send_document)
            if name == "run_python":
                return await self._run_python(arguments, send_document)
            if name == "create_document":
                return await self._create_document(arguments, send_document)
            if name == "send_file":
                return await self._send_file(arguments, send_document)
            if name == "generate_video":
                return await self._generate_video_tool(arguments, send_document)
            if name == "generate_image":
                return await self._generate_image_tool(arguments, send_document)
            if name == "set_reminder":
                return await self._set_reminder(arguments, send_message)
            if name.startswith("workspace_"):
                return await self._workspace_tool(name, arguments)
            if name.startswith(("gmail_", "calendar_")):
                if self.google is None:
                    return "Google integration is not configured on this bot."
                return await self.google.execute(name, arguments)
            return f"Unknown tool: {name}"
        except httpx.HTTPStatusError as exc:
            if self.privacy_mode:
                log.warning("Private tool %s failed with HTTP status %s", name, exc.response.status_code)
                return f"Tool '{name}' could not complete the request."
            log.warning("Tool %s HTTP error: %s", name, exc)
            return f"Tool '{name}' failed with HTTP {exc.response.status_code}."
        except Exception as exc:  # noqa: BLE001
            if self.privacy_mode:
                log.warning("Private tool %s failed (%s)", name, type(exc).__name__)
                return f"Tool '{name}' could not complete the request."
            log.exception("Tool %s failed", name)
            return f"Tool '{name}' failed: {exc}"

    async def _workspace_tool(self, name: str, arguments: dict[str, Any]) -> str:
        ws = self.workspace
        if ws is None:
            return "The persistent workspace is not enabled."
        try:
            if name == "workspace_write":
                path = ws.write(str(arguments.get("path", "")), str(arguments.get("content", "")))
                return f"Saved '{path}' to your persistent workspace."
            if name == "workspace_read":
                offset = int(arguments.get("offset", 0) or 0)
                max_chars = int(arguments.get("max_chars", 20_000) or 20_000)
                return await asyncio.to_thread(
                    ws.read, str(arguments.get("path", "")), offset, max_chars
                )
            if name == "workspace_search":
                query = str(arguments.get("query", ""))
                rel = str(arguments.get("path", "") or "")
                return await asyncio.to_thread(ws.search, query, rel)
            if name == "workspace_list":
                entries = ws.list()
                return "\n".join(entries) if entries else "(workspace is empty)"
            if name == "workspace_delete":
                path = ws.delete(str(arguments.get("path", "")))
                return f"Deleted '{path}' from your workspace."
        except ValueError as exc:
            return f"Workspace error: {exc}"
        except Exception as exc:  # noqa: BLE001
            log.exception("Workspace tool failed")
            return f"Workspace error: {exc}"
        return f"Unknown workspace tool: {name}"

    async def _run_python(
        self,
        arguments: dict[str, Any],
        send_document: Optional[Callable[[str, str], Awaitable[None]]],
    ) -> str:
        from .sandbox import cleanup, run_python, wrap_script

        code = str(arguments.get("code", ""))
        if not code.strip():
            return "No code provided."
        try:
            timeout = int(float(arguments.get("timeout", 20)))
        except (TypeError, ValueError):
            timeout = 20

        ws_root = self.workspace.root if self.workspace is not None else None
        result = await asyncio.to_thread(
            run_python,
            wrap_script(code),
            timeout,
            True,
            ws_root,
            net_mode=getattr(self.settings, "lab_network_mode", "off"),
            net_allowlist=getattr(self.settings, "lab_target_allowlist", ()) or (),
        )
        try:
            summary = result.summary()
            if result.files and send_document is not None:
                delivered: list[str] = []
                for fpath in result.files[:5]:
                    fname = os.path.basename(fpath)
                    if os.path.getsize(fpath) <= 45_000_000:
                        await send_document(fpath, fname)
                        delivered.append(fname)
                if delivered:
                    summary += f"\n\n[Delivered generated file(s) to Telegram chat: {', '.join(delivered)}]"
            if result.timed_out:
                summary += "\nHint: keep the script concise and print only what matters."
            return summary
        finally:
            cleanup(result.workdir)

    async def _create_document(
        self,
        arguments: dict[str, Any],
        send_document: Optional[Callable[[str, str], Awaitable[None]]],
    ) -> str:
        from .documents import build_docx, build_pdf, build_xlsx

        fmt = str(arguments.get("format", "pdf")).lower()
        spec = arguments.get("spec") or {}
        if not isinstance(spec, dict) or not spec:
            return "Document spec must be a non-empty object."
        if send_document is None:
            return "Document delivery is unavailable in this context."

        try:
            if fmt == "pdf":
                path = await asyncio.to_thread(build_pdf, spec)
                filename = f"{_slug(spec.get('title', 'document'))}.pdf"
            elif fmt == "docx":
                path = await asyncio.to_thread(build_docx, spec)
                filename = f"{_slug(spec.get('title', 'document'))}.docx"
            elif fmt == "xlsx":
                path = await asyncio.to_thread(build_xlsx, spec)
                filename = f"{_slug(spec.get('title', 'spreadsheet'))}.xlsx"
            else:
                return "Unsupported format — use pdf, docx, or xlsx."
        except ImportError as exc:
            return f"Document library missing on server: {exc}"
        except Exception as exc:  # noqa: BLE001
            log.exception("Document build failed")
            return f"Could not build the document: {exc}"

        await send_document(path, filename)
        return f"Document '{filename}' created and sent to the user in chat."

    async def _send_file(
        self,
        arguments: dict[str, Any],
        send_document: Optional[Callable[[str, str], Awaitable[None]]],
    ) -> str:
        if send_document is None:
            return "File delivery is unavailable in this context."

        filename = Path(str(arguments.get("filename") or "output.txt")).name
        ws_path = str(arguments.get("workspace_path") or "").strip()
        content = arguments.get("content")

        if ws_path:
            if self.workspace is None:
                return "Workspace is unavailable."
            src = self.workspace.resolve(ws_path)
            if not src.is_file():
                return f"No such workspace file: {ws_path}"
            fd, tmp = tempfile.mkstemp(prefix="adh_file_", suffix="_" + filename)
            os.close(fd)
            Path(tmp).write_bytes(src.read_bytes())
            await send_document(tmp, filename)
            return f"Sent '{filename}' from workspace to the user."

        if content is None:
            return "Provide either `content` or `workspace_path`."

        fd, tmp = tempfile.mkstemp(prefix="adh_file_", suffix="_" + filename)
        os.close(fd)
        Path(tmp).write_text(str(content), encoding="utf-8")
        if self.workspace is not None:
            try:
                self.workspace.write(f"generated/{filename}", str(content))
            except Exception:  # noqa: BLE001
                pass
        await send_document(tmp, filename)
        return f"Created and sent '{filename}' to the user in chat."

    # ── Browser "eyes" (open sites, interact, screenshot + vision) ──

    def _browser_guard(self) -> str | None:
        if not self.settings.browser_enabled:
            return "Browser tools are disabled on this bot (BROWSER_ENABLED=off)."
        return None

    async def _browser_open(self, arguments: dict[str, Any]) -> str:
        if (disabled := self._browser_guard()) is not None:
            return disabled
        url = str(arguments.get("url", "")).strip()
        if not url:
            return "No URL provided."
        if not url.startswith(("http://", "https://")):
            if "." not in url:
                return "URL must start with http:// or https://"
            url = "https://" + url  # perchance.org → https://perchance.org
        try:
            state = await browser.open_url(url)
        except browser.BrowserError as exc:
            return str(exc)
        except ValueError as exc:  # anti-SSRF validator
            return f"Cannot open that URL: {exc}"
        except Exception as exc:  # noqa: BLE001
            log.exception("browser_open failed")
            return f"Browser failed to open the page: {exc}"
        return browser.format_state(state)

    async def _browser_act(self, arguments: dict[str, Any]) -> str:
        if (disabled := self._browser_guard()) is not None:
            return disabled
        action = str(arguments.get("action", "")).strip()
        try:
            state, note = await browser.act(
                action,
                target=str(arguments.get("target") or "") or None,
                text=str(arguments.get("text") or "") or None,
                key=str(arguments.get("key") or "") or None,
                hold_ms=_opt_int(arguments.get("hold_ms")),
                x=_opt_int(arguments.get("x")),
                y=_opt_int(arguments.get("y")),
                amount=_opt_int(arguments.get("amount")),
                enter=bool(arguments.get("enter", False)),
            )
        except browser.BrowserError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001
            log.exception("browser_act failed")
            return f"Browser action failed: {exc}"
        if state is None:
            return note or "Done."
        return browser.format_state(state, note=note)

    async def _browser_look(
        self,
        arguments: dict[str, Any],
        send_document: Optional[Callable[[str, str], Awaitable[None]]],
    ) -> str:
        if (disabled := self._browser_guard()) is not None:
            return disabled
        question = str(arguments.get("question", "")).strip()
        share = bool(arguments.get("share", True))
        try:
            png = await browser.screenshot()
        except browser.BrowserError as exc:
            return str(exc)
        except Exception as exc:  # noqa: BLE001
            log.exception("browser_look screenshot failed")
            return f"Could not take a screenshot: {exc}"

        shared = False
        if share and send_document is not None and png:
            fd, path = tempfile.mkstemp(prefix="screen_", suffix=".png")
            os.close(fd)
            try:
                Path(path).write_bytes(png)
                await send_document(path, f"screen_{int(time.time())}.png")
                shared = True
            except Exception:  # noqa: BLE001 — never fail the look over delivery
                log.warning("Could not send screenshot to the user", exc_info=True)
            finally:
                Path(path).unlink(missing_ok=True)

        from .deps import get_services

        data_url = "data:image/png;base64," + base64.b64encode(png or b"").decode("ascii")
        prompt = (
            "This is a live screenshot of a headless web browser (1280x720 viewport). "
            "Describe exactly what is on screen: the page/game state, key elements with "
            "approximate pixel coordinates (x,y) so I can click them, any popups/errors, "
            "and what to do next to make progress."
        )
        if question:
            prompt += f" Focus: {question}"
        try:
            description = await get_services().ai.chat("", [], prompt, image_data_url=data_url)
        except Exception as exc:  # noqa: BLE001
            description = f"(vision description unavailable: {exc})"
        where = "sent to the user" if shared else "captured (not shared)"
        return f"Screenshot {where}.\n\nVision: {description}"

    async def _generate_video_tool(
        self,
        arguments: dict[str, Any],
        send_document: Optional[Callable[[str, str], Awaitable[None]]],
    ) -> str:
        prompt = str(arguments.get("prompt", "")).strip()
        if not prompt:
            return "No video prompt provided."
        if send_document is None:
            return "Video delivery is unavailable in this context."

        norm_key = re.sub(r"\s+", " ", prompt.lower()).strip()
        if norm_key in self._seen_video_prompts:
            return (
                "That video was already generated and delivered in this turn. "
                "Do not call generate_video again; reply to the user now."
            )
        if self._videos_generated >= 1:
            return (
                "Reached the limit of 1 generated video per message. "
                "Stop calling generate_video and reply to the user now."
            )

        from .ai import AIError
        from .deps import get_services

        services = get_services()
        if self.user_id is not None and self.settings.daily_image_limit > 0:
            used = services.db.daily_count(self.user_id, "image")
            if used >= self.settings.daily_image_limit:
                return f"Daily media limit ({self.settings.daily_image_limit}) reached for today."

        try:
            mp4_bytes = await services.ai.generate_video(prompt)
        except AIError as exc:
            return f"Video generation refused: {exc} Do not retry."

        self._seen_video_prompts.add(norm_key)
        self._videos_generated += 1
        if self.user_id is not None:
            try:
                services.db.add_daily_usage(self.user_id, "video", 1)
            except Exception:  # noqa: BLE001
                pass
        filename = f"{_slug(prompt[:40])}.mp4"
        fd, tmp_path = tempfile.mkstemp(prefix="adhithiya_vid_", suffix=".mp4")
        os.close(fd)
        try:
            Path(tmp_path).write_bytes(mp4_bytes)
            await send_document(tmp_path, filename)
        finally:
            Path(tmp_path).unlink(missing_ok=True)
        return f"Generated and sent MP4 video '{filename}' ({len(mp4_bytes) // 1024} KB) to the user."

    async def _generate_image_tool(
        self,
        arguments: dict[str, Any],
        send_document: Optional[Callable[[str, str], Awaitable[None]]],
    ) -> str:
        prompt = str(arguments.get("prompt", "")).strip()
        if not prompt:
            return "No image prompt provided."
        if send_document is None:
            return "Image delivery is unavailable in this context."

        norm_key = re.sub(r"\s+", " ", prompt.lower()).strip()
        if norm_key in self._seen_image_prompts:
            return (
                "That image was already generated and sent to the user in this turn. "
                "Do not call generate_image again; reply to the user now."
            )
        if self._images_generated >= self.settings.max_images_per_request:
            return (
                f"Reached the limit of {self.settings.max_images_per_request} generated images for this message. "
                "Stop calling generate_image and reply to the user now."
            )

        from .ai import AIError
        from .deps import get_services

        services = get_services()
        if self.user_id is not None and self.settings.daily_image_limit > 0:
            used = services.db.daily_count(self.user_id, "image")
            if used >= self.settings.daily_image_limit:
                return f"Daily image limit ({self.settings.daily_image_limit}) reached for today."

        try:
            images = await services.ai.generate_image(prompt, count=1)
        except AIError as exc:
            return f"Image generation refused: {exc} Do not retry."

        self._seen_image_prompts.add(norm_key)
        self._images_generated += 1
        if self.user_id is not None:
            try:
                services.db.bump_counter(self.user_id, "image_count")
                services.db.add_daily_usage(self.user_id, "image", 1)
            except Exception:  # noqa: BLE001
                pass
        filename = f"{_slug(prompt[:40])}.jpg"
        fd, tmp_path = tempfile.mkstemp(prefix="adhithiya_img_", suffix=".jpg")
        os.close(fd)
        try:
            Path(tmp_path).write_bytes(images[0])
            await send_document(tmp_path, filename)
        finally:
            Path(tmp_path).unlink(missing_ok=True)
        return f"Generated and sent image '{filename}' to the user."

    async def _set_reminder(
        self,
        arguments: dict[str, Any],
        send_message: Optional[Callable[[str], Awaitable[None]]],
    ) -> str:
        try:
            minutes = float(arguments.get("minutes", 0))
        except (TypeError, ValueError):
            return "Invalid delay."
        text = str(arguments.get("text", "")).strip()
        if minutes <= 0 or minutes > 60 * 24 * 30:
            return "Delay must be between 1 minute and 30 days."
        if not text:
            return "No reminder text provided."
        if send_message is None:
            return "Reminders are unavailable in this context."

        title = self.settings.user_title or "boss"

        async def _fire() -> None:
            await asyncio.sleep(minutes * 60)
            try:
                await send_message(f"⏰ *Reminder*, {title}: {text}")
            except Exception:  # noqa: BLE001
                log.exception("Could not deliver reminder")

        asyncio.create_task(_fire())  # noqa: RUF006
        if minutes >= 1:
            return f"Reminder set for {minutes:g} minutes from now."
        return f"Reminder set for {int(minutes * 60)} seconds from now."


MAX_FETCH_BYTES = 10 * 1024 * 1024  # 10 MB response cap
MAX_FETCH_REDIRECTS = 5


def _check_ip_is_public(ip_str: str) -> None:
    ip = ipaddress.ip_address(ip_str)
    mapped = getattr(ip, "ipv4_mapped", None)
    targets = (ip, mapped) if mapped is not None else (ip,)
    for addr in targets:
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        ):
            raise ValueError(f"Blocked non-public network address: {ip_str}")


def validate_public_url(url: str) -> str:
    """Validate that `url` uses http(s) and resolves exclusively to public routable IPs (anti-SSRF)."""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("URL must start with http:// or https://")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ValueError("URL is missing a hostname.")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ValueError("Blocked internal hostname.")

    # Direct IP literal check before DNS lookup
    try:
        _check_ip_is_public(host)
        return url.strip()
    except ValueError as exc:
        if "Blocked non-public" in str(exc):
            raise

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"Could not resolve hostname '{host}': {exc}") from exc

    if not infos:
        raise ValueError(f"Could not resolve hostname '{host}'.")

    for info in infos:
        sockaddr = info[4]
        if sockaddr and isinstance(sockaddr[0], str):
            _check_ip_is_public(sockaddr[0])
    return url.strip()


async def _fetch_webpage(url: str) -> str:
    """Fetch a public URL (HTML, plain text, JSON, or online PDF) safely with SSRF & size guards."""
    current_url = await asyncio.to_thread(validate_public_url, url)

    async with httpx.AsyncClient(
        timeout=30,
        follow_redirects=False,
        headers={"User-Agent": "Mozilla/5.0 (compatible; ADHITHIYA-bot/2.1)"},
    ) as client:
        content_bytes = b""
        content_type = ""
        for _hop in range(MAX_FETCH_REDIRECTS + 1):
            async with client.stream("GET", current_url) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    loc = resp.headers.get("location")
                    if not loc:
                        raise ValueError("Redirect response missing Location header.")
                    next_url = urllib.parse.urljoin(current_url, loc)
                    current_url = await asyncio.to_thread(validate_public_url, next_url)
                    continue

                resp.raise_for_status()
                content_type = (resp.headers.get("content-type") or "").lower()
                chunks: list[bytes] = []
                received = 0
                async for chunk in resp.aiter_bytes():
                    received += len(chunk)
                    if received > MAX_FETCH_BYTES:
                        raise ValueError("Remote response exceeds 10 MB safety limit.")
                    chunks.append(chunk)
                content_bytes = b"".join(chunks)
                break
        else:
            raise ValueError("Too many HTTP redirects.")

    if "application/pdf" in content_type or current_url.lower().split("?", 1)[0].endswith(".pdf"):
        from .file_reader import extract_file

        extracted = extract_file(content_bytes, "remote.pdf", "application/pdf")
        return extracted.full_text[:18_000] or "PDF returned no selectable text."

    decoded_text = content_bytes.decode("utf-8", errors="replace")
    if "application/json" in content_type:
        return decoded_text[:15_000]

    if "text/" not in content_type and "xml" not in content_type:
        return f"Unsupported content type: {content_type or 'unknown'}"
    raw_html = decoded_text

    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(raw_html, "html.parser")
        for tag in soup(["script", "style", "noscript", "svg", "head"]):
            tag.decompose()
        text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    except Exception:  # noqa: BLE001
        text = re.sub(r"(?s)<[^>]+>", " ", raw_html)
        text = re.sub(r"\s+", " ", text).strip()

    return text[:15_000] if text else "The page returned no readable text."


def _slug(text: Any) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")
    return s[:60] or "document"


def parse_arguments(raw: str) -> dict[str, Any]:
    """Parse a tool-call arguments JSON string defensively."""
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}
