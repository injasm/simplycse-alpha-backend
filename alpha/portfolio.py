"""Server-side portfolio diagnosis, hypothetical allocator and margin analytics.

All numbers are either:
  * reported market / fundamental data from the verified sources,
  * transparent calculations from that data, or
  * clearly labelled model assumptions entered by the user.

Nothing here is investment advice or a broker quote. Margin terms, tax and
transaction costs are user inputs, not fetched from any broker.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from . import cse_data, fundamentals as F, research, status

DISCLAIMER = (
    "General information only — not investment advice, a recommendation, a target price or a guarantee. "
    "Portfolio analytics are server-side calculations from the verified CSE snapshot and annual-report facts. "
    "Hypothetical allocations and margin stress tests rely on assumptions you can inspect and change. "
    "Trading fees, taxes, broker margin rules and liquidity are not modelled unless entered."
)

MAX_HOLDINGS = 100


def _f(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _money(v) -> str:
    if v is None:
        return "Data unavailable"
    sign = "−" if v < 0 else ""
    a = abs(v)
    if a >= 1e12:
        return f"{sign}Rs {a / 1e12:,.2f}T"
    if a >= 1e9:
        return f"{sign}Rs {a / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}Rs {a / 1e6:,.2f}M"
    return f"{sign}Rs {a:,.2f}"


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def normalize_holdings(raw) -> tuple[list[dict], list[str]]:
    """Validate and de-duplicate user holdings. Unknown tickers are skipped with a warning."""
    warnings: list[str] = []
    if raw is None:
        return [], warnings
    if not isinstance(raw, list):
        warnings.append("Holdings must be a list — none were processed.")
        return [], warnings
    merged: dict[str, dict] = {}
    for i, item in enumerate(raw[: MAX_HOLDINGS * 2]):
        if not isinstance(item, dict):
            warnings.append(f"Holding {i + 1} ignored (not an object).")
            continue
        if len(merged) >= MAX_HOLDINGS:
            warnings.append("Holding limit reached — extra rows ignored.")
            break
        ticker = cse_data.resolve_ticker(item.get("ticker"))
        if not ticker:
            warnings.append(f"Unknown ticker ignored: {str(item.get('ticker'))[:24]}")
            continue
        qty = _f(item.get("quantity", item.get("shares", item.get("qty"))))
        avg = _f(item.get("avgPrice", item.get("avg_price", item.get("averagePrice", item.get("price")))))
        if qty is None or qty <= 0:
            warnings.append(f"{ticker}: quantity must be a positive number — row ignored.")
            continue
        if avg is None or avg < 0:
            warnings.append(f"{ticker}: average purchase price must be zero or positive — row ignored.")
            continue
        if ticker in merged:
            # weighted-average merge of duplicate rows
            old = merged[ticker]
            total_qty = old["quantity"] + qty
            old["avgPrice"] = (old["avgPrice"] * old["quantity"] + avg * qty) / total_qty
            old["quantity"] = total_qty
            warnings.append(f"{ticker}: duplicate rows merged using weighted-average cost.")
        else:
            merged[ticker] = {"ticker": ticker, "quantity": qty, "avgPrice": avg}
    return list(merged.values()), warnings


def analyse_portfolio(holdings, cash=0) -> dict:
    """Full holdings valuation, fundamental coverage, concentration and income diagnosis."""
    clean, warnings = normalize_holdings(holdings)
    cash_val = _f(cash)
    if cash_val is None or cash_val < 0:
        if cash_val is not None:
            warnings.append("Cash balance cannot be negative — treated as zero.")
        cash_val = 0.0
    snap = status.snapshot_status()
    now = datetime.now(timezone.utc).isoformat()
    rows = []
    total_mv = 0.0
    total_cost = 0.0
    total_day = 0.0
    for h in clean:
        stock = cse_data.get_stock(h["ticker"])
        if not stock:
            warnings.append(f"{h['ticker']}: no market snapshot available — holding skipped.")
            continue
        price = _f(stock.get("price"))
        if price is None:
            warnings.append(f"{stock['ticker']}: no current price available — holding skipped.")
            continue
        qty = h["quantity"]
        mv = price * qty
        cost = h["avgPrice"] * qty
        pnl = mv - cost
        pnl_pct = (pnl / cost) if cost > 0 else None
        change = _f(stock.get("change"))
        day_pnl = (change * qty) if change is not None else None
        total_mv += mv
        total_cost += cost
        if day_pnl is not None:
            total_day += day_pnl
        covered = F.has_fundamentals(stock["ticker"])
        alpha = None
        if covered:
            try:
                analysis = research.analyse(stock["ticker"])
                raw_m = analysis.get("metricsRaw") or {}
                val = analysis.get("valuation") or {}
                verd = analysis.get("verdict") or {}
                sc = analysis.get("score") or {}
                alpha = {
                    "score": sc.get("score"), "band": sc.get("band"), "confidence": sc.get("confidence"),
                    "coveragePct": sc.get("coveragePct"), "validation": (analysis.get("validation") or {}).get("status"),
                    "fairValue": val.get("central"), "bear": val.get("bear"), "bull": val.get("bull"),
                    "verdict": verd.get("verdict"), "upside": verd.get("upside"),
                    "marginOfSafety": verd.get("marginOfSafety"), "buyZone": verd.get("buyZone"),
                    "pe": raw_m.get("pe"), "pb": raw_m.get("pb"), "roe": raw_m.get("roe"),
                    "dividendYield": raw_m.get("dividend_yield"), "dps": raw_m.get("dps"),
                    "payoutRatio": raw_m.get("payout_ratio"), "dpsGrowth": raw_m.get("dps_growth"),
                    "dividendsPaid": raw_m.get("dividends_paid"), "dividendCoverage": raw_m.get("dividend_coverage"),
                    "netMargin": raw_m.get("net_margin"), "revenueGrowth": raw_m.get("revenue_growth"),
                    "debtToEquity": raw_m.get("debt_to_equity"),
                    "reportUrl": (analysis.get("report") or {}).get("url"),
                    "reportDate": (analysis.get("report") or {}).get("date"),
                }
            except Exception:
                alpha = None
        dividend_income = (qty * alpha["dps"]) if (alpha and alpha.get("dps") is not None and alpha["dps"] > 0) else None
        rows.append({
            "ticker": stock["ticker"], "code": stock.get("code"), "name": stock.get("name"),
            "sector": stock.get("sector"), "quantity": qty, "avgPrice": h["avgPrice"], "price": price,
            "change": change, "changePct": _f(stock.get("changePct")),
            "marketValue": mv, "costBasis": cost, "pnl": pnl, "pnlPct": pnl_pct, "dayPnl": day_pnl,
            "volatility": _f(stock.get("volatility")), "betaASPI": _f(stock.get("betaASPI")),
            "overall": _f(stock.get("overall")), "returns1y": (stock.get("returns") or {}).get("y1"),
            "covered": covered, "alpha": alpha, "dividendIncome": dividend_income,
            "label": "calculation",
        })
    # weights & totals
    total_value = total_mv + cash_val
    for r in rows:
        r["weight"] = (r["marketValue"] / total_mv) if total_mv > 0 else None
        r["weightOfTotal"] = (r["marketValue"] / total_value) if total_value > 0 else None
        r["dividendYieldOnCost"] = ((r["dividendIncome"] / r["costBasis"]) if (r["dividendIncome"] is not None and r["costBasis"] > 0) else None)

    # sector allocation
    sector_map: dict[str, dict] = {}
    for r in rows:
        sec = sector_map.setdefault(r["sector"] or "Unclassified", {"sector": r["sector"] or "Unclassified", "value": 0.0, "weight": 0.0, "count": 0, "tickers": []})
        sec["value"] += r["marketValue"]
        sec["count"] += 1
        sec["tickers"].append(r["ticker"])
    sectors = sorted(sector_map.values(), key=lambda s: -s["value"])
    for s in sectors:
        s["weight"] = (s["value"] / total_mv) if total_mv > 0 else 0.0

    # weighted analytics (only where data exists)
    cov_mv = sum(r["marketValue"] for r in rows if r["covered"] and r["alpha"])
    uncovered = [r["ticker"] for r in rows if not (r["covered"] and r["alpha"])]
    weighted_score = None
    weighted_upside = None
    weighted_dy = None
    weighted_beta = None
    weighted_vol = None
    weighted_lens = None
    if cov_mv > 0:
        cov_rows = [r for r in rows if r["covered"] and r["alpha"]]
        sc = [(r["alpha"]["score"], r["marketValue"]) for r in cov_rows if r["alpha"].get("score") is not None]
        if sc:
            wsum = sum(w for _, w in sc)
            weighted_score = sum(v * w for v, w in sc) / wsum
        up = [(r["alpha"]["upside"], r["marketValue"]) for r in cov_rows if r["alpha"].get("upside") is not None]
        if up:
            wsum = sum(w for _, w in up)
            weighted_upside = sum(v * w for v, w in up) / wsum
        dy = [(r["alpha"]["dividendYield"], r["marketValue"]) for r in cov_rows if r["alpha"].get("dividendYield") is not None]
        if dy:
            wsum = sum(w for _, w in dy)
            weighted_dy = sum(v * w for v, w in dy) / wsum
    beta_rows = [(r["betaASPI"], r["marketValue"]) for r in rows if r.get("betaASPI") is not None]
    if beta_rows:
        wsum = sum(w for _, w in beta_rows)
        if wsum > 0:
            weighted_beta = sum(v * w for v, w in beta_rows) / wsum
    vol_rows = [(r["volatility"], r["marketValue"]) for r in rows if r.get("volatility") is not None]
    if vol_rows:
        wsum = sum(w for _, w in vol_rows)
        if wsum > 0:
            weighted_vol = sum(v * w for v, w in vol_rows) / wsum
    lens_rows = [(r["overall"], r["marketValue"]) for r in rows if r.get("overall") is not None]
    if lens_rows:
        wsum = sum(w for _, w in lens_rows)
        if wsum > 0:
            weighted_lens = sum(v * w for v, w in lens_rows) / wsum

    # concentration
    top_holding = max(rows, key=lambda r: r["marketValue"]) if rows else None
    top_weight = top_holding["weight"] if (top_holding and top_holding["weight"] is not None) else None
    top3_weight = sum(sorted([r["weight"] or 0 for r in rows], reverse=True)[:3]) if rows else 0.0
    hhi = sum((r["weight"] or 0) ** 2 for r in rows) if rows else 0.0
    top_sector = sectors[0] if sectors else None
    effective_holdings = (1.0 / hhi) if hhi > 0 else None

    dividend_total = sum(r["dividendIncome"] for r in rows if r["dividendIncome"] is not None)
    dividend_payers = [r["ticker"] for r in rows if r["dividendIncome"] is not None]
    dividend_unknown = [r["ticker"] for r in rows if r["dividendIncome"] is None]

    flags = []
    if rows:
        if len(rows) == 1:
            flags.append({"severity": "warn", "code": "single_holding", "text": "The portfolio holds a single company — company-specific risk is not diversified."})
        if top_weight is not None and top_weight > 0.30:
            flags.append({"severity": "warn", "code": "concentration", "text": f"Largest position {top_holding['ticker']} is {top_weight * 100:.1f}% of invested value (above 30%)."})
        if top3_weight > 0.70 and len(rows) > 3:
            flags.append({"severity": "info", "code": "top3", "text": f"The top three holdings make up {top3_weight * 100:.1f}% of invested value."})
        if top_sector and top_sector["weight"] > 0.40:
            flags.append({"severity": "warn", "code": "sector_concentration", "text": f"Sector concentration: {top_sector['sector']} is {top_sector['weight'] * 100:.1f}% of invested value (above 40%)."})
        if uncovered:
            flags.append({"severity": "info", "code": "uncovered", "text": f"No validated annual-report fundamentals for {', '.join(uncovered[:6])}{'…' if len(uncovered) > 6 else ''} — fair value, Alpha score and DPS are excluded for those positions."})
        if weighted_beta is not None and weighted_beta > 1.3:
            flags.append({"severity": "warn", "code": "high_beta", "text": f"Value-weighted beta to ASPI is {weighted_beta:.2f} — the portfolio has historically been more volatile than the market."})
        elif weighted_beta is not None and weighted_beta < 0.7:
            flags.append({"severity": "info", "code": "low_beta", "text": f"Value-weighted beta to ASPI is {weighted_beta:.2f} — historically less sensitive to market moves."})
        losers = [r for r in rows if r["pnlPct"] is not None and r["pnlPct"] < -0.20]
        if losers:
            flags.append({"severity": "info", "code": "drawdown", "text": "Positions more than 20% below recorded cost: " + ", ".join(f"{r['ticker']} ({r['pnlPct'] * 100:.0f}%)" for r in losers[:5]) + ". Cost is your recorded average purchase price, not a valuation signal."})
        verdicts: dict[str, list[str]] = {}
        for r in rows:
            v = (r.get("alpha") or {}).get("verdict")
            if v:
                verdicts.setdefault(v, []).append(r["ticker"])
        if verdicts:
            flags.append({"severity": "info", "code": "verdicts", "text": "CSE Alpha model classifications: " + "; ".join(f"{k}: {', '.join(v)}" for k, v in sorted(verdicts.items())) + ". Model inferences, not advice."})
    for r in rows:
        if r["covered"] and r["alpha"] and r["alpha"].get("validation") and r["alpha"]["validation"] != "verified":
            flags.append({"severity": "warn", "code": "partial_validation", "text": f"{r['ticker']}: extraction validation is {r['alpha']['validation']} — check the flagged accounting tests before relying on its score or fair value."})

    observations = []
    if rows:
        if weighted_score is not None:
            observations.append(f"Fundamental-coverage share of invested value is {((cov_mv / total_mv) * 100 if total_mv else 0):.1f}%; value-weighted CSE Alpha score across those holdings is {weighted_score:.1f}/100.")
        if weighted_upside is not None:
            observations.append(f"Value-weighted model upside to base fair value is {weighted_upside * 100:+.1f}% (estimate; only positions with an available fair value).")
        if effective_holdings is not None:
            observations.append(f"Effective number of holdings from the Herfindahl index is {effective_holdings:.1f} versus {len(rows)} actual position(s).")
        if dividend_payers:
            observations.append(f"Estimated annual cash dividends from reported DPS: {_money(dividend_total)} from {len(dividend_payers)} position(s). This is a calculation from the last reported DPS, not a forecast.")

    return {
        "generatedAt": now,
        "pricesAsOf": snap["active"]["asOf"],
        "dataStatus": {
            "mode": snap["active"]["mode"], "badge": snap["active"]["badge"], "status": snap["active"]["status"],
            "isStale": snap["active"]["isStale"], "source": snap["active"]["source"],
            "note": snap["active"]["note"], "lastSuccessAt": snap["licensedFeed"].get("lastSuccessAt"),
            "licensedFeedConfigured": snap["licensedFeed"].get("configured"),
        },
        "holdings": rows,
        "cash": cash_val,
        "totals": {
            "marketValue": total_mv, "costBasis": total_cost, "pnl": total_mv - total_cost,
            "pnlPct": ((total_mv - total_cost) / total_cost) if total_cost > 0 else None,
            "dayPnl": total_day,
            "dayPct": (total_day / (total_mv - total_day)) if (total_mv - total_day) > 0 else None,
            "cash": cash_val, "totalValue": total_value, "holdingsCount": len(rows),
            "label": "calculation",
        },
        "allocation": {
            "sectors": [{"sector": s["sector"], "value": s["value"], "weight": s["weight"], "count": s["count"], "tickers": s["tickers"]} for s in sectors],
            "topHolding": {"ticker": top_holding["ticker"], "weight": top_weight} if top_holding else None,
            "top3Weight": top3_weight,
            "hhi": hhi, "effectiveHoldings": effective_holdings,
        },
        "fundamentals": {
            "coveredMarketValue": cov_mv,
            "coveredShare": (cov_mv / total_mv) if total_mv > 0 else None,
            "uncoveredTickers": uncovered,
            "weightedAlphaScore": weighted_score,
            "weightedUpside": weighted_upside,
            "weightedDividendYield": weighted_dy,
            "weightedDividendYieldNote": "Weighted only across covered holdings with a reported DPS; excludes non-payers/unknown DPS.",
            "weightedBetaASPI": weighted_beta,
            "weightedVolatility": weighted_vol,
            "weightedMarketLens": weighted_lens,
            "label": "calculation",
        },
        "dividends": {
            "estimatedAnnualIncome": dividend_total,
            "payers": dividend_payers,
            "unknownOrNoDps": dividend_unknown,
            "note": "Calculation from the latest reported DPS on the face of each income statement × current share quantity. Past dividends are not forecasts and the snapshot may not include every special dividend.",
            "label": "calculation",
        },
        "flags": flags,
        "observations": observations,
        "warnings": warnings,
        "disclaimer": DISCLAIMER,
    }


RISK_PROFILES = {
    "conservative": {
        "label": "Conservative", "minScore": 60.0, "singleCap": 0.15, "sectorCap": 0.28, "maxPositions": 6,
        "maxPerSector": 2, "maxVolatility": 40.0, "minMarketCap": 10e9, "maxRedFlags": 0,
        "note": "Quality-first: score ≥ 60, no red flags, maximum 15% per company, 28% per sector, lower-volatility and larger companies only.",
    },
    "balanced": {
        "label": "Balanced", "minScore": 55.0, "singleCap": 0.20, "sectorCap": 0.35, "maxPositions": 8,
        "maxPerSector": 3, "maxVolatility": 60.0, "minMarketCap": 2e9, "maxRedFlags": 1,
        "note": "Diversified core: score ≥ 55, at most one red flag, maximum 20% per company, 35% per sector.",
    },
    "aggressive": {
        "label": "Aggressive", "minScore": 50.0, "singleCap": 0.25, "sectorCap": 0.45, "maxPositions": 10,
        "maxPerSector": 4, "maxVolatility": None, "minMarketCap": 0.0, "maxRedFlags": 1,
        "note": "Growth-tilted: score ≥ 50, maximum 25% per company, 45% per sector; volatility is not filtered.",
    },
}


def _preference(row: dict, profile_key: str) -> dict:
    score = _f(row.get("alphaScore")) or 0.0
    mos = _f(row.get("marginOfSafety"))
    dy = _f(row.get("dividendYield"))
    vol = None
    stock = cse_data.get_stock(row["ticker"])
    if stock:
        vol = _f(stock.get("volatility"))
    q = _clamp(score / 100.0, 0.0, 1.0)
    v = _clamp(((mos if mos is not None else 0.0) + 0.15) / 0.45, 0.0, 1.0)
    inc = _clamp((dy if dy is not None else 0.0) / 0.06, 0.0, 1.0)
    risk_pen = _clamp(((vol if vol is not None else 35.0) - 25.0) / 50.0, 0.0, 1.0)
    pref = 0.55 * q + 0.35 * v + 0.10 * inc - 0.10 * risk_pen
    return {"preference": pref, "quality": q, "valuation": v, "income": inc, "riskPenalty": risk_pen, "volatility": vol, "marginOfSafety": mos, "score": score}


def _capped_weights(cands: list[dict], single_cap: float, sector_cap: float) -> dict[str, float]:
    """Iterative cap-and-redistribute so no single position or sector breaches its cap."""
    free = {c["ticker"]: c["_raw"] for c in cands}
    sectors = {c["ticker"]: c["sector"] for c in cands}
    fixed: dict[str, float] = {}
    if not free:
        return {}
    for _ in range(120):
        remaining = 1.0 - sum(fixed.values())
        if remaining <= 1e-9 or not free:
            break
        total_raw = sum(free.values())
        if total_raw <= 0:
            break
        w = {t: remaining * free[t] / total_raw for t in free}
        viol = [t for t in free if w[t] > single_cap + 1e-10]
        if viol:
            for t in viol:
                fixed[t] = single_cap
                del free[t]
            continue
        sec_tot: dict[str, float] = {}
        for t, val in fixed.items():
            sec_tot[sectors[t]] = sec_tot.get(sectors[t], 0.0) + val
        for t, val in w.items():
            sec_tot[sectors[t]] = sec_tot.get(sectors[t], 0.0) + val
        over = [s for s, val in sec_tot.items() if val > sector_cap + 1e-10]
        if over:
            s = over[0]
            fixed_sec = sum(val for t, val in fixed.items() if sectors[t] == s)
            room = max(0.0, sector_cap - fixed_sec)
            members = [t for t in free if sectors[t] == s]
            if not members:
                break
            sm = sum(w[t] for t in members)
            if sm <= 0:
                break
            for t in members:
                fixed[t] = room * w[t] / sm
                del free[t]
            continue
        return {**fixed, **w}
    out = dict(fixed)
    remaining = max(0.0, 1.0 - sum(out.values()))
    if free and remaining > 1e-9:
        total_raw = sum(free.values())
        for t in free:
            out[t] = remaining * free[t] / total_raw
    return out


def allocate(holdings=None, amount=100000.0, risk_profile="balanced", mode="fresh", include=None, exclude=None, max_positions=None) -> dict:
    """Deterministic hypothetical allocation across validated covered companies."""
    amount_val = _f(amount)
    if amount_val is None or amount_val <= 0:
        raise ValueError("amount must be a positive number")
    if amount_val > 1e15:
        raise ValueError("amount is too large")
    profile_key = (risk_profile or "balanced").lower()
    if profile_key not in RISK_PROFILES:
        raise ValueError("riskProfile must be conservative, balanced or aggressive")
    prof = RISK_PROFILES[profile_key]
    mode = (mode or "fresh").lower()
    if mode not in ("fresh", "rebalance"):
        raise ValueError("mode must be 'fresh' or 'rebalance'")
    max_pos = prof["maxPositions"]
    if max_positions is not None:
        try:
            mp = int(max_positions)
            max_pos = max(3, min(15, mp))
        except (TypeError, ValueError):
            pass
    include_set = {cse_data.resolve_ticker(t) for t in (include or []) if cse_data.resolve_ticker(t)}
    exclude_set = {cse_data.resolve_ticker(t) for t in (exclude or []) if cse_data.resolve_ticker(t)}
    warnings: list[str] = []

    existing = analyse_portfolio(holdings or [], 0) if mode == "rebalance" else None
    base_value = 0.0
    existing_rows = {}
    if existing:
        base_value = existing["totals"]["marketValue"]
        existing_rows = {r["ticker"]: r for r in existing["holdings"] if r.get("covered")}

    rows = research.list_covered()
    candidates = []
    rejected = []
    for row in rows:
        t = row["ticker"]
        if exclude_set and t in exclude_set:
            rejected.append({"ticker": t, "reason": "Excluded by user"})
            continue
        if include_set and t not in include_set and t not in existing_rows:
            continue
        reasons = []
        alpha = _f(row.get("alphaScore"))
        if alpha is None or alpha < prof["minScore"]:
            reasons.append(f"Alpha score below {prof['minScore']:.0f} (or unavailable)")
        if row.get("verdict") not in ("STRONG BUY", "BUY", "ACCUMULATE", "HOLD"):
            reasons.append(f"Model classification is {row.get('verdict')} (allocator requires HOLD or better)")
        elif row.get("verdict") == "HOLD" and (pref_check := _preference(row, profile_key))["preference"] < 0.35:
            reasons.append("HOLD classification with a weak composite preference score")
        if (row.get("redFlagCount") or 0) > prof["maxRedFlags"]:
            reasons.append(f"{row.get('redFlagCount')} red flag(s) exceed profile limit {prof['maxRedFlags']}")
        if row.get("validation") != "verified" and profile_key == "conservative":
            reasons.append("Extraction validation is not verified")
        if prof["maxVolatility"] is not None:
            vol = _preference(row, profile_key)["volatility"]
            if vol is not None and vol > prof["maxVolatility"]:
                reasons.append(f"Volatility {vol:.1f}% above profile limit {prof['maxVolatility']:.0f}%")
        if prof["minMarketCap"] and (_f(row.get("marketCap")) or 0) < prof["minMarketCap"]:
            reasons.append(f"Market cap below profile minimum {_money(prof['minMarketCap'])}")
        if reasons:
            rejected.append({"ticker": t, "reason": "; ".join(reasons)})
            continue
        pref = _preference(row, profile_key)
        if pref["preference"] <= 0.05:
            rejected.append({"ticker": t, "reason": "Composite preference score too low"})
            continue
        candidates.append({**row, **pref, "_raw": max(pref["preference"], 0.001) ** 2})
    candidates.sort(key=lambda c: (-c["preference"], -(c.get("marketCap") or 0)))

    selected = []
    sector_counts: dict[str, int] = {}
    for c in candidates:
        if len(selected) >= max_pos:
            break
        # Do not breach the per-sector count guide while alternatives exist
        if sector_counts.get(c["sector"], 0) >= prof["maxPerSector"]:
            continue
        selected.append(c)
        sector_counts[c["sector"]] = sector_counts.get(c["sector"], 0) + 1
    # If sector guide left slots unfilled, fill from remaining candidates
    if len(selected) < max_pos:
        chosen = {c["ticker"] for c in selected}
        for c in candidates:
            if len(selected) >= max_pos:
                break
            if c["ticker"] not in chosen:
                selected.append(c)
                chosen.add(c["ticker"])

    weights = _capped_weights(selected, prof["singleCap"], prof["sectorCap"]) if selected else {}
    # If caps left a material residual after all eligible candidates are in, allow residual cash (do not breach caps)
    invested_weight = sum(weights.values())
    unallocated_weight = max(0.0, 1.0 - invested_weight)
    total_value = amount_val + base_value
    allocations = []
    for c in selected:
        w = weights.get(c["ticker"], 0.0)
        target_amount = total_value * w
        item = {
            "ticker": c["ticker"], "code": c.get("ticker", "").split(".")[0], "name": c.get("name"), "sector": c.get("sector"),
            "weight": round(w, 4), "amount": round(target_amount, 2),
            "preference": round(c["preference"], 4),
            "components": {
                "alphaScore": c.get("alphaScore"), "quality": round(c["quality"], 3),
                "marginOfSafety": c.get("marginOfSafety"), "valuation": round(c["valuation"], 3),
                "dividendYield": c.get("dividendYield"), "income": round(c["income"], 3),
                "volatility": c["volatility"], "riskPenalty": round(c["riskPenalty"], 3),
            },
            "verdict": c.get("verdict"), "fairValue": c.get("fairValue"), "price": c.get("price"),
            "rationale": f"Alpha score {c.get('alphaScore')}/100, model margin of safety {(c['marginOfSafety'] * 100 if c.get('marginOfSafety') is not None else 0):.1f}%, classification {c.get('verdict')}.",
        }
        if mode == "rebalance":
            cur = existing_rows.get(c["ticker"])
            cur_amt = cur["marketValue"] if cur else 0.0
            delta = target_amount - cur_amt
            item["currentAmount"] = round(cur_amt, 2)
            item["currentWeight"] = round((cur_amt / total_value) if total_value > 0 else 0.0, 4)
            item["deltaAmount"] = round(delta, 2)
            item["action"] = "BUY" if delta > 0.005 * total_value else ("TRIM" if delta < -0.005 * total_value else "HOLD")
        allocations.append(item)
    if mode == "rebalance":
        in_model = {a["ticker"] for a in allocations}
        for t, cur in existing_rows.items():
            if t in in_model:
                continue
            # existing covered holding not selected by the model
            delta = -cur["marketValue"]
            allocations.append({
                "ticker": t, "code": cur.get("code"), "name": cur.get("name"), "sector": cur.get("sector"),
                "weight": 0.0, "amount": 0.0, "currentAmount": round(cur["marketValue"], 2),
                "currentWeight": round(cur["marketValue"] / total_value if total_value > 0 else 0.0, 4),
                "deltaAmount": round(delta, 2), "action": "EXIT (not selected)",
                "verdict": (cur.get("alpha") or {}).get("verdict"), "price": cur.get("price"),
                "preference": None,
                "rationale": "Not selected by the current model screen; model target weight is zero.",
            })
        uncovered_rows = [r for r in (existing["holdings"] if existing else []) if not r.get("covered")]
        for r in uncovered_rows:
            warnings.append(f"{r['ticker']} has no validated fundamentals — the rebalance model does not hold it and shows it as an exit candidate; review manually.")
            allocations.append({
                "ticker": r["ticker"], "code": r.get("code"), "name": r.get("name"), "sector": r.get("sector"),
                "weight": 0.0, "amount": 0.0, "currentAmount": round(r["marketValue"], 2),
                "currentWeight": round(r["marketValue"] / total_value if total_value > 0 else 0.0, 4),
                "deltaAmount": round(-r["marketValue"], 2), "action": "EXIT (no validated data)",
                "price": r.get("price"), "preference": None,
                "rationale": "No validated annual-report fundamentals — model cannot score it.",
            })
    notes = [
        "Hypothetical model allocation for illustration only — not investment advice or an order.",
        "Candidates are limited to companies with validated annual-report fundamentals and a model classification of HOLD or better; the model does not allocate to the rest of the CSE.",
        f"Preference score = 0.55 × fundamental quality + 0.35 × valuation discount + 0.10 × dividend yield − 0.10 × volatility penalty. Weights are proportional to preference², then capped at {prof['singleCap'] * 100:.0f}% per company and {prof['sectorCap'] * 100:.0f}% per sector.",
        "No transaction costs, taxes, liquidity constraints, broker limits or personal circumstances are modelled.",
    ]
    if unallocated_weight > 0.02:
        notes.append(
            f"{unallocated_weight * 100:.0f}% of the amount remains unallocated cash because eligible companies are limited by validated fundamentals coverage, the profile's verification rules and position caps. The model does not lower its criteria to force full investment."
        )
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "mode": mode, "amount": amount_val, "riskProfile": profile_key, "profileLabel": prof["label"],
        "profileNote": prof["note"], "maxPositions": max_pos,
        "totalValue": total_value, "existingValue": base_value,
        "investedWeight": round(invested_weight, 4), "investedAmount": round(total_value * invested_weight, 2),
        "unallocatedWeight": round(unallocated_weight, 4), "unallocatedAmount": round(total_value * unallocated_weight, 2),
        "allocations": allocations,
        "candidatesConsidered": len(candidates), "eligibleAfterFilters": len(selected),
        "rejectedSample": rejected[:12],
        "notes": notes, "warnings": warnings, "label": "assumption",
        "disclaimer": DISCLAIMER,
    }


def margin_analysis(holdings, cash=0, loan_amount=0, annual_rate=0.12, maintenance_pct=0.25, stress=None) -> dict:
    """Margin / leverage stress calculator. User inputs drive every assumption."""
    port = analyse_portfolio(holdings, cash)
    mv = port["totals"]["marketValue"]
    cash_val = port["totals"]["cash"]
    loan = _f(loan_amount)
    rate = _f(annual_rate)
    maint = _f(maintenance_pct)
    errors = []
    if loan is None or loan < 0:
        errors.append("loanAmount must be zero or positive")
        loan = 0.0
    if rate is None or rate < 0 or rate > 1:
        errors.append("annualRate must be between 0 and 1 (for example 0.12 for 12%)")
        rate = 0.0 if rate is None else _clamp(rate, 0.0, 1.0)
    if maint is None or maint < 0.05 or maint > 0.90:
        errors.append("maintenancePct must be between 0.05 and 0.90 (for example 0.25 for 25%)")
        maint = 0.25 if maint is None else _clamp(maint, 0.05, 0.90)
    if loan > 0 and mv <= 0:
        errors.append("A margin loan cannot be analysed against an empty securities portfolio")
    if stress is None:
        stress = [-0.10, -0.20, -0.30]
    clean_stress = []
    for s in stress[:8]:
        sv = _f(s)
        if sv is not None and -0.90 <= sv < 0:
            clean_stress.append(sv)
    if not clean_stress:
        clean_stress = [-0.10, -0.20, -0.30]

    net_equity = mv + cash_val - loan
    gross_exposure = mv
    leverage = (gross_exposure / net_equity) if net_equity > 0 else None
    loan_to_value = (loan / mv) if mv > 0 else None
    requirement = mv * maint
    excess = net_equity - requirement
    cushion = (excess / mv) if mv > 0 else None
    call = bool(mv > 0 and net_equity < requirement)
    # Market value at which net equity = maintenance requirement (cash and loan held constant)
    call_trigger_mv = ((loan - cash_val) / (1.0 - maint)) if (1.0 - maint) > 0 and loan > cash_val else 0.0
    decline_to_call = ((call_trigger_mv - mv) / mv) if (mv > 0 and call_trigger_mv > 0) else None
    annual_interest = loan * rate
    scenarios = []
    for shock in clean_stress:
        new_mv = mv * (1.0 + shock)
        new_equity = new_mv + cash_val - loan
        new_req = new_mv * maint
        scenarios.append({
            "shock": shock, "label": f"{shock * 100:.0f}%",
            "portfolioValue": round(new_mv, 2), "netEquity": round(new_equity, 2),
            "leverage": round((new_mv / new_equity), 3) if new_equity > 0 else None,
            "maintenanceRequirement": round(new_req, 2), "excess": round(new_equity - new_req, 2),
            "marginCall": bool(new_equity < new_req),
            "declinePct": round(shock, 4),
        })
    flags = []
    if mv == 0 and loan == 0:
        flags.append("Add holdings in your portfolio (or a loan against an existing portfolio) to run the margin analysis.")
    if call:
        flags.append("Net equity is already below the maintenance requirement at these inputs — a margin call would apply under the entered terms.")
    if leverage is not None and leverage > 2.0:
        flags.append(f"Leverage is {leverage:.2f}× — losses and margin calls are amplified.")
    if loan > 0 and rate > 0.25:
        flags.append(f"The entered annual margin rate ({rate * 100:.1f}%) is high; interest compounds against returns.")
    if loan == 0 and mv > 0:
        flags.append("No margin loan entered — the analysis shows an unlevered portfolio. Enter a loan amount to test leverage.")

    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "pricesAsOf": port["pricesAsOf"], "dataStatus": port["dataStatus"],
        "inputs": {"cash": cash_val, "loanAmount": loan, "annualRate": rate, "maintenancePct": maint, "stressShocks": clean_stress},
        "portfolio": {"holdingsCount": len(port["holdings"]), "marketValue": mv, "holdings": [
            {"ticker": r["ticker"], "name": r["name"], "marketValue": r["marketValue"], "weight": r["weight"]} for r in port["holdings"]
        ]},
        "metrics": {
            "securitiesValue": mv, "cash": cash_val, "loan": loan,
            "netEquity": net_equity, "grossExposure": gross_exposure,
            "leverage": leverage, "loanToValue": loan_to_value,
            "maintenanceRequirement": requirement, "maintenanceExcess": excess,
            "maintenanceCushionPct": cushion, "marginCall": call,
            "callTriggerPortfolioValue": round(call_trigger_mv, 2) if call_trigger_mv > 0 else None,
            "declineToCallPct": decline_to_call,
            "annualInterest": annual_interest, "monthlyInterest": annual_interest / 12.0, "dailyInterest": annual_interest / 365.0,
            "label": "calculation",
        },
        "scenarios": scenarios,
        "flags": flags, "validationErrors": errors,
        "assumptions": [
            "Loan amount, annual interest rate, cash balance and maintenance requirement are user inputs — confirm actual terms with your broker.",
            "Maintenance requirement is modelled as a percentage of current securities market value; some brokers use tiered or per-security requirements.",
            "Interest is simple loan × rate; compounding, fees, taxes and forced-sale costs are not modelled.",
            "Call trigger assumes cash and loan stay constant while securities prices fall uniformly.",
        ],
        "note": "Educational stress test only — not a margin offer, broker quote or investment advice.",
        "disclaimer": DISCLAIMER, "label": "assumption",
    }
