"""Paper-trading evaluation: every GREEN analysis the live system produced is tracked as a hypothetical entry at the
alerted price; outcomes are measured at 5/20/60/120 trading days against the market benchmark. Nothing is traded."""
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.backtesting.exits import RULES, simulate
from app.core.config import get_settings
from app.database.models import Analysis, BacktestResult
from app.market_data.symbols import MARKETS

HOLDS = (5, 20, 60, 120)
CONFIRM_WINDOW = 15  # shadow entry: trading days to wait for the price to close back above its 20-day average
CONFIRM_LABEL = f"Close back above 20-day average within {CONFIRM_WINDOW} days"


def confirmed_entry(b, s0: int) -> dict:
    """Shadow entry, tracked next to the alert-price entry and never alerted on: buy at the first close above the
    prior 20-day average, so a stock that is still falling is skipped. Exits use the same rules, from that bar."""
    for j in range(s0, min(s0 + CONFIRM_WINDOW, len(b))):
        if j >= 20 and b[j].close > sum(x.close for x in b[j - 20:j]) / 20:
            px, ex = b[j].close, {}
            for rule in RULES:
                xi, why = simulate(b, j + 1, px, rule)
                ex[rule] = {"ret": b[-1].close / px - 1, "open": True} if xi is None else {"ret": b[xi].close / px - 1, "days": xi - j, "reason": why}
            return {"status": "entered", "at": b[j].ts.isoformat(), "entry": px, "exits": ex}
    return {"status": "waiting" if s0 + CONFIRM_WINDOW > len(b) else "skipped"}


