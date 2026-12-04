"""LLM tool-calling: real actions the assistant can take.

The model sees these tools as OpenAI function schemas and decides when to call
them. All implementations are sandboxed to the bot process: no shell, no file
system access outside the project, no arbitrary code execution.
"""
from __future__ import annotations

import ast
import asyncio
import datetime as dt
import json
import logging
import operator
import re
from typing import Any, Awaitable, Callable, Optional

import httpx

from .config import Settings
from pathlib import Path

log = logging.getLogger(__name__)

MAX_ROUNDS = 4  # max tool-call rounds per user message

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
                        "description": "IANA timezone, e.g. Asia/Kuala_Lumpur or Europe/London.",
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
                "Evaluate a mathematical expression exactly (arithmetic, percentages, "
                "powers, parentheses). Use instead of mental math for precise results."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "expression": {
                        "type": "string",
                        "description": "Python-style math expression, e.g. (1250 * 1.08) / 3.",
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
                "Search the web for current information (news, prices, facts after "
                "your training cut-off). Returns titles, URLs and snippets."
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
            "name": "get_weather",
            "description": "Get current weather conditions for a city or location.",
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "City name, e.g. 'Kuala Lumpur' or 'London, UK'.",
                    }
                },
                "required": ["location"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_webpage",
            "description": (
                "Fetch a web page and return its readable text. Use after web_search "
                "to read an article in full, or when the user gives you a URL."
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
            "name": "run_python",
            "description": (
                "Execute Python in an isolated sandbox and return stdout. Use for "
                "calculations over data, parsing, string processing, generating charts "
                "or files. No network, no inherited secrets; 10s limit. Print your result."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string", "description": "Complete Python script to run."},
                    "timeout": {
                        "type": "number",
                        "description": "Optional seconds (1-30). Default 10.",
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
                "Create a real document file and send it to the user in chat. "
                "Use for reports, letters, plans (.docx) and spreadsheets (.xlsx)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "format": {"type": "string", "enum": ["docx", "xlsx"]},
                    "spec": {
                        "type": "object",
                        "description": (
                            "docx: {title, sections:[{heading, paragraphs:[], bullets:[], table:[[]]}]}. "
                            "xlsx: {sheets:[{name, headers:[], rows:[[]]}]}."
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
            "name": "workspace_write",
            "description": (
                "Save a text file in the user's persistent workspace (survives across "
                "chats). Use to keep notes, drafts, lists or generated content."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative path, e.g. notes/todo.md"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "workspace_read",
            "description": "Read a file from the user's persistent workspace.",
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
            "name": "workspace_list",
            "description": "List all files in the user's persistent workspace.",
            "parameters": {"type": "object", "properties": {}, "required": []},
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
            "name": "set_reminder",
            "description": (
                "Set a reminder. The bot sends a Telegram message after the delay. "
                "Use when the user says 'remind me…'."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "minutes": {
                        "type": "number",
                        "description": "Delay in minutes from now (e.g. 10).",
                    },
                    "text": {"type": "string", "description": "What to remind the user about."},
                },
                "required": ["minutes", "text"],
            },
        },
    },
]

# ── Safe expression evaluator ────────────────────────────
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
_MAX_EXPR_LEN = 200
_MAX_POW_BASE = 1_000_000
_MAX_POW_EXP = 100


def safe_calculate(expression: str) -> str:
    """Evaluate a math expression without arbitrary code execution."""
    expression = expression.strip()
    if not expression:
        raise ValueError("Empty expression.")
    if len(expression) > _MAX_EXPR_LEN:
        raise ValueError("Expression too long.")

    def _eval(node: ast.AST) -> float:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            left, right = _eval(node.left), _eval(node.right)
            if isinstance(node.op, ast.Pow) and (
                abs(left) > _MAX_POW_BASE or abs(right) > _MAX_POW_EXP
            ):
                raise ValueError("Exponent too large.")
            return _BIN_OPS[type(node.op)](left, right)
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_eval(node.operand))
        raise ValueError("Unsupported syntax.")

    tree = ast.parse(expression, mode="eval")
    result = _eval(tree)
    if isinstance(result, float) and result.is_integer():
        result = int(result)
    return str(result)


# ── Remote lookups ───────────────────────────────────────
async def _web_search(query: str, settings: Settings) -> str:
    if not settings.tavily_api_key:
        return (
            "web_search is not configured (no TAVILY_API_KEY set). "
            "Tell the user to add a Tavily key to enable web search."
        )
    async with httpx.AsyncClient(timeout=25) as client:
        resp = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": settings.tavily_api_key,
                "query": query,
                "max_results": 5,
                "search_depth": "basic",
            },
        )
        resp.raise_for_status()
        data = resp.json()
    results = data.get("results") or []
    if not results:
        return "No results found."
    lines: list[str] = []
    for item in results[:5]:
        snippet = (item.get("content") or "")[:300].replace("\n", " ")
        lines.append(f"- {item.get('title', 'Untitled')} — {item.get('url', '')}\n  {snippet}")
    return "\n".join(lines)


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
    if timezone:
        try:
            from zoneinfo import ZoneInfo

            tz = ZoneInfo(timezone)
            now = dt.datetime.now(tz)
            return now.strftime(f"%A, %d %B %Y, %H:%M (%Z) — {timezone}")
        except Exception:  # noqa: BLE001 - fall back to server time
            pass
    now = dt.datetime.now().astimezone()
    return now.strftime("%A, %d %B %Y, %H:%M (%Z)")


