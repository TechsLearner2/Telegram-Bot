"""Paper→live readiness gate: does the recorded paper record pass?

Going live is a decision, not a vibe: seven measurable gates with
owner-tunable thresholds (READY_* env), computed from the same FIFO
journal /stats uses, plus day-start equity drawdown and the event log's
loss-cap history. Analysis only — this never touches orders.
"""
from __future__ import annotations

import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Gate:
    name: str
    passed: bool
    value: str
    threshold: str
    fix: str = ""  # shown when the gate fails


def journal_metrics(store) -> dict:
    """FIFO-matched realized trades from the order log.

    One journal trade per SELL (the bot's established FIFO rule); P&L is
    matched against open lots priced in. Shared by /stats and /readiness
    so the two commands can never disagree.
    """
    rows = store.order_history(1000)
    lots: dict[str, list[list[float]]] = {}
    realized: list[tuple[float, str]] = []
    for row in rows:
        sym = str(row["symbol"])
        side = str(row["side"])
        qty = float(row["quantity"])
        price = float(row["price"])
        if side == "BUY":
            lots.setdefault(sym, []).append([qty, price])
        elif side == "SELL" and qty > 0:
            queue = lots.setdefault(sym, [])
            remaining = qty
            sell_pnl = 0.0
            while remaining > 1e-6 and queue:
                lot = queue[0]
                take = min(remaining, lot[0])
                sell_pnl += (price - lot[1]) * take
                lot[0] -= take
                remaining -= take
                if lot[0] <= 1e-6:
                    queue.pop(0)
            realized.append((sell_pnl, sym))  # one journal trade per SELL

    open_lots = [
        (sym, lot[0], lot[1])
        for sym, queue in lots.items()
        for lot in queue
        if lot[0] > 1e-6
    ]
    n = len(realized)
    wins = [p for p, _ in realized if p > 0]
    losses = [p for p, _ in realized if p < 0]
    flats = [p for p, _ in realized if p == 0]
    total = sum(p for p, _ in realized)
    gross_win = sum(wins)
    gross_loss = -sum(losses)
    if gross_loss > 1e-9:
        profit_factor = gross_win / gross_loss
    elif gross_win > 1e-9:
        profit_factor = float("inf")  # no losing trades yet
    else:
        profit_factor = 0.0
    return {
        "realized": realized,
        "open_lots": open_lots,
        "n": n,
        "wins": len(wins),
        "losses": len(losses),
        "flats": len(flats),
        "win_rate": (100.0 * len(wins) / n) if n else 0.0,
        "total": total,
        "expectancy": (total / n) if n else 0.0,
        "profit_factor": profit_factor,
        "avg_win": (gross_win / len(wins)) if wins else 0.0,
        "avg_loss": (-gross_loss / len(losses)) if losses else 0.0,
        "best": max(realized, key=lambda t: t[0]) if realized else (0.0, ""),
        "worst": min(realized, key=lambda t: t[0]) if realized else (0.0, ""),
    }


def max_drawdown_pct(store, current_balance: float | None) -> float:
    """Peak-to-trough % across day-start snapshots (+ live balance tail).

    Daily granularity — coarse but honest: it uses only what the bot
    actually recorded, no interpolated equity curve.
    """
    series = [v for _day, v in store.day_start_series()]
    if current_balance is not None:
        series.append(float(current_balance))
    peak, max_dd = 0.0, 0.0
    for value in series:
        if value > peak:
            peak = value
        if peak > 0:
            max_dd = max(max_dd, (peak - value) / peak * 100.0)
    return max_dd