def evaluate(s: Session, provider, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    greens = s.scalars(select(Analysis).where(Analysis.classification == "GREEN").order_by(Analysis.created_at)).all()
    first: dict[int, Analysis] = {}
    for a in greens:
        first.setdefault(a.security_id, a)  # first GREEN per security
    cache: dict[str, list] = {}
    stakes = get_settings().scan.paper_stake

    def bars(sym):
        if sym not in cache:
            cache[sym] = provider.history(sym, 600)
        return cache[sym]

    rows = []
    for a in first.values():
        sec = a.security
        try:
            b, ib = bars(sec.symbol), bars(MARKETS[sec.market]["index"])
        except Exception:
            continue
        entry_px = a.report["facts"]["price"]
        d0 = a.created_at.replace(tzinfo=timezone.utc)
        after = [x for x in b if x.ts > d0]
        ia = [x for x in ib if x.ts > d0]
        out = {}
        for h in HOLDS:
            if len(after) >= h and len(ia) >= h and ia[0].open:
                r, br = after[h - 1].close / entry_px - 1, ia[h - 1].close / ia[0].open - 1
                out[str(h)] = {"ret": r, "bench": br, "excess": r - br}
        stake = stakes.get(sec.market, 0.0)
        s0 = next((i for i, x in enumerate(b) if x.ts > d0), None)
        ex = {}
        for rule in RULES:
            if s0 is None or not ia:
                break
            xi, why = simulate(b, s0, entry_px, rule)
            d = None if xi is None else xi - s0 + 1
            if d and len(ia) >= d and ia[0].open:
                r, br = b[xi].close / entry_px - 1, ia[d - 1].close / ia[0].open - 1
                ex[rule] = {"ret": r, "bench": br, "excess": r - br, "days": d, "reason": why, "pnl": stake * r}
        pos = None
        if s0 is not None and s0 < len(b):  # position still running under at least one rule: show live value and the levels we're waiting for
            held, last = len(b) - s0, b[-1].close
            pos = {"stake": stake, "currency": sec.currency, "entry": entry_px, "last": last, "days_held": held, "days_left": max(0, 60 - held),
                   "unrealized_pct": last / entry_px - 1, "unrealized": stake * (last / entry_px - 1),
                   "targets": {"hi20": max(x.close for x in b[-20:]), "ma50": sum(x.close for x in b[-50:]) / len(b[-50:]),
                               "trail8": max(entry_px, *(x.close for x in b[s0:])) * 0.92}}
        conf = confirmed_entry(b, s0) if s0 is not None else {"status": "waiting"}
        rows.append({"confirmed": conf, "position": pos, "currency": sec.currency, "stake": stake, "symbol": sec.symbol, "name": sec.name, "at": d0.isoformat(), "strategies": [x["name"] for x in a.report["facts"]["strategies"]], "outcomes": out, "exits": ex})
    summary = {}
    for h in HOLDS:
        xs = [r["outcomes"][str(h)] for r in rows if str(h) in r["outcomes"]]
        if xs:
            summary[str(h)] = {"n": len(xs), "win_rate": sum(x["ret"] > 0 for x in xs) / len(xs),
                               "mean_return": sum(x["ret"] for x in xs) / len(xs), "mean_excess": sum(x["excess"] for x in xs) / len(xs),
                               "false_positive_rate": sum(x["excess"] < 0 for x in xs) / len(xs)}
    def by_ccy(pairs):  # stakes are in each market's own currency: never add them together
        out: dict[str, float] = {}
        for ccy, v in pairs:
            out[ccy] = out.get(ccy, 0.0) + v
        return out

    by_exit = {}
    for rule in RULES:
        closed = [r for r in rows if rule in r["exits"]]
        xs = [r["exits"][rule] for r in closed]
        by_exit[rule] = {"label": RULES[rule], "n": len(xs), "still_open": len(rows) - len(xs)}
        if xs:
            by_exit[rule].update(win_rate=sum(x["ret"] > 0 for x in xs) / len(xs), mean_return=sum(x["ret"] for x in xs) / len(xs),
                                 mean_excess=sum(x["excess"] for x in xs) / len(xs), mean_days=sum(x["days"] for x in xs) / len(xs),
                                 pnl_by_currency=by_ccy((r["currency"], r["exits"][rule]["pnl"]) for r in closed),
                                 cap_exit_share=sum(x["reason"] == "cap" for x in xs) / len(xs))
        # whole book: closed trades at their exit, open trades marked at the last close
        book = [(r["currency"], r["exits"][rule]["ret"], r["stake"]) if rule in r["exits"] else (r["currency"], r["position"]["unrealized_pct"], r["stake"])
                for r in rows if rule in r["exits"] or r["position"]]
        if book:
            by_exit[rule]["book"] = {"n": len(book), "mean_return": sum(x[1] for x in book) / len(book), "win_rate": sum(x[1] > 0 for x in book) / len(book),
                                     "pnl_by_currency": by_ccy((c, st * v) for c, v, st in book)}
    strat = {}
    for r in rows:
        for st in set(r["strategies"]):
            if "20" in r["outcomes"]:
                strat.setdefault(st, []).append(r["outcomes"]["20"]["excess"])
    ent = [r for r in rows if r["confirmed"]["status"] == "entered"]
    shadow = {"label": CONFIRM_LABEL, "entered": len(ent), "skipped": sum(r["confirmed"]["status"] == "skipped" for r in rows),
              "waiting": sum(r["confirmed"]["status"] == "waiting" for r in rows), "by_exit_rule": {}}
    for rule in RULES:
        xs = [(r["currency"], r["stake"], r["confirmed"]["exits"][rule]) for r in ent]
        closed = [x for _, _, x in xs if not x.get("open")]
        d = shadow["by_exit_rule"][rule] = {"label": RULES[rule], "n": len(closed), "still_open": len(xs) - len(closed)}
        if closed:
            d.update(win_rate=sum(x["ret"] > 0 for x in closed) / len(closed), mean_return=sum(x["ret"] for x in closed) / len(closed))
        if xs:
            d["book"] = {"n": len(xs), "mean_return": sum(x["ret"] for _, _, x in xs) / len(xs), "win_rate": sum(x["ret"] > 0 for _, _, x in xs) / len(xs),
                         "pnl_by_currency": by_ccy((c, st * x["ret"]) for c, st, x in xs)}
    result = {"confirmed_entry": shadow, "as_of": now.isoformat(), "tracked_green": len(rows), "by_holding": summary, "by_exit_rule": by_exit, "open_positions": [r for r in rows if r["position"] and any(k not in r["exits"] for k in RULES)],
              "by_strategy_20d_mean_excess": {k: sum(v) / len(v) for k, v in strat.items()}, "rows": rows,
              "note": "Entry = analysed price (no costs/slippage). 'false positive' = underperformed the market index over the holding period. Small samples are not statistically meaningful."}
    s.add(BacktestResult(kind="paper", params={}, result=result))
    return result


def paper_report(s: Session) -> dict:
    r = s.scalar(select(BacktestResult).where(BacktestResult.kind == "paper").order_by(BacktestResult.created_at.desc()).limit(1))
    return r.result if r else {"tracked_green": 0, "by_holding": {}, "note": "No paper-trading evaluation has run yet."}
