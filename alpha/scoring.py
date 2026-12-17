"""Transparent fundamental scoring model (9 weighted categories, 100 points).

The score is a deterministic rule-based composite of reported fundamentals,
calculated ratios and observable market data. It is **not** a recommendation,
a target price or a probability of returns. Missing inputs reduce coverage and
the weights of available categories are re-normalised — missing data is never
estimated or silently replaced with zero.
"""
from __future__ import annotations

import math

CATEGORIES = [
    ("profitability", "Profitability", 14),
    ("growth", "Growth", 12),
    ("cash_quality", "Cash quality", 13),
    ("balance_sheet", "Balance-sheet strength", 14),
    ("valuation", "Valuation", 16),
    ("dividends", "Shareholder returns", 8),
    ("liquidity", "Liquidity", 6),
    ("size_market", "Size & market liquidity", 7),
    ("market_momentum", "Market Lens (price & activity)", 10),
]
TOTAL_WEIGHT = sum(w for _, _, w in CATEGORIES)

BANDS = {
    "Excellent": (80, "#0E6D5E"),
    "Strong": (65, "#17856C"),
    "Balanced": (50, "#8A6417"),
    "Weak": (35, "#B87333"),
    "Poor": (0, "#C2503E"),
}


def _f(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def interp(value, points, clamp_value=True):
    """Piecewise-linear interpolation over [(x, score), ...] sorted by x."""
    x = _f(value)
    if x is None or not points:
        return None
    pts = sorted(points, key=lambda p: p[0])
    if clamp_value:
        x = max(pts[0][0], min(pts[-1][0], x))
    if x <= pts[0][0]:
        return pts[0][1]
    if x >= pts[-1][0]:
        return pts[-1][1]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if x0 <= x <= x1:
            if x1 == x0:
                return float(y1)
            t = (x - x0) / (x1 - x0)
            return y0 + (y1 - y0) * t
    return pts[-1][1]


def _comp(label, value, display, score, basis):
    if value is None or score is None:
        return None
    return {
        "label": label,
        "value": value,
        "display": display,
        "score": round(float(max(0.0, min(100.0, score))), 1),
        "basis": basis,
    }


def _fmt_pct(v):
    return f"{v * 100:.1f}%"


def _category(key, label, weight, components):
    comps = [c for c in components if c]
    if not comps:
        return {"key": key, "label": label, "weight": weight, "score": None, "available": False, "components": [],
                "note": "Data unavailable — category excluded and weight re-normalised."}
    score = sum(c["score"] for c in comps) / len(comps)
    return {"key": key, "label": label, "weight": weight, "score": round(score, 1), "available": True, "components": comps}


def score_company(stock: dict, metrics: dict, profile_key: str, benchmarks: dict | None = None, validation: dict | None = None) -> dict:
    """Return the 9-category score with full component-level transparency."""
    benchmarks = benchmarks or {}
    extra = metrics.get("_extra") or {}
    is_bank = profile_key == "bank"
    is_financial = profile_key in ("bank", "financial")

    # 1 — Profitability
    c = []
    roe = _f(metrics.get("roe"))
    if roe is not None:
        c.append(_comp("Return on equity (ROE)", roe, _fmt_pct(roe), interp(roe, [
            (-0.20, 0), (-0.05, 10), (0, 20), (0.04, 38), (0.08, 55), (0.12, 70), (0.16, 84), (0.20, 95), (0.25, 100)]),
            "Attributable profit ÷ average equity attributable to owners"))
    roa = _f(metrics.get("roa"))
    if roa is not None and is_bank:
        c.append(_comp("Return on assets (ROA)", roa, _fmt_pct(roa), interp(roa, [
            (-0.01, 0), (0, 15), (0.005, 38), (0.01, 56), (0.015, 72), (0.02, 84), (0.03, 96), (0.04, 100)]),
            "Profit for the year ÷ average total assets (bank model)"))
    if not is_bank:
        om = _f(metrics.get("operating_margin"))
        if om is not None:
            c.append(_comp("Operating margin", om, _fmt_pct(om), interp(om, [
                (-0.10, 0), (0, 25), (0.05, 45), (0.10, 62), (0.15, 78), (0.20, 90), (0.28, 100)]),
                "Operating profit ÷ revenue"))
    profitability = _category("profitability", "Profitability", 14, c)

    # 2 — Growth
    c = []
    rg = _f(metrics.get("revenue_growth"))
    rev_label = "Total operating income growth" if is_bank else "Revenue growth"
    if rg is not None:
        c.append(_comp(rev_label, rg, _fmt_pct(rg), interp(rg, [
            (-0.25, 0), (-0.10, 18), (-0.03, 32), (0, 42), (0.05, 56), (0.10, 70), (0.15, 82), (0.25, 94), (0.35, 100)]),
            "Year-on-year change in reported revenue / total operating income"))
    eg = _f(metrics.get("eps_growth"))
    if eg is None:
        eg = _f(metrics.get("earnings_growth"))
        eg_label = "Attributable earnings growth"
    else:
        eg_label = "EPS growth"
    if eg is not None:
        c.append(_comp(eg_label, eg, _fmt_pct(eg), interp(eg, [
            (-0.35, 0), (-0.15, 16), (-0.05, 32), (0, 42), (0.05, 56), (0.10, 70), (0.20, 86), (0.35, 100)]),
            "Year-on-year change in reported EPS or attributable profit"))
    growth = _category("growth", "Growth", 12, c)

    # 3 — Cash quality
    c = []
    cc = _f(metrics.get("cash_conversion"))
    if cc is not None:
        c.append(_comp("Cash conversion (CFO ÷ attributable profit)", cc, f"{cc:.2f}×", interp(cc, [
            (-0.5, 0), (0, 5), (0.2, 25), (0.5, 52), (0.8, 76), (1.0, 90), (1.2, 100), (2.0, 100)]),
            "Operating cash flow ÷ profit attributable to owners"))
    fcf_m = _f(metrics.get("fcf_margin"))
    if fcf_m is not None and not is_bank:
        c.append(_comp("Free-cash-flow margin", fcf_m, _fmt_pct(fcf_m), interp(fcf_m, [
            (-0.08, 0), (-0.02, 12), (0, 30), (0.03, 52), (0.06, 72), (0.10, 86), (0.15, 100)]),
            "(Operating cash flow − capex) ÷ revenue"))
    cash_quality = _category("cash_quality", "Cash quality", 13, c)

    # 4 — Balance sheet
    c = []
    er = _f(metrics.get("equity_ratio"))
    if er is not None:
        c.append(_comp("Equity / total assets", er, _fmt_pct(er), interp(er, [
            (-0.1, 0), (0, 5), (0.05, 22), (0.10, 42), (0.18, 62), (0.25, 76), (0.35, 90), (0.45, 100)]),
            "Total equity ÷ total assets"))
    if not is_bank:
        de = _f(metrics.get("debt_to_equity"))
        if de is not None:
            c.append(_comp("Debt / equity", de, f"{de:.2f}×", interp(de, [
                (0, 100), (0.25, 90), (0.5, 78), (1.0, 60), (1.5, 42), (2.0, 26), (3.0, 9), (5.0, 0)]),
                "Total debt (borrowings + leases + debt securities) ÷ total equity"))
        ic = _f(metrics.get("interest_coverage"))
        if ic is not None and ic >= 0:
            c.append(_comp("Interest cover", ic, f"{ic:.1f}×", interp(ic, [
                (0, 0), (1, 14), (2, 38), (3, 58), (5, 78), (8, 92), (12, 100), (25, 100)]),
                "Operating profit ÷ |finance cost|"))
    if is_bank and not c:
        c.append(None)
    balance = _category("balance_sheet", "Balance-sheet strength", 14, c)

    # 5 — Valuation
    c = []
    pe = _f(metrics.get("pe"))
    if pe is not None and pe > 0:
        bench_pe = _f(benchmarks.get("peBenchmark"))
        if bench_pe and bench_pe > 0:
            ratio = pe / bench_pe
            sc = interp(ratio, [(0.3, 100), (0.5, 98), (0.6, 94), (0.8, 82), (1.0, 65), (1.2, 48), (1.5, 28), (2.0, 10), (3.0, 0)])
            basis = f"Trailing P/E {pe:.1f}× versus benchmark {bench_pe:.2f}× (ratio {ratio:.2f}×)"
        else:
            sc = interp(pe, [(3, 100), (5, 100), (8, 92), (10, 82), (12, 70), (15, 55), (20, 38), (25, 25), (35, 10), (50, 0)])
            basis = f"Trailing P/E {pe:.1f}× (no peer benchmark; absolute scale)"
        c.append(_comp("P/E (trailing)", pe, f"{pe:.1f}×", sc, basis))
    pb = _f(metrics.get("pb"))
    if pb is not None and pb > 0:
        bench_pb = _f(benchmarks.get("pbBenchmark"))
        if bench_pb and bench_pb > 0:
            ratio = pb / bench_pb
            sc = interp(ratio, [(0.3, 100), (0.5, 96), (0.6, 91), (0.8, 79), (1.0, 65), (1.3, 46), (1.7, 26), (2.5, 8), (3.5, 0)])
            basis = f"P/B {pb:.2f}× versus benchmark {bench_pb:.2f}× (ratio {ratio:.2f}×)"
        else:
            sc = interp(pb, [(0.3, 100), (0.4, 100), (0.6, 92), (0.8, 82), (1.0, 70), (1.5, 50), (2.0, 35), (3.0, 20), (5.0, 5), (8.0, 0)])
            basis = f"P/B {pb:.2f}× (no peer benchmark; absolute scale)"
        c.append(_comp("P/B", pb, f"{pb:.2f}×", sc, basis))
    if not is_financial:
        fcf, mcap = _f(metrics.get("fcf")), _f(metrics.get("market_cap"))
        if fcf is not None and mcap and mcap > 0:
            fy = fcf / mcap
            c.append(_comp("Free-cash-flow yield", fy, _fmt_pct(fy), interp(fy, [
                (-0.05, 0), (-0.01, 12), (0, 26), (0.03, 46), (0.05, 62), (0.08, 82), (0.12, 100)]),
                "Free cash flow ÷ market capitalisation"))
    valuation = _category("valuation", "Valuation", 16, c)

    # 6 — Shareholder returns
    c = []
    dps_fact = extra.get("dps_fact")  # optional: whether DPS was actually reported
    dps = _f(metrics.get("dps"))
    dps_known = extra.get("dps_known")
    if dps_known is False or (dps_known is None and dps is None):
        dividends = _category("dividends", "Shareholder returns", 8, [])
        dividends["note"] = "DPS was not found on the face of the income statement — category excluded rather than assumed to be zero."
    elif dps is not None and dps <= 0:
        dividends = _category("dividends", "Shareholder returns", 8, [
            _comp("Dividend per share", dps, "Rs 0.00", 0, "Reported DPS is zero — no cash dividend on the face of the income statement")])
    else:
        if dps is not None:
            dy = _f(metrics.get("dividend_yield"))
            if dy is not None:
                c.append(_comp("Dividend yield", dy, _fmt_pct(dy), interp(dy, [
                    (0, 0), (0.005, 18), (0.01, 30), (0.02, 48), (0.03, 64), (0.045, 82), (0.06, 96), (0.08, 100)]),
                    "Reported DPS ÷ current share price"))
            payout = _f(metrics.get("payout_ratio"))
            if payout is not None:
                c.append(_comp("Dividend payout ratio", payout, _fmt_pct(payout), interp(payout, [
                    (0, 70), (0.15, 88), (0.30, 98), (0.40, 100), (0.60, 84), (0.75, 64), (0.90, 40), (1.0, 24), (1.3, 0)]),
                    "Reported DPS ÷ reported basic EPS"))
            dg = _f(metrics.get("dps_growth"))
            if dg is not None:
                c.append(_comp("DPS growth", dg, _fmt_pct(dg), interp(dg, [
                    (-0.30, 0), (-0.10, 20), (0, 44), (0.05, 60), (0.10, 76), (0.20, 92), (0.30, 100)]),
                    "Year-on-year change in reported DPS"))
        dividends = _category("dividends", "Shareholder returns", 8, c)

    # 7 — Liquidity
    c = []
    cr = _f(metrics.get("current_ratio"))
    if cr is not None:
        c.append(_comp("Current ratio", cr, f"{cr:.2f}×", interp(cr, [
            (0, 0), (0.5, 14), (0.8, 30), (1.0, 45), (1.2, 60), (1.5, 78), (2.0, 92), (3.0, 100), (4.0, 100)]),
            "Current assets ÷ current liabilities"))
    qr = _f(metrics.get("quick_ratio"))
    if qr is not None:
        c.append(_comp("Quick ratio", qr, f"{qr:.2f}×", interp(qr, [
            (0, 0), (0.4, 14), (0.7, 32), (1.0, 55), (1.3, 76), (1.7, 92), (2.2, 100)]),
            "(Current assets − inventories) ÷ current liabilities"))
    liquidity = _category("liquidity", "Liquidity", 6, c)
    if is_bank:
        liquidity["note"] = "Current ratio is not a meaningful bank metric; category excluded. Liquidity is assessed through the equity/assets buffer in the balance-sheet category."

    # 8 — Size & market liquidity
    c = []
    mcap = _f(metrics.get("market_cap"))
    if mcap is not None:
        c.append(_comp("Market capitalisation", mcap, f"Rs {mcap / 1e9:,.1f}B", interp(mcap, [
            (0, 0), (2e9, 15), (5e9, 30), (10e9, 45), (25e9, 62), (50e9, 76), (100e9, 88), (250e9, 98), (500e9, 100)]),
            "CSE market capitalisation (size, not quality)"))
    turn = _f(stock.get("turnover"))
    if turn is not None:
        c.append(_comp("Turnover today", turn, f"Rs {turn / 1e6:,.1f}M", interp(turn, [
            (0, 20), (1e6, 35), (5e6, 52), (25e6, 70), (100e6, 88), (300e6, 100)]),
            "Snapshot turnover — a liquidity indicator, not a quality signal"))
    size_market = _category("size_market", "Size & market liquidity", 7, c)

    # 9 — Market Lens (price & activity)
    c = []
    lens = _f(stock.get("overall"))
    if lens is not None:
        c.append(_comp("Market Lens overall", lens, f"{lens:.0f}/100", lens, "Average of six price & activity percentiles against the CSE universe — not a forecast"))
    momentum = _category("market_momentum", "Market Lens (price & activity)", 10, c)

    categories = [profitability, growth, cash_quality, balance, valuation, dividends, liquidity, size_market, momentum]
    available_weight = sum(cat["weight"] for cat in categories if cat["available"])
    coverage = available_weight / TOTAL_WEIGHT
    score = None
    if available_weight > 0:
        raw = sum(cat["score"] * cat["weight"] for cat in categories if cat["available"]) / available_weight
        if coverage >= 0.45:
            score = round(raw, 1)
        else:
            # Too little verified data for a meaningful company-level score.
            score = None
    band = None
    band_color = None
    if score is not None:
        for name, (threshold, color) in BANDS.items():
            if score >= threshold:
                band, band_color = name, color
                break
    # Confidence
    validation = validation or {}
    status = validation.get("status") or "unverified"
    passed, failed = validation.get("passed") or 0, validation.get("failed") or 0
    check_rate = (passed / (passed + failed)) if (passed + failed) else 0.0
    if status == "verified":
        conf_score = coverage
    elif status == "partial":
        conf_score = coverage * max(0.5, check_rate) * 0.85
    else:
        conf_score = coverage * 0.5
    confidence = "High" if conf_score >= 0.75 else ("Medium" if conf_score >= 0.50 else "Low")
    return {
        "score": score,
        "band": band,
        "bandColor": band_color,
        "max": 100,
        "coverage": round(coverage, 3),
        "coveragePct": round(coverage * 100, 0),
        "availableWeight": available_weight,
        "totalWeight": TOTAL_WEIGHT,
        "confidence": confidence,
        "confidenceScore": round(conf_score, 2),
        "validationStatus": status,
        "categories": categories,
        "method": "Nine weighted categories (100 points). Each category averages its available component scores; missing inputs are excluded and weights re-normalised. Valuation is scored relative to peer/market benchmarks where available. The Market Lens category reflects price and activity only.",
        "important": "A score is a structured summary of reported data and assumptions — it is not a recommendation, forecast or guarantee. A BUY/STRONG BUY classification additionally requires a margin of safety and passes through red-flag overrides in the verdict engine.",
        "label": "calculation",
    }
