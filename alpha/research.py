"""CSE Alpha research orchestrator — combines verified fundamentals, scoring,
valuation, verdict logic, data-quality reporting and citations for one company.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone

from . import cse_data, cse_feed, fundamentals as F, scoring, status, valuation as V

DISCLAIMER = (
    "General information only — not investment advice, a solicitation or a guarantee of returns. "
    "CSE Alpha combines reported annual-report facts, transparent calculations, stated assumptions and "
    "rule-based estimates. Verify every figure against the cited CSE filing and consult a licensed adviser "
    "before investing. Simply CSE does not execute trades."
)

PCT_KEYS = {
    "revenue_growth", "earnings_growth", "eps_growth", "dps_growth", "equity_growth",
    "gross_margin", "operating_margin", "net_margin", "ebitda_margin", "fcf_margin",
    "roe", "roa", "roic", "dividend_yield", "payout_ratio", "capex_intensity",
    "effective_tax_rate", "equity_ratio",
}
X_KEYS = {
    "pe", "pb", "debt_to_equity", "interest_coverage", "current_ratio", "quick_ratio",
    "net_debt_to_ebitda", "dividend_coverage", "cash_conversion",
}
PER_SHARE_KEYS = {"eps", "dps", "bvps", "nav_reported", "price"}
MONEY_KEYS = {
    "revenue", "total_income", "gross_profit", "operating_profit", "ebitda", "finance_income",
    "finance_cost", "net_interest_income", "pbt", "tax", "profit", "profit_attributable",
    "total_assets", "total_equity", "equity_parent", "total_liabilities", "cash", "receivables",
    "inventories", "payables", "current_assets", "current_liabilities", "borrowings",
    "lease_liabilities", "debt_securities", "total_debt", "net_debt", "working_capital",
    "cfo", "cfi", "cff", "capex", "depreciation", "fcf", "dividends_paid", "market_cap",
}
DAYS_KEYS = {"inventory_days", "receivable_days", "payable_days"}


def _fmt_money(v: float) -> str:
    sign = "−" if v < 0 else ""
    a = abs(v)
    if a >= 1e12:
        return f"{sign}Rs {a / 1e12:,.2f}T"
    if a >= 1e9:
        return f"{sign}Rs {a / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}Rs {a / 1e6:,.2f}M"
    if a >= 1e3:
        return f"{sign}Rs {a / 1e3:,.1f}K"
    return f"{sign}Rs {a:,.0f}"


def format_metric(key: str, val) -> str:
    if val is None:
        return "Data unavailable"
    try:
        v = float(val)
    except (TypeError, ValueError):
        return "Data unavailable"
    if not math.isfinite(v):
        return "Data unavailable"
    if key in PCT_KEYS:
        return f"{v * 100:,.2f}%"
    if key in X_KEYS:
        return f"{v:,.2f}×"
    if key in PER_SHARE_KEYS:
        return ("−Rs " if v < 0 else "Rs ") + f"{abs(v):,.2f}"
    if key in MONEY_KEYS:
        return _fmt_money(v)
    if key in DAYS_KEYS:
        return f"{v:,.0f} days"
    return f"{v:,.2f}"


KEY_METRIC_GROUPS = [
    ("Returns & profitability", ["roe", "roa", "roic", "gross_margin", "operating_margin", "net_margin", "ebitda_margin"]),
    ("Per share & valuation", ["eps", "bvps", "nav_reported", "pe", "pb", "dividend_yield", "payout_ratio"]),
    ("Growth", ["revenue_growth", "earnings_growth", "eps_growth", "dps_growth", "equity_growth"]),
    ("Cash flow & quality", ["cfo", "capex", "fcf", "fcf_margin", "cash_conversion", "depreciation"]),
    ("Balance sheet", ["total_assets", "total_equity", "total_debt", "net_debt", "cash", "debt_to_equity", "equity_ratio", "interest_coverage", "current_ratio", "quick_ratio", "net_debt_to_ebitda", "working_capital"]),
    ("Dividends", ["dps", "dividends_paid", "dividend_coverage"]),
]


def metrics_payload(metrics: dict) -> dict:
    out = []
    for group, keys in KEY_METRIC_GROUPS:
        rows = []
        for key in keys:
            meta = F.METRIC_META.get(key)
            if not meta:
                continue
            label, kind, formula = meta
            val = metrics.get(key)
            rows.append({
                "key": key, "label": label, "kind": kind, "formula": formula,
                "value": val, "display": format_metric(key, val), "available": val is not None,
            })
        out.append({"group": group, "rows": rows})
    return {"groups": out}


def _validation_summary(company: dict) -> dict:
    v = company.get("validation") or {}
    return {
        "status": v.get("status") or "unverified",
        "passed": v.get("passed") or 0,
        "failed": v.get("failed") or 0,
        "checks": v.get("checks") or [],
    }


def _stock_payload(stock: dict) -> dict:
    keys = [
        "ticker", "code", "name", "sector", "board", "price", "change", "changePct", "previousClose",
        "open", "high", "low", "volume", "volumeText", "trades", "turnover", "turnoverText", "marketCap",
        "marketCapText", "sharesIssued", "betaASPI", "betaSPSL", "volatility", "high52", "low52",
        "rangePos", "returns", "lens", "overall", "summary", "website", "issueDate", "logo", "reports",
        "announcements", "dayRange", "lastTradedTime",
    ]
    return {k: stock.get(k) for k in keys if k in stock}


def _strengths_risks(score: dict, metrics: dict, valuation: dict, validation: dict, profile_key: str) -> tuple[list[str], list[str]]:
    strengths, risks = [], []
    if validation.get("status") == "verified":
        strengths.append(f"Extraction validation passed {validation.get('passed', 0)}/{validation.get('passed', 0) + validation.get('failed', 0) if (validation.get('passed') or validation.get('failed')) else validation.get('passed', 0)} accounting checks against the annual report.")
    elif validation.get("status") == "partial":
        risks.append(f"Extraction validation is partial ({validation.get('passed', 0)} passed, {validation.get('failed', 0)} failed) — review the failed check(s) before relying on the score.")
    by_key = {c["key"]: c for c in score["categories"]}
    for cat in score["categories"]:
        if cat["available"] and cat["score"] >= 75:
            strengths.append(f"{cat['label']} scores {cat['score']:.0f}/100 within its category (weight {cat['weight']}%).")
        elif cat["available"] and cat["score"] < 40:
            risks.append(f"{cat['label']} is weak at {cat['score']:.0f}/100 within its category.")
    roe = metrics.get("roe")
    if roe is not None and roe >= 0.15:
        strengths.append(f"Return on equity is {roe * 100:.1f}% on average attributable equity.")
    cc = metrics.get("cash_conversion")
    if cc is not None and cc >= 1.0:
        strengths.append(f"Operating cash flow covers attributable profit at {cc:.2f}×.")
    elif cc is not None and cc < 0.5:
        risks.append(f"Cash conversion is low at {cc:.2f}× — reported profit is not converting into operating cash.")
    de = metrics.get("debt_to_equity")
    if profile_key != "bank" and de is not None and de > 2.0:
        risks.append(f"Debt/equity is elevated at {de:.2f}×.")
    ic = metrics.get("interest_coverage")
    if ic is not None and ic < 2.0:
        risks.append(f"Interest cover is thin at {ic:.2f}×.")
    applicable = valuation.get("applicableMethods") or []
    if valuation.get("central") is None:
        risks.append("No valuation method was applicable — verified fundamental inputs are incomplete.")
    elif len(applicable) == 1:
        risks.append(f"Fair value relies on a single method ({V.METHOD_LABELS.get(applicable[0], applicable[0])}); treat it with wider uncertainty.")
    unavailable_methods = [m for m in valuation.get("methods", []) if not m.get("applicable")]
    if unavailable_methods and valuation.get("central") is not None:
        risks.append("Not applied: " + "; ".join(f"{m['label']} ({m.get('reason')})" for m in unavailable_methods[:3]))
    if score.get("coverage", 0) < 0.75:
        risks.append(f"Category coverage is {score.get('coveragePct', 0):.0f}% — several score inputs are unavailable, which lowers confidence.")
    return strengths[:8], risks[:9]


def _sources(stock: dict, company: dict | None, feed_status: dict, snap: dict) -> list[dict]:
    src = [{
        "type": "market", "name": snap["active"]["source"],
        "url": snap["active"]["sourceUrl"], "asOf": snap["active"]["asOf"],
        "badge": snap["active"]["mode"],
        "note": snap["active"]["note"],
    }]
    if company:
        rep = company.get("report") or {}
        src.append({
            "type": "annual_report", "name": rep.get("title") or "Annual report",
            "url": rep.get("url"), "asOf": rep.get("date"), "badge": "REPORTED",
            "note": f"{company.get('pages', '?')} pages · reporting unit {(company.get('unit') or {}).get('evidence') or 'unknown'} · fact citations link to exact PDF pages.",
        })
    src.append({
        "type": "method", "name": "CSE Alpha deterministic research engine",
        "url": None, "asOf": datetime.now(timezone.utc).isoformat(), "badge": "CALCULATION / ESTIMATE / INFERENCE",
        "note": "Formulas, assumptions and verdict rules are shown in the analysis. Optional LLM wording never overwrites reported figures.",
    })
    if feed_status.get("configured"):
        src.append({
            "type": "feed", "name": f"Licensed CSE feed ({feed_status.get('product')})",
            "url": None, "asOf": feed_status.get("lastSuccessAt"), "badge": feed_status.get("mode"),
            "note": feed_status.get("note"),
        })
    return src


def analyse(ticker: str, assumptions: dict | None = None, sotp_input: dict | None = None) -> dict:
    stock = cse_data.get_stock(ticker)
    if not stock:
        raise KeyError(f"Unknown ticker: {ticker}")
    company = F.get_company(stock["ticker"])
    snap = status.snapshot_status()
    feed_status = snap["licensedFeed"]
    now = datetime.now(timezone.utc).isoformat()
    base = {
        "ticker": stock["ticker"], "name": stock.get("name"), "sector": stock.get("sector"),
        "generatedAt": now, "dataAsOf": snap["active"]["asOf"],
        "dataStatus": snap["active"], "feedStatus": feed_status,
        "stock": _stock_payload(stock), "disclaimer": DISCLAIMER, "analysisVersion": "1.0",
    }
    if not company:
        covered = F.coverage_summary()
        return {
            **base,
            "covered": False, "fundamentalsAvailable": False,
            "report": None, "validation": None, "metrics": {"groups": []}, "metricsRaw": {},
            "score": None, "valuation": None,
            "verdict": {
                "available": False, "verdict": "WAIT",
                "reasons": ["Verified fundamentals have not been extracted for this company from its annual report yet. No fair value, fundamental score or buy/sell classification is issued."],
                "redFlags": [], "buyZone": None, "label": "inference",
            },
            "statements": {"income": [], "balance": [], "cashflow": [], "perShare": []},
            "facts": [], "sources": _sources(stock, None, feed_status, snap),
            "strengths": [], "risks": ["Fundamental data unavailable — valuation, fundamental score and buying-zone analysis are not issued to avoid inventing figures."],
            "coverage": {
                "fundamentalsCovered": covered["coveredStocks"], "universe": covered["totalStocks"],
                "note": "Coverage grows only when an annual report has been downloaded, parsed and validated. Figures are never estimated to fill gaps.",
            },
            "methodology": {
                "valuation": "Not run — verified annual-report facts are unavailable.",
                "score": "Not run — verified annual-report facts are unavailable.",
                "verdict": "WAIT until a validated annual report is processed.",
            },
            "missingData": ["annual report extraction"],
            "profile": F.sector_profile(stock)[0],
        }

    facts = company.get("facts") or {}
    metrics = F.compute_metrics(stock, company)
    metrics["_extra"]["dps_known"] = "dps" in facts
    profile_key, profile = F.sector_profile(stock)
    validation = _validation_summary(company)
    assumptions_sanitized, assumption_notes = V.sanitize_assumptions(assumptions or {})
    benchmarks = V.peer_benchmarks(stock, metrics)
    pre_score = scoring.score_company(stock, metrics, profile_key, benchmarks, company.get("validation") or {})
    quality_pct = (pre_score.get("score") or 50) / 100.0
    valuation = V.value_company(stock, metrics, profile_key, profile, quality_pct, assumptions_sanitized, sotp_input)
    valuation["assumptionNotesApplied"] = assumption_notes
    flags = metrics["_extra"]["flags"]
    zones = V.buying_zones(stock, metrics, valuation, pre_score, flags)
    red_flags = list(zones.get("redFlags") or [])
    for ch in validation.get("checks", []):
        if not ch.get("passed"):
            red_flags.append(f"Validation check failed: {ch.get('name')} — {ch.get('detail')}")
    strengths, risks = _strengths_risks(pre_score, metrics, valuation, validation, profile_key)
    # Missing data list — explicit, never estimated
    missing = []
    for key, meta in F.METRIC_META.items():
        if key in ("shares", "price", "market_cap", "net_interest_margin_note"):
            continue
        if metrics.get(key) is None:
            label = meta[0]
            if label not in missing:
                missing.append(label)
    # Attach source line counts; citations are carried on facts and statements.
    facts_cited = []
    for key, item in facts.items():
        facts_cited.append({
            "key": key, "label": item.get("label"), "value": item.get("value"), "prior": item.get("prior"),
            "page": item.get("page"), "sourceLine": item.get("source_line"), "confidence": item.get("confidence"),
            "sourceUrl": item.get("source_url") or (company.get("report") or {}).get("url"),
            "statement": item.get("statement"), "note": item.get("note"),
        })
    report = company.get("report") or {}
    unit = company.get("unit") or {}
    return {
        **base,
        "covered": True, "fundamentalsAvailable": True,
        "report": report, "unit": unit, "pages": company.get("pages"),
        "validation": validation,
        "score": pre_score, "valuation": valuation, "verdict": zones,
        "metrics": metrics_payload(metrics), "metricsRaw": {k: v for k, v in metrics.items() if k != "_extra"},
        "extra": {k: v for k, v in (metrics.get("_extra") or {}).items() if k != "dps_fact"},
        "statements": F.format_statement_rows(company, metrics),
        "facts": facts_cited,
        "sources": _sources(stock, company, feed_status, snap),
        "strengths": strengths, "risks": risks, "redFlags": red_flags,
        "missingData": missing[:24],
        "profile": profile_key, "profileInfo": profile,
        "benchmarks": benchmarks,
        "sotp": valuation.get("methods", [])[-1] if any(m.get("key") == "sotp" for m in valuation.get("methods", [])) else None,
        "methodology": {
            "valuation": profile["valuation"],
            "score": pre_score.get("method"),
            "verdict": "Classification requires adequate data coverage, a fundamental score threshold, an explicit margin of safety and no unresolved red flags. Fair value is an estimate, not a target price.",
            "currency": "LKR",
            "reporting_unit": unit.get("evidence"),
            "period": f"Year ended {str(report.get('date') or '')[:10]} (annual report published {str(report.get('date') or '')[:10]})",
        },
    }


def list_covered() -> list[dict]:
    """Compact analyses for covered companies (rankings, screener, dividends)."""
    comps = F.covered_companies()
    out = []
    for ticker in comps:
        try:
            a = analyse(ticker)
        except Exception:
            continue
        if not a.get("covered"):
            continue
        val = a["valuation"] or {}
        out.append({
            "ticker": a["ticker"], "name": a["name"], "sector": a["sector"],
            "price": a["stock"].get("price"), "changePct": a["stock"].get("changePct"),
            "marketCap": a["stock"].get("marketCap"), "marketCapText": a["stock"].get("marketCapText"),
            "alphaScore": (a["score"] or {}).get("score"), "scoreBand": (a["score"] or {}).get("band"),
            "coveragePct": (a["score"] or {}).get("coveragePct"), "confidence": (a["score"] or {}).get("confidence"),
            "validation": (a["validation"] or {}).get("status"),
            "verdict": (a["verdict"] or {}).get("verdict"),
            "fairValue": val.get("central"), "bear": val.get("bear"), "bull": val.get("bull"),
            "buyBelow": ((a["verdict"] or {}).get("buyZone") or {}).get("buyBelow"),
            "strongBuyBelow": ((a["verdict"] or {}).get("buyZone") or {}).get("strongBuyBelow"),
            "upside": (a["verdict"] or {}).get("upside"),
            "marginOfSafety": (a["verdict"] or {}).get("marginOfSafety"),
            "pe": a["metricsRaw"].get("pe"), "pb": a["metricsRaw"].get("pb"),
            "roe": a["metricsRaw"].get("roe"), "roa": a["metricsRaw"].get("roa"),
            "dividendYield": a["metricsRaw"].get("dividend_yield"),
            "dps": a["metricsRaw"].get("dps"), "payoutRatio": a["metricsRaw"].get("payout_ratio"),
            "dpsGrowth": a["metricsRaw"].get("dps_growth"),
            "dividendCoverage": a["metricsRaw"].get("dividend_coverage"),
            "dividendsPaid": a["metricsRaw"].get("dividends_paid"),
            "revenueGrowth": a["metricsRaw"].get("revenue_growth"),
            "earningsGrowth": a["metricsRaw"].get("earnings_growth"),
            "netMargin": a["metricsRaw"].get("net_margin"),
            "debtToEquity": a["metricsRaw"].get("debt_to_equity"),
            "currentRatio": a["metricsRaw"].get("current_ratio"),
            "fcf": a["metricsRaw"].get("fcf"),
            "marketLens": a["stock"].get("overall"),
            "redFlagCount": len(a.get("redFlags") or []),
            "reportUrl": (a.get("report") or {}).get("url"),
            "reportTitle": (a.get("report") or {}).get("title"),
            "reportDate": (a.get("report") or {}).get("date"),
            "dataStatus": a["dataStatus"]["mode"],
            "reasons": (a["verdict"] or {}).get("reasons") or [],
        })
    out.sort(key=lambda x: (-(x["alphaScore"] if x["alphaScore"] is not None else -1), -(x["marketCap"] or 0)))
    return out


def screener_universe() -> dict:
    covered = {r["ticker"]: r for r in list_covered()}
    rows = []
    for s in cse_data.stocks():
        c = covered.get(s["ticker"])
        rows.append({
            "ticker": s["ticker"], "code": s.get("code"), "name": s.get("name"), "sector": s.get("sector"),
            "price": s.get("price"), "marketCap": s.get("marketCap"), "covered": bool(c),
            "alpha": c or None,
        })
    return {"rows": rows, "coveredCount": len(covered), "total": len(rows)}


def rankings(kind: str = "alpha", sector: str | None = None, limit: int = 25) -> dict:
    rows = list_covered()
    if sector and sector != "All sectors":
        rows = [r for r in rows if r.get("sector") == sector]
    kind = (kind or "alpha").lower()
    if kind == "dividend":
        rows = [r for r in rows if r.get("dividendYield") is not None or r.get("dps") is not None]
        rows.sort(key=lambda r: (-(r.get("dividendYield") if r.get("dividendYield") is not None else -1), -(r.get("alphaScore") or 0)))
    elif kind == "value":
        rows.sort(key=lambda r: (-(r.get("marginOfSafety") if r.get("marginOfSafety") is not None else -9), -(r.get("alphaScore") or 0)))
    elif kind == "quality":
        rows.sort(key=lambda r: (-(r.get("alphaScore") or -1), -(r.get("roe") or -9)))
    elif kind == "lowpe":
        rows = [r for r in rows if r.get("pe") is not None and r.get("pe") > 0]
        rows.sort(key=lambda r: r["pe"])
    else:
        rows.sort(key=lambda r: (-(r.get("alphaScore") if r.get("alphaScore") is not None else -1), -(r.get("marketCap") or 0)))
    return {
        "kind": kind, "sector": sector or "All sectors", "total": len(rows),
        "rows": rows[: max(1, min(100, limit))],
        "note": "Only companies with validated annual-report fundamentals are ranked. Ranks are research screens, not recommendations.",
        "generatedAt": datetime.now(timezone.utc).isoformat(),
    }


def dividends_table() -> dict:
    rows = []
    for r in list_covered():
        if r.get("dps") is None and r.get("dividendsPaid") is None:
            continue
        rows.append({
            "ticker": r["ticker"], "name": r["name"], "sector": r["sector"], "price": r["price"],
            "dps": r["dps"], "dividendYield": r["dividendYield"], "payoutRatio": r["payoutRatio"],
            "dpsGrowth": r["dpsGrowth"], "dividendCoverage": r["dividendCoverage"],
            "dividendsPaid": r["dividendsPaid"], "alphaScore": r["alphaScore"],
            "verdict": r["verdict"], "reportUrl": r["reportUrl"], "reportDate": r["reportDate"],
            "validation": r["validation"],
            "note": "DPS is taken from the face of the income statement; where it is not printed the yield is shown as unavailable. Dividends paid is from the cash-flow statement.",
        })
    rows.sort(key=lambda r: (-(r["dividendYield"] if r["dividendYield"] is not None else -1), -(r["alphaScore"] or 0)))
    return {"rows": rows, "count": len(rows), "note": "Past dividends are not a forecast. Check the cited annual report and CSE corporate-action announcements before relying on any dividend figure."}