def evaluate(services) -> tuple[list[Gate], dict]:
    """Run all seven gates; returns (gates, journal metrics)."""
    settings = services.settings
    store = services.store
    m = journal_metrics(store)

    balance: float | None = None
    try:
        balance = float(services.client.balance())
    except Exception:  # noqa: BLE001 — feed down must not fail the report
        pass
    dd = max_drawdown_pct(store, balance)

    oldest = store.oldest_event_ts()
    age_days = ((time.time() - oldest) / 86400.0) if oldest else 0.0
    breaches = store.count_events_like("kill", "daily loss cap")

    pf = m["profit_factor"]
    pf_str = "∞" if pf == float("inf") else f"{pf:.2f}"
    gates = [
        Gate(
            "Trades closed",
            m["n"] >= settings.ready_min_trades,
            str(m["n"]),
            f"≥{settings.ready_min_trades}",
            "sample too small — let the rule close more paper trades",
        ),
        Gate(
            "Win rate",
            m["win_rate"] >= settings.ready_min_win_rate,
            f"{m['win_rate']:.0f}%",
            f"≥{settings.ready_min_win_rate:.0f}%",
            "win rate below gate — fix the rule on paper, not live",
        ),
        Gate(
            "Expectancy / trade",
            m["expectancy"] > settings.ready_min_expectancy,
            f"{m['expectancy']:+,.2f}",
            f">{settings.ready_min_expectancy:+,.2f}",
            "not positive per trade — keep verifying on paper",
        ),
        Gate(
            "Profit factor",
            pf >= settings.ready_min_profit_factor,
            pf_str,
            f"≥{settings.ready_min_profit_factor:.2f}",
            "wins don't cover losses enough — review risk sizing",
        ),
        Gate(
            "Max drawdown",
            dd <= settings.ready_max_dd_pct,
            f"{dd:.1f}%",
            f"≤{settings.ready_max_dd_pct:.1f}%",
            "drawdown too deep — reduce size or review the risk caps",
        ),
        Gate(
            "Paper age",
            age_days >= settings.ready_min_days,
            f"{age_days:.0f}d",
            f"≥{settings.ready_min_days}d",
            "too new — keep the paper record running",
        ),
        Gate(
            "Loss-cap breaches",
            breaches == 0,
            str(breaches),
            "=0",
            "daily loss cap was hit — investigate before going live",
        ),
    ]
    return gates, m


def build_report(services) -> str:
    """The full /readiness report card (plain text, one message)."""
    settings = services.settings
    gates, m = evaluate(services)
    fails = [g for g in gates if not g.passed]

    lines = ["🚦 READINESS — paper → live", "", "Gates (tune with READY_* env):"]
    for g in gates:
        mark = "✅" if g.passed else "❌"
        lines.append(f"{mark} {g.name}: {g.value} (need {g.threshold})")
    lines.append("")
    if fails:
        lines.append(
            f"Verdict: ❌ NOT READY — {len(fails)} of {len(gates)} gates failing"
        )
        for g in fails:
            lines.append(f"  → {g.name}: {g.fix}")
    else:
        lines.append("Verdict: ✅ READY — all gates pass on the paper record")

    lines += ["", "Go-live checklist:"]
    lines.append(
        f"✅ Risk caps: {settings.per_trade_notional:,.0f}/trade, "
        f"{settings.daily_max_loss:,.0f}/day, stop {settings.stop_loss_pct:g}%"
    )
    if "free" in settings.ai_model.lower():
        lines.append(
            f"⚠️ AI_MODEL={settings.ai_model} — set a concrete model "
            "(openai/gpt-4o-mini)"
        )
    else:
        lines.append(f"✅ AI_MODEL={settings.ai_model}")
    lines.append("✅ Build is sandbox-only — production endpoints are hard-blocked")
    lines.append("⬜ Confirm your live account is funded and ready (owner)")
    lines.append("⬜ Freeze the strategy — no rule changes during live verification")

    lines.append("")
    if m["n"]:
        lines.append(
            f"Journal: {m['n']} closed · {m['wins']}W/{m['losses']}L · "
            f"P&L {m['total']:+,.2f} USD · {len(m['open_lots'])} open lots"
        )
    else:
        lines.append("Journal: no closed trades yet.")
    lines.append("_Paper record only — gates measure what happened, not what will._")
    return "\n".join(lines)[:3900]