# ── Dispatcher ───────────────────────────────────────────
class Toolbox:
    """Executes tool calls, given the chat context they belong to."""

    def __init__(self, settings: Settings, user_id: int | None = None) -> None:
        self.settings = settings
        self.user_id = user_id
        self._workspace = None
        self._google = None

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

    @property
    def google(self):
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
        schemas = list(TOOL_SCHEMAS)
        if not self.settings.tavily_api_key:
            schemas = [s for s in schemas if s["function"]["name"] != "web_search"]
        if self.user_id is None or not self.settings.workspace_enabled:
            schemas = [s for s in schemas if not s["function"]["name"].startswith("workspace_")]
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
        try:
            if name == "calculate":
                return safe_calculate(str(arguments.get("expression", "")))
            if name == "get_datetime":
                return _get_datetime(arguments.get("timezone"))
            if name == "get_weather":
                location = str(arguments.get("location", "")).strip()
                if not location:
                    return "No location provided."
                return await _get_weather(location)
            if name == "web_search":
                query = str(arguments.get("query", "")).strip()
                if not query:
                    return "No query provided."
                return await _web_search(query, self.settings)
            if name == "fetch_webpage":
                url = str(arguments.get("url", "")).strip()
                if not url.startswith(("http://", "https://")):
                    return "URL must start with http:// or https://"
                return await _fetch_webpage(url)
            if name == "run_python":
                return await self._run_python(arguments)
            if name == "create_document":
                return await self._create_document(arguments, send_document)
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
            log.warning("Tool %s HTTP error: %s", name, exc)
            return f"Tool '{name}' failed with HTTP {exc.response.status_code}."
        except Exception as exc:  # noqa: BLE001 - report, don't crash the chat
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
                return await asyncio.to_thread(ws.read, str(arguments.get("path", "")))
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

    async def _run_python(self, arguments: dict[str, Any]) -> str:
        from .sandbox import run_python, wrap_script

        code = str(arguments.get("code", ""))
        if not code.strip():
            return "No code provided."
        try:
            timeout = int(float(arguments.get("timeout", 10)))
        except (TypeError, ValueError):
            timeout = 10
        result = await asyncio.to_thread(run_python, wrap_script(code), timeout)
        summary = result.summary()
        if result.timed_out:
            summary += "\nHint: keep the script short and print only what matters."
        return summary

    async def _create_document(
        self,
        arguments: dict[str, Any],
        send_document: Optional[Callable[[str, str], Awaitable[None]]],
    ) -> str:
        from .documents import build_docx, build_xlsx

        fmt = str(arguments.get("format", "docx")).lower()
        spec = arguments.get("spec") or {}
        if not isinstance(spec, dict) or not spec:
            return "Document spec must be a non-empty object."
        if send_document is None:
            return "Document delivery is unavailable in this context."

        try:
            if fmt == "docx":
                path = await asyncio.to_thread(build_docx, spec)
                filename = f"{_slug(spec.get('title', 'document'))}.docx"
            elif fmt == "xlsx":
                path = await asyncio.to_thread(build_xlsx, spec)
                filename = f"{_slug(spec.get('title', 'spreadsheet'))}.xlsx"
            else:
                return "Unsupported format — use docx or xlsx."
        except ImportError:
            return "Document libraries are not installed on the server."
        except Exception as exc:  # noqa: BLE001
            log.exception("Document build failed")
            return f"Could not build the document: {exc}"

        await send_document(path, filename)
        return f"Document '{filename}' created and sent to the user in chat."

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

        async def _fire() -> None:
            await asyncio.sleep(minutes * 60)
            try:
                await send_message(f"⏰ *Reminder*, sir: {text}")
            except Exception:  # noqa: BLE001
                log.exception("Could not deliver reminder")

        asyncio.create_task(_fire())  # noqa: RUF006 - fire-and-forget by design
        if minutes >= 1:
            return f"Reminder set for {minutes:g} minutes from now."
        return f"Reminder set for {int(minutes * 60)} seconds from now."


async def _fetch_webpage(url: str) -> str:
    """Fetch a URL and reduce it to readable text."""
    async with httpx.AsyncClient(
        timeout=25,
        follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (compatible; JARVIS-bot/1.0)"},
    ) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        if "text/html" not in content_type and "text/plain" not in content_type:
            return f"Unsupported content type: {content_type or 'unknown'}"
        html = resp.text

    html = re.sub(r"(?is)<(script|style|noscript|svg|head)[^>]*>.*?</\1>", " ", html)
    html = re.sub(r"(?is)<br\s*/?>", "\n", html)
    html = re.sub(r"(?is)</(p|div|li|h[1-6]|tr)>", "\n", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = (
        text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
        .replace("&quot;", '"').replace("&#39;", "'").replace("&nbsp;", " ")
    )
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return text[:8000] if text else "The page returned no readable text."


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
