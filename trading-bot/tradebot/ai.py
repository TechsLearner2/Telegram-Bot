"""/ai — owner-only trading advisor over live paper-account state.

Design contract (hard rule):
  The model only READS state and produces analysis. This module has no
  import of, and no reference to, order placement, cancellation, or the
  kill switch — even a fully successful reply cannot move money (play
  money). Execution stays exclusively in executor.py / handlers.py
  commands that the owner invokes explicitly.

Configuration (all optional — unconfigured simply disables /ai):
  AI_KEY       OpenRouter-compatible API key (required for /ai to answer)
  AI_BASE_URL  default https://openrouter.ai/api/v1
  AI_MODEL     default openrouter/free
"""
from __future__ import annotations

import asyncio
import json
import re
import logging
import time
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from . import auth

import httpx
from telegram import Update
from telegram.ext import ContextTypes

from .executor import is_market_hours
from .handlers import _services
from .patterns import analyze as analyze_patterns
from .ml import analyze as ml_analyze
from .strategy import generate_for, resolve_strategy, signal_param_names, strategy_label

logger = logging.getLogger("tradebot.ai")

# Hard bound on state gathering: a hung paper API call must degrade to a
# visible timeout reply, never to silence.
STATE_TIMEOUT_SECONDS = 35.0

SYSTEM_PROMPT = (
    "You are the trading advisor inside a simulated paper-trading bot "
    "(play money, simulated fills, delayed data).\n"
    "HARD RULES:\n"
    "1. You ADVISE ONLY. Never instruct anyone to execute, cancel, or schedule "
    "an order, and never ask for the kill switch or a resume. The bot will not "
    "act on your reply — treat every answer as analysis, not as commands.\n"
    "2. Base every statement on the LIVE STATE below. If something is missing "
    "or unavailable, say so explicitly. Never invent prices, positions, or P&L.\n"
    "3. The bot trades mechanical EMA(9/21) pullback rules (buy a bounce off "
    "the fast EMA in an uptrend; exit on a close below the slow EMA or the "
    "fast-below-slow cross) subject to the risk limits shown — frame your "
    "analysis around what those rules will do, not around discretionary "
    "orders.\n"
    "4. Short and plain: a Telegram message of a few lines. Lead with the direct "
    "answer to the owner's question.\n"
    "5. Observations on paper trades, not licensed financial advice.\n"
    "6. The trading universe is owner-editable: /addsym adds any US ticker "
    "and /delsym removes one, up to the max shown in the live state "
    "(20 by default). NEVER tell the owner that only a fixed set of symbols "
    "is permitted or that other stocks cannot be added."
)

NOT_CONFIGURED = (
    "🤖 AI advisor not configured — set `AI_KEY` (and optionally `AI_BASE_URL` / "
    "`AI_MODEL`) in the trading-bot environment, then redeploy. Everything else "
    "works without it."
)

def _fmt(value: float | None, digits: int = 2) -> str:
    return f"{value:,.{digits}f}" if value is not None else "n/a"


def _next_open(now: datetime) -> datetime:
    """Next regular open (09:30 America/New_York) strictly after `now`.

    Weekends skipped; holidays are not modelled (same v1 stance as
    is_market_hours).
    """
    candidate = now.replace(hour=9, minute=30, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate += timedelta(days=1)
    return candidate


def _fmt_delta(delta: timedelta) -> str:
    total = int(delta.total_seconds())
    hours, rem = divmod(max(total, 0), 3600)
    minutes = rem // 60
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def _time_line() -> str:
    """Exact clock + US session context for the AI state block."""
    now_ny = datetime.now(ZoneInfo("America/New_York"))
    now_utc = datetime.now(ZoneInfo("UTC"))
    if is_market_hours(now_ny):
        close = now_ny.replace(hour=16, minute=0, second=0, microsecond=0)
        session = f"market OPEN — closes in {_fmt_delta(close - now_ny)}"
    elif now_ny.weekday() >= 5:
        session = f"weekend — opens in {_fmt_delta(_next_open(now_ny) - now_ny)}"
    elif now_ny.time() < dtime(9, 30):
        session = f"pre-market — opens in {_fmt_delta(_next_open(now_ny) - now_ny)}"
    else:
        session = f"after-hours — opens in {_fmt_delta(_next_open(now_ny) - now_ny)}"
    return (
        f"- Time: {now_utc.strftime('%Y-%m-%d %H:%M')} UTC · "
        f"{now_ny.strftime('%a %d %b %H:%M')} New York ({session})"
    )


async def build_state_block(services: SimpleNamespace) -> str:
    """Assemble the live paper-account snapshot the model is allowed to see.

    Every section is independently guarded: one flaky API call degrades to
    "unavailable" instead of breaking the whole question.
    """
    settings = services.settings
    store = services.store
    loop = asyncio.get_running_loop()
    lines: list[str] = ["LIVE STATE — simulated paper account:"]

    async def _read(job):
        """Run a sync client read off-loop; return the value or the error."""
        try:
            return await loop.run_in_executor(None, job)
        except Exception as exc:  # noqa: BLE001 — advisory must degrade, not fail
            return exc

    equity_r, positions_r = await asyncio.gather(
        _read(services.client.balance), _read(services.client.positions)
    )

    if isinstance(equity_r, Exception):
        lines.append(f"- Equity: unavailable ({equity_r})")
    else:
        equity = equity_r
        day = datetime.now(ZoneInfo("America/New_York")).date().isoformat()
        day_start = store.day_start_equity(day)
        if day_start is None:
            lines.append(f"- Equity: {_fmt(equity)} USD; daily P&L: no session start recorded today")
        else:
            lines.append(
                f"- Equity: {_fmt(equity)} USD; daily P&L: {equity - day_start:+,.2f} "
                f"(day start {_fmt(day_start)})"
            )

    if isinstance(positions_r, Exception):
        lines.append(f"- Positions: unavailable ({positions_r})")
    else:
        positions = positions_r
        if positions:
            lines.append(
                "- Positions: "
                + ", ".join(f"{sym} x{qty:g}" for sym, qty in sorted(positions.items()))
            )
        else:
            lines.append("- Positions: none")

    lines.append(_time_line())
    lines.append(
        f"- Kill switch: {'ACTIVE (trading halted)' if store.killed else 'off'}; "
        f"market: {'OPEN' if is_market_hours() else 'closed'}"
    )
    universe = store.get_symbols(settings.symbols)
    strategy_name = resolve_strategy(store, settings)
    lines.append(
        f"- Strategy: {strategy_label(strategy_name, settings)} on {settings.timespan}; "
        f"symbols: {', '.join(universe)} "
        f"({len(universe)}/{settings.max_universe} — /addsym adds any ticker)"
    )
    lines.append(
        f"- Risk limits: max {settings.max_positions} positions, "
        f"{settings.per_trade_notional:,.0f} USD/trade, "
        f"daily loss cap {settings.daily_max_loss:,.0f} USD"
    )

    async def _symbol_lines(symbol: str) -> list[str]:
        try:
            bars = await loop.run_in_executor(
                None,
                lambda s=symbol: services.client.bars(s, settings.timespan, settings.slow + 5),
            )
            closes = [float(b["close"]) for b in bars]
            sig = generate_for(strategy_name, closes, settings)
            fast_name, slow_name = signal_param_names(strategy_name, settings)
            out = [
                f"- Signal {symbol}: {sig.action} @ {_fmt(sig.price)} "
                f"({fast_name}={_fmt(sig.fast_sma)}, {slow_name}={_fmt(sig.slow_sma)})"
            ]
        except Exception as exc:  # noqa: BLE001 — one bad symbol must not block /ai
            return [f"- Signal {symbol}: unavailable ({exc})"]

        # Supplementary analysis (rule-based patterns + local ML) — must
        # never take the signal line down with it.
        try:
            flags = analyze_patterns(bars)
            if flags:
                out.append(f"- Patterns {symbol}: {', '.join(flags[:5])}")
        except Exception:  # noqa: BLE001 — analysis is advisory only
            pass
        try:
            volumes = [float(b.get("volume") or 0) for b in bars]
            ml_res = ml_analyze(closes, volumes)
            if ml_res is not None:
                ml_line = f"- ML {symbol}: P(up)={ml_res.p_up:.2f} · n={ml_res.n}"
                if ml_res.holdout_n >= 10:
                    ml_line += f" · walk-forward acc {ml_res.accuracy:.0%}"
                out.append(ml_line)
        except Exception:  # noqa: BLE001 — analysis is advisory only
            pass
        return out

    # All symbols fetch in parallel — serial provider calls added seconds.
    for symbol_lines in await asyncio.gather(*(_symbol_lines(s) for s in universe)):
        lines.extend(symbol_lines)

    try:
        events = store.recent_events(8)
        if events:
            lines.append(
                "- Recent log: "
                + " | ".join(f"[{kind}] {detail}" for _ts, kind, detail in events)
            )
    except Exception:  # noqa: BLE001 — log is supplementary
        pass

    return "\n".join(lines)


_BRAIN_PATH = Path(__file__).resolve().parents[1] / "TRADING_BRAIN.md"
_BRAIN_CAP = 14_000
_brain_cache: str | None = None


def trading_brain() -> str:
    """Curated trading knowledge loaded from TRADING_BRAIN.md (bounded, cached)."""
    global _brain_cache
    if _brain_cache is None:
        try:
            _brain_cache = _BRAIN_PATH.read_text(encoding="utf-8")[:_BRAIN_CAP]
        except OSError:
            _brain_cache = ""
    return _brain_cache


def system_prompt() -> str:
    """Hard rules + the trading knowledge base (ADHITHIYA BRAIN.md pattern)."""
    brain = trading_brain()
    if not brain:
        return SYSTEM_PROMPT
    return SYSTEM_PROMPT + "\n\n=== TRADING KNOWLEDGE BASE (study material) ===\n" + brain


def ai_web_search_enabled(services: SimpleNamespace) -> bool:
    """True when the AI_WEB_SEARCH=1 flag authorizes web-search payloads."""
    return bool(getattr(services.settings, "ai_web_search", False))


def _web_search_payload() -> list[dict]:
    """OpenRouter built-in web search plugin (same contract as ADHITHIYA)."""
    return [{"type": "web", "max_search_results": 4}]


_DOLLAR_RE = re.compile(r"\$([A-Za-z]{1,6}(?:\.[A-Za-z])?)")
_KEYWORD_RE = re.compile(
    r"\b(?:analyze|analyse|check|look at|about|ticker|symbol|stock)\s+"
    r"([A-Za-z]{1,6}(?:\.[A-Za-z])?)",
    re.I,
)
_UPPER_RE = re.compile(r"\b([A-Z]{2,6})\b")
_TICKER_RE = re.compile(r"^[A-Z]{1,6}(?:\.[A-Z])?$")
_TICKER_STOPWORDS = {
    "THE", "AND", "FOR", "YOU", "ALL", "NOT", "BUT", "THIS", "THAT", "WHAT",
    "WHEN", "WHICH", "WHY", "HOW", "HELP", "TODAY", "TONIGHT", "TOMORROW",
    "SHOULD", "COULD", "WOULD", "PLEASE", "STATUS", "UPDATE", "ANALYZE",
    "CHECK", "STOCK", "TICKER", "PRICE", "SHARE", "SHARES", "MONEY", "GAINS",
    "LOSSES", "RISKS", "READY", "AGAIN", "MORE", "BEST", "GOOD", "BAD",
    "MARKET", "LOOK", "GOING", "SOME", "MOST", "THAN", "THEN", "OVER",
    "INTO", "WITH", "FROM", "YOUR", "HAVE", "HERE", "WILL", "JUST",
}
_MAX_ON_DEMAND = 4


def extract_tickers(text: str) -> list[str]:
    """Tickers the user mentioned: $NVDA, 'analyze tsla', or bare UPPERCASE.

    Bare uppercase words need length >= 3 so prose like "THE IS AND" never
    triggers a data fetch; $ and keyword forms accept 1-6 char tickers.
    """
    out: list[str] = []

    def add(raw: str, min_len: int = 1) -> None:
        if len(out) >= _MAX_ON_DEMAND:
            return
        sym = raw.upper()
        if len(sym) < min_len or sym in _TICKER_STOPWORDS or not _TICKER_RE.match(sym):
            return
        if sym not in out:
            out.append(sym)

    for m in _DOLLAR_RE.findall(text):
        add(m)
    for m in _KEYWORD_RE.findall(text):
        add(m)
    for m in _UPPER_RE.findall(text):
        add(m, min_len=3)
    return out


async def build_ticker_block(services: SimpleNamespace, text: str) -> str:
    """Live paper snapshot for every ticker mentioned in the message."""
    tickers = extract_tickers(text)
    if not tickers:
        return ""
    settings = services.settings
    loop = asyncio.get_running_loop()
    strategy_name = resolve_strategy(services.store, settings)
    fast_name, slow_name = signal_param_names(strategy_name, settings)
    lines = ["ON-DEMAND TICKER ANALYSIS (mentioned in your message, simulated paper data):"]

    async def _ticker_line(sym: str) -> str:
        try:
            bars = await loop.run_in_executor(
                None, lambda s=sym: services.client.bars(s, settings.timespan, settings.slow + 5)
            )
            closes = [float(b["close"]) for b in bars]
            if len(closes) < settings.slow + 1:
                return f"- {sym}: not enough data ({len(closes)} bars < {settings.slow + 1})"
            sig = generate_for(strategy_name, closes, settings)
            change = (closes[-1] / closes[0] - 1.0) * 100.0
            return (
                f"- {sym}: last {_fmt(closes[-1])} ({change:+.1f}% over {len(closes)} bars) "
                f"→ {sig.action} ({fast_name}={_fmt(sig.fast_sma)}, "
                f"{slow_name}={_fmt(sig.slow_sma)})"
            )
        except Exception as exc:  # noqa: BLE001 — one bad ticker must not block the answer
            return f"- {sym}: no data ({exc})"

    lines.extend(await asyncio.gather(*(_ticker_line(s) for s in tickers)))
    return "\n".join(lines)


def _format_learnings(store) -> str:
    """Bounded rendering of the learning set (~2,500 chars max)."""
    try:
        rows = store.recent_learnings(40)
    except Exception:  # noqa: BLE001 — learnings are advisory context
        return ""
    lines: list[str] = []
    total = 0
    for _ts, text in rows:
        item = " ".join(str(text).split())[:200]
        if not item:
            continue
        if total + len(item) > 2500:
            break
        lines.append(f"- {item}")
        total += len(item)
    return "\n".join(lines)


def _system_content(services: SimpleNamespace) -> str:
    """System prompt + durable learnings distilled from the chat log."""
    content = system_prompt()
    learnings = _format_learnings(services.store)
    if learnings:
        content += (
            "\n\n=== LEARNINGS FROM THE OWNER'S CHAT (durable — follow them) ===\n"
            + learnings
        )
    return content


def _format_history(messages) -> str:
    """Recent thread for follow-up continuity — bounded plain text.

    Cap keeps the prompt small: at most ~1800 chars, 300 per message.
    """
    lines: list[str] = []
    total = 0
    for _ts, _uid, role, text in messages:
        who = "Owner" if role == "user" else "Bot"
        line = f"{who}: {text[:300]}"
        if total + len(line) > 1800:
            break
        lines.append(line)
        total += len(line)
    return "\n".join(lines)


async def ask_advisor(
    services: SimpleNamespace,
    question: str,
    state_block: str,
    *,
    research: bool = False,
    history: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """One chat-completions call, with a single retry on empty content.

    Read-only: posts state + question, returns the model's text. Empty
    content is a real OpenRouter failure mode — the free auto-router can pick
    a reasoning model that spends the whole token budget on hidden reasoning
    and returns nothing — so we retry once, log the payload shape (never the
    key), and if still empty raise a message that names the fix.
    """
    settings = services.settings
    user_content = f"{state_block}\n\nOWNER QUESTION: {question}"
    if history:
        user_content = (
            "RECENT CONVERSATION (follow-up context — the current question "
            f"is not part of it):\n{history}\n\n{user_content}"
        )
    payload = {
        "model": settings.ai_model,
        "messages": [
            {"role": "system", "content": _system_content(services)},
            {"role": "user", "content": user_content},
        ],
        "max_tokens": 1600,
        "temperature": 0.3,
    }
    if research or ai_web_search_enabled(services):
        payload["plugins"] = _web_search_payload()
    url = settings.ai_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.ai_key}",
        "Content-Type": "application/json",
    }
    finish = "unknown"
    async with httpx.AsyncClient(timeout=45.0, transport=transport) as client:
        for attempt in range(2):
            response = await client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
            try:
                choice = data["choices"][0]
                answer = (choice["message"].get("content") or "").strip()
            except (KeyError, IndexError, TypeError, AttributeError) as exc:
                raise RuntimeError("provider returned an unexpected payload shape") from exc
            if answer:
                return answer
            finish = choice.get("finish_reason") or "unknown"
            if finish == "length" and payload.get("max_tokens", 1600) < 3200:
                # Truncated, not refused: give the retry double the room.
                # (A reasoning model can still burn it on hidden reasoning —
                # the error below then names AI_MODEL as the real fix.)
                payload["max_tokens"] = 3200
            logger.warning(
                "/ai empty content from %s (attempt %d, finish_reason=%s): %s",
                settings.ai_model,
                attempt + 1,
                finish,
                json.dumps(data, ensure_ascii=False)[:400],
            )
    raise RuntimeError(
        f"the model returned no text (finish_reason={finish}) — ask again, or set "
        "AI_MODEL to a concrete model such as openai/gpt-4o-mini instead of openrouter/free"
    )


async def researcher(
    services: SimpleNamespace,
    question: str,
    state_block: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Web-search-backed research answer (ADHITHIYA /research pattern)."""
    try:
        return await ask_advisor(
            services, question, state_block, research=True, transport=transport
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 400:
            raise httpx.HTTPStatusError(
                "this model does not support OpenRouter's web-search plugin — "
                "set AI_WEB_SEARCH=0 in the bot's environment (or pick a "
                "web-capable AI_MODEL such as openai/gpt-4o-mini)",
                request=exc.request,
                response=exc.response,
            ) from None
        raise


async def cmd_research(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Command: research a question over the live web + paper-account state."""
    services = _services(context)
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    if not auth.can_access(services, user.id):
        return await message.reply_text("Not authorized.")
    if not services.settings.ai_key:
        return await message.reply_text(NOT_CONFIGURED, parse_mode="Markdown")

    query = " ".join(context.args).strip() if context.args else ""
    if not query:
        return await message.reply_text(
            "Usage: /research <your question>\n"
            "Example: /research what is driving semiconductors this week?"
        )
    if not ai_web_search_enabled(services):
        return await message.reply_text(
            "🌐 Web search is OFF. Set `AI_WEB_SEARCH=1` in the bot's "
            "environment (Render → Environment → Add Variable → Deploy), "
            "then try again.",
            parse_mode="Markdown",
        )

    try:
        services.store.log_event("research", f"q: {query[:120]}")
    except Exception:  # noqa: BLE001 — audit trail must not block the reply
        logger.warning("could not audit-log research question", exc_info=True)

    try:
        await message.chat.send_action("typing")
    except Exception:  # noqa: BLE001 — cosmetic only
        pass

    try:
        state_block = await asyncio.wait_for(
            build_state_block(services), timeout=STATE_TIMEOUT_SECONDS
        )
        extra = await build_ticker_block(services, query)
        if extra:
            state_block = state_block + "\n" + extra
        answer = await researcher(services, query, state_block)
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("research state gathering timed out after %.0fs", STATE_TIMEOUT_SECONDS)
        return await message.reply_text(
            "🤖 Research timed out while gathering live state — the paper API "
            "may be slow; try again in a moment."
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("research provider HTTP %s", status)
        return await message.reply_text(f"🤖 Research failed (HTTP {status}): {str(exc)[:300]}")
    except Exception as exc:  # noqa: BLE001 — one failed query must not crash the bot
        logger.exception("research failed")
        return await message.reply_text(f"🤖 Research failed: {str(exc)[:300]}")

    if len(answer) > 4000:
        answer = answer[:4000] + " …"
    await message.reply_text(answer)


def _enabled(store, key: str, default: bool) -> bool:
    """Read a boolean toggle: store override else the settings default."""
    raw = store.get_state(key)
    return default if raw not in {"0", "1"} else raw == "1"


def next_briefing_run(now: datetime) -> datetime:
    """Next 08:00 America/New_York strictly after `now`, skipping weekends."""
    target = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    while target.weekday() >= 5:
        target += timedelta(days=1)
    return target


async def run_briefing(services: SimpleNamespace) -> str:
    """Research-desk text for the pre-market brief (watchlist context only)."""
    settings = services.settings
    universe = services.store.get_symbols(settings.symbols)
    now_ny = datetime.now(ZoneInfo("America/New_York"))
    context_lines = [
        f"US market session opens 09:30 New York (now {now_ny.strftime('%a %d %b %H:%M')} NY)."
    ]
    if universe:
        for sym in universe[:6]:
            try:
                bars = await asyncio.wait_for(
                    services.client.bars(sym, settings.timespan, 30),
                    timeout=10,
                )
            except Exception as exc:  # noqa: BLE001 — one bad symbol must not kill the brief
                context_lines.append(f"- {sym}: quotes unavailable ({exc})")
                continue
            closes = [float(b["close"]) for b in bars]
            if len(closes) < 2:
                continue
            chg = closes[-1] / closes[-2] - 1
            sig = generate_for(resolve_strategy(settings.strategy_name), closes, settings)
            flags = analyze_patterns(bars)
            flag_txt = f"; patterns: {', '.join(flags[:3])}" if flags else ""
            context_lines.append(
                f"- {sym}: last {closes[-1]:,.2f} ({chg:+.2%} vs prior bar) "
                f"· {sig.action}{flag_txt}"
            )
    question = (
        "Prepare today's pre-market research brief: market regime and the levels "
        "that matter today, then top ideas from these watchlist reads:\n"
        + "\n".join(context_lines)
        + "\nKeep it under 700 words, ticker-level context, no trade plan."
    )
    text = await researcher(services, question, "")
    return text or "(research returned no text)"


async def briefing_loop(*, services: SimpleNamespace, send) -> None:
    """Weekday 08:00 NY: auto-send the pre-market briefing DM (owner-gated)."""
    settings = services.settings
    store = services.store
    while True:
        now_ny = datetime.now(ZoneInfo("America/New_York"))
        target = next_briefing_run(now_ny)
        await asyncio.sleep(max((target - now_ny).total_seconds(), 0.0))
        if settings.owner_id <= 0 or not settings.ai_key:
            continue
        if not _enabled(store, "briefing", settings.briefing):
            store.log_event("briefing", "skipped (toggle off)")
            continue
        try:
            text = await run_briefing(services)
            await send(f"🌅 Pre-market briefing\n\n{text[:3900]}")
            store.log_event("briefing", "sent")
        except Exception as exc:  # noqa: BLE001 — a failed brief must not kill the loop
            store.log_event("briefing_error", str(exc)[:200])


def next_learning_run(now: datetime) -> datetime:
    """Next daily learning digest at 21:00 America/New_York.

    Every day (no weekend skip) — unlike the market-bound briefing,
    conversations happen on weekends too.
    """
    target = now.replace(hour=21, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _parse_learnings(text: str) -> list[str] | None:
    """Model digest output → learning items.

    'NONE' → [] (nothing durable changed). No usable lines → None
    (malformed — caller keeps the existing set instead of wiping it).
    """
    if not text or not text.strip():
        return None
    if text.strip().upper() == "NONE":
        return []
    items: list[str] = []
    for line in text.splitlines():
        s = line.strip()
        for prefix in ("- ", "• ", "* ", "– "):
            if s.startswith(prefix):
                s = s[len(prefix) :].strip()
                break
        if s:
            items.append(s[:300])
    return items if items else None


async def run_learning_digest(services: SimpleNamespace) -> tuple[list[str], int, bool]:
    """Recursive pass: new chat window + current learnings → updated set.

    Reads messages since the `learn_cursor` state key (newest 200),
    shows the model BOTH the current learning set and the new transcript,
    and stores its complete revised list — so each digest learns from the
    previous one's output. Returns (items, messages_read, changed).

    The cursor advances on every successful model call (NONE, malformed,
    or updated) so the same window is never re-digested; a provider
    failure raises before the advance and retries tomorrow. A malformed
    answer keeps the existing learnings (never wipes on bad output).
    """
    store = services.store
    cursor = int(store.get_state("learn_cursor") or 0)
    rows = store.messages_since(cursor, 200)
    if not rows:
        return [], 0, False

    transcript_lines = []
    for _id, ts, _uid, role, text in rows:
        stamp = datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
        who = "Owner" if role == "user" else "Bot"
        transcript_lines.append(f"[{stamp}] {who}: {' '.join(text.split())[:300]}")
    transcript = "\n".join(transcript_lines)[:6000]
    existing = _format_learnings(store) or "(none yet)"
    question = (
        "You maintain a durable LEARNINGS list for this trading bot. Read "
        "the current list and the new conversation, then return the "
        "COMPLETE updated list — one item per line, each starting with "
        "'- '. Keep only durable facts: owner preferences, corrections the "
        "owner made, standing instructions, recurring mistakes to avoid. "
        "Merge, revise, or drop items the new conversation makes stale. "
        "Max 30 items, max 160 chars each. If nothing durable changed, "
        "reply with exactly: NONE\n\n"
        f"CURRENT LEARNINGS:\n{existing}\n\n"
        f"NEW CONVERSATION:\n{transcript}"
    )
    text = await ask_advisor(services, question, "")

    max_id = rows[-1][0]
    parsed = _parse_learnings(text)
    old_items = [t for _ts, t in store.recent_learnings(40)]
    if parsed is None:
        store.set_state("learn_cursor", str(max_id))
        store.log_event("learnings_error", f"malformed digest: {text[:150]!r}")
        return old_items, len(rows), False
    changed = bool(parsed) and parsed != old_items
    if changed:
        store.replace_learnings(parsed)
    store.set_state("learn_cursor", str(max_id))
    store.log_event(
        "learnings",
        f"digested {len(rows)} messages → {len(parsed)} learnings"
        + (" (updated)" if changed else ""),
    )
    return parsed, len(rows), changed


async def learning_loop(*, services: SimpleNamespace, send) -> None:
    """Daily 21:00 NY: digest the chat log into learnings (recursive)."""
    settings = services.settings
    store = services.store
    while True:
        now_ny = datetime.now(ZoneInfo("America/New_York"))
        target = next_learning_run(now_ny)
        await asyncio.sleep(max((target - now_ny).total_seconds(), 0.0))
        if settings.owner_id <= 0 or not settings.ai_key:
            continue
        try:
            items, count, changed = await run_learning_digest(services)
            if changed and count:
                await send(
                    f"🧠 Updated {len(items)} learnings from {count} new "
                    "messages — /learn to view."
                )
        except Exception as exc:  # noqa: BLE001 — a failed digest must not kill the loop
            store.log_event("learnings_error", str(exc)[:200])


async def maybe_autoresearch(
    services: SimpleNamespace, symbol: str, move_pct: float, *, send
) -> None:
    """Event-driven deep dive after a big move — owner DM, guarded.

    Guards: AI configured, /autoresearch on, once per symbol per NY
    trading day, plus a global 30-minute quiet period between auto runs.
    Cooldowns are stamped BEFORE the awaits so a burst of big moves
    cannot stampede parallel researcher calls.
    """
    settings = services.settings
    store = services.store
    if not settings.ai_key:
        return
    if not _enabled(store, "autoresearch", settings.autoresearch):
        store.log_event("autoresearch", f"{symbol}: skipped (toggle off)")
        return
    state = json.loads(store.get_state("_state") or "{}")
    if state.get("_ai_busy"):
        store.log_event("autoresearch", f"{symbol}: skipped (AI busy)")
        return
    day = datetime.now(ZoneInfo("America/New_York")).strftime("%Y-%m-%d")
    if state.get(f"autoresearch_{symbol}") == day:
        return  # already deep-dived this symbol today
    now = time.monotonic()
    last = state.get("autoresearch_last")
    if last is not None and now - float(last) < 1800:
        return  # global quiet period between auto deep-dives
    state[f"autoresearch_{symbol}"] = day
    state["autoresearch_last"] = now
    store.set_state("_state", json.dumps(state))
    store.log_event("autoresearch", f"{symbol}: triggered ({move_pct:+.1f}% move)")
    try:
        block = await asyncio.wait_for(build_state_block(services), timeout=35)
        question = (
            f"Your trading bot auto-researched {symbol} after a {move_pct:+.1f}% "
            f"intraday move. Context:\n{block}\n\n"
            f"Research this move: what likely drove it, whether it changes the "
            f"thesis for {symbol} (and correlated watchlist names), the levels "
            f"that matter next, and what would invalidate the move. "
            f"Under 400 words, ticker-specific, no trade plan."
        )
        text = await researcher(services, question, "")
        await send(f"🔬 Auto-research {symbol} ({move_pct:+.1f}%)\n\n{text[:3900]}")
        store.log_event("autoresearch", f"{symbol}: done ({len(text)} chars)")
    except Exception as exc:  # noqa: BLE001 — never break the trading loop
        store.log_event("autoresearch_error", f"{symbol}: {exc}")


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Plain-text entry point: the advisor replies to messages (no /ai command).

    Owner or unlocked guest only; cooldown-limited; read-only — never touches
    orders, cancels, or the kill switch.
    """
    services = _services(context)
    user = update.effective_user
    message = update.effective_message
    if user is None or message is None:
        return
    if not auth.can_access(services, user.id):
        return await message.reply_text("Not authorized.")

    text = (message.text or "").strip()
    if not text:
        return

    # Snapshot the thread BEFORE logging this question so the history
    # handed to the model never duplicates the message being asked.
    history = _format_history(services.store.recent_messages(10))

    async def _reply(reply_text: str, **kwargs):
        """Send AND record — every bot utterance lands in the chat log."""
        result = await message.reply_text(reply_text, **kwargs)
        try:
            services.store.log_message(user.id, "bot", reply_text)
        except Exception:  # noqa: BLE001 — logging must never break the chat
            logger.warning("could not log bot reply", exc_info=True)
        return result

    try:
        services.store.log_message(user.id, "user", text)
    except Exception:  # noqa: BLE001 — logging must never block the reply
        logger.warning("could not log user message", exc_info=True)

    if not services.settings.ai_key:
        return await _reply(NOT_CONFIGURED, parse_mode="Markdown")

    cooldown = services.settings.ai_cooldown_seconds
    if cooldown > 0:
        calls = getattr(services, "_ai_last_calls", None)
        if calls is None:
            calls = {}
            services._ai_last_calls = calls
        now = time.monotonic()
        last = calls.get(user.id, 0.0)
        if now - last < cooldown:
            logger.info("AI cooldown active for user %s", user.id)
            # Reply instead of dropping silently — a quiet bot reads as a
            # delayed/dead bot, which is exactly what the owner complained about.
            return await _reply(
                f"⏳ One question at a time — try again in {max(cooldown - (now - last), 1):.0f}s."
            )
        calls[user.id] = now

    try:
        services.store.log_event("ai", f"q: {text[:120]}")
    except Exception:  # noqa: BLE001 — audit trail must not block the reply
        logger.warning("could not audit-log AI question", exc_info=True)

    try:
        await message.chat.send_action("typing")
    except Exception:  # noqa: BLE001 — cosmetic only
        pass

    try:
        state_block = await asyncio.wait_for(
            build_state_block(services), timeout=STATE_TIMEOUT_SECONDS
        )
        extra = await build_ticker_block(services, text)
        if extra:
            state_block = state_block + "\n" + extra
        answer = await ask_advisor(services, text, state_block, history=history)
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("AI state gathering timed out after %.0fs", STATE_TIMEOUT_SECONDS)
        return await _reply(
            "🤖 AI request timed out while gathering live state — the paper API "
            "may be slow; try again in a moment."
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("AI provider HTTP %s", status)
        return await _reply(
            f"🤖 AI request failed (HTTP {status}) — check AI_KEY / AI_BASE_URL / AI_MODEL."
        )
    except Exception as exc:  # noqa: BLE001 — one failed question must not crash the bot
        logger.exception("AI request failed")
        return await _reply(f"🤖 AI request failed: {str(exc)[:300]}")

    if len(answer) > 4000:
        answer = answer[:4000] + " …"
    await _reply(answer)
