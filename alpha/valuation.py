"""Valuation, fair-value range and buying-zone engines.

All outputs are estimates or inferences built from reported facts and explicit
assumptions (shown in every response). Nothing here guarantees future prices.
"""
from __future__ import annotations

import math
import statistics

from . import cse_data, fundamentals as F

DEFAULT_ASSUMPTIONS = {
    "risk_free_rate": 0.10,
    "equity_risk_premium": 0.06,
    "terminal_growth": 0.04,
    "forecast_years": 5,
    "statutory_tax_rate": 0.30,
    "holding_discount": 0.15,
    "dcf_growth_override": None,
    "dcf_wacc_override": None,
    "benchmark_pe_override": None,
    "benchmark_pb_override": None,
}

ASSUMPTION_EXPLANATIONS = {
    "risk_free_rate": "Long-term Sri Lankan government bond yield proxy (not in the CSE dataset; user-editable assumption).",
    "equity_risk_premium": "Equity risk premium applied to the CSE ASPI beta from cse.lk.",
    "terminal_growth": "Long-run growth after the explicit forecast period (nominal GDP proxy).",
    "forecast_years": "Length of the explicit free-cash-flow forecast.",
    "statutory_tax_rate": "Fallback tax rate applied to NOPAT only when the reported effective tax rate is unavailable.",
    "holding_discount": "Conglomerate / holding-company discount applied to SOTP enterprise value.",
    "dcf_growth_override": "Optional user override for initial FCF growth in the DCF.",
    "dcf_wacc_override": "Optional user override for WACC in the DCF.",
    "benchmark_pe_override": "Optional user override for the justified P/E benchmark.",
    "benchmark_pb_override": "Optional user override for the justified P/B benchmark.",
}

RATES = {"risk_free_rate", "equity_risk_premium", "terminal_growth", "statutory_tax_rate", "holding_discount", "dcf_growth_override", "dcf_wacc_override"}
RATE_BOUNDS = {
    "risk_free_rate": (0.0, 0.30), "equity_risk_premium": (0.01, 0.15), "terminal_growth": (0.0, 0.08),
    "statutory_tax_rate": (0.0, 0.50), "holding_discount": (0.0, 0.40), "dcf_growth_override": (-0.15, 0.35),
    "dcf_wacc_override": (0.05, 0.40),
}


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def sanitize_assumptions(user: dict | None) -> tuple[dict, list[str]]:
    a = dict(DEFAULT_ASSUMPTIONS)
    notes: list[str] = []
    if not user:
        return a, notes
    for key, val in user.items():
        if key in ("benchmark_pe_override", "benchmark_pb_override"):
            try:
                v = float(val)
            except (TypeError, ValueError):
                continue
            if key == "benchmark_pe_override" and 3 <= v <= 40:
                a[key] = v
                notes.append(f"{key} overridden to {v:.2f}×")
            if key == "benchmark_pb_override" and 0.2 <= v <= 10:
                a[key] = v
                notes.append(f"{key} overridden to {v:.2f}×")
            continue
        if key == "forecast_years":
            try:
                v = int(val)
            except (TypeError, ValueError):
                continue
            if 3 <= v <= 10:
                a[key] = v
                notes.append(f"forecast_years set to {v}")
            continue
        if key in RATES and val not in (None, ""):
            try:
                v = float(val)
            except (TypeError, ValueError):
                continue
            lo, hi = RATE_BOUNDS[key]
            v = clamp(v, lo, hi)
            if key == "dcf_growth_override" or key == "dcf_wacc_override":
                a[key] = v if v != 0 or float(val) == 0 else v
            else:
                a[key] = v
            notes.append(f"{key} = {v*100:.1f}%")
    # keep terminal growth below any plausible WACC
    if a["terminal_growth"] >= 0.09:
        a["terminal_growth"] = 0.08
    if a.get("dcf_wacc_override") is not None and a["terminal_growth"] >= a["dcf_wacc_override"] - 0.01:
        a["terminal_growth"] = max(0.0, a["dcf_wacc_override"] - 0.02)
        notes.append("terminal_growth reduced to stay below overridden WACC")
    return a, notes


def _median(vals):
    vals = [v for v in vals if v is not None and math.isfinite(v)]
    return statistics.median(vals) if vals else None


def peer_benchmarks(stock: dict, metrics: dict) -> dict:
    """Median P/E and P/B of covered CSE peers (real calculated trailing multiples)."""
    comps = F.covered_companies()
    same_sector_pe, same_sector_pb = [], []
    all_pe, all_pb = [], []
    for t, c in comps.items():
        if t == stock["ticker"]:
            continue
        s2 = cse_data.get_stock(t)
        if not s2:
            continue
        m2 = F.compute_metrics(s2, c)
        pe2, pb2 = m2.get("pe"), m2.get("pb")
        if pe2 is not None and 0 < pe2 < 80:
            all_pe.append(pe2)
            if s2.get("sector") == stock.get("sector"):
                same_sector_pe.append(pe2)
        if pb2 is not None and 0 < pb2 < 15:
            all_pb.append(pb2)
            if s2.get("sector") == stock.get("sector"):
                same_sector_pb.append(pb2)
    sec_pe, sec_pb = _median(same_sector_pe), _median(same_sector_pb)
    mkt_pe, mkt_pb = _median(all_pe), _median(all_pb)
    return {
        "sectorPeMedian": round(sec_pe, 2) if sec_pe else None,
        "sectorPbMedian": round(sec_pb, 2) if sec_pb else None,
        "sectorPeCount": len(same_sector_pe), "sectorPbCount": len(same_sector_pb),
        "marketPeMedian": round(mkt_pe, 2) if mkt_pe else None,
        "marketPbMedian": round(mkt_pb, 2) if mkt_pb else None,
        "marketPeCount": len(all_pe), "marketPbCount": len(all_pb),
        "peBenchmark": sec_pe if sec_pe else mkt_pe,
        "peBenchmarkSource": "sector peer median" if sec_pe else ("market median of covered stocks" if mkt_pe else "none"),
        "pbBenchmark": sec_pb if sec_pb else mkt_pb,
        "pbBenchmarkSource": "sector peer median" if sec_pb else ("market median of covered stocks" if mkt_pb else "none"),
    }


def cost_of_equity(stock: dict, assumptions: dict) -> dict:
    beta_raw = stock.get("betaASPI")
    beta = clamp(beta_raw if isinstance(beta_raw, (int, float)) else 1.0, 0.2, 2.5)
    coe = assumptions["risk_free_rate"] + beta * assumptions["equity_risk_premium"]
    return {
        "costOfEquity": coe, "beta": beta, "betaSource": "ASPI beta from CSE" if isinstance(beta_raw, (int, float)) else "Assumption: beta 1.0 (CSE beta unavailable)",
        "riskFreeRate": assumptions["risk_free_rate"], "equityRiskPremium": assumptions["equity_risk_premium"],
        "formula": "risk-free rate + beta × equity risk premium",
    }


def cost_of_debt(metrics: dict, assumptions: dict) -> dict:
    fc = metrics.get("finance_cost")
    debt = metrics.get("total_debt")
    prior_debt = (metrics.get("_extra") or {}).get("prior", {}).get("total_debt")
    avg_debt = (debt + prior_debt) / 2 if (debt is not None and prior_debt is not None) else debt
    if fc is not None and avg_debt and avg_debt > 0 and abs(fc) > 0:
        cod = abs(fc) / avg_debt
        if 0.01 <= cod <= 0.45:
            return {"costOfDebt": cod, "source": "Reported finance cost ÷ average total debt", "formula": "|finance cost| ÷ average total debt"}
    return {"costOfDebt": assumptions["risk_free_rate"] + 0.03, "source": "Assumption: risk-free rate + 3.0% spread (reported interest cost unavailable)", "formula": "risk-free rate + 3.0%"}


def wacc(stock: dict, metrics: dict, profile_key: str, assumptions: dict) -> dict:
    coe_info = cost_of_equity(stock, assumptions)
    coe = coe_info["costOfEquity"]
    if assumptions.get("dcf_wacc_override") is not None:
        return {**coe_info, "wacc": assumptions["dcf_wacc_override"], "waccSource": "User override", "weights": None}
    debt = metrics.get("total_debt")
    mcap = metrics.get("market_cap")
    tax = metrics.get("effective_tax_rate")
    if tax is None:
        tax = assumptions["statutory_tax_rate"]
    cod_info = cost_of_debt(metrics, assumptions)
    after_tax_cod = cod_info["costOfDebt"] * (1 - tax)
    if debt and mcap and mcap > 0:
        e_w = mcap / (mcap + debt)
        d_w = 1 - e_w
        w = e_w * coe + d_w * after_tax_cod
    else:
        e_w, d_w = 1.0, 0.0
        w = coe
    w = clamp(w, 0.08, 0.30)
    return {
        **coe_info, **cod_info, "afterTaxCostOfDebt": after_tax_cod, "taxRateUsed": tax,
        "equityWeight": e_w, "debtWeight": d_w, "wacc": w,
        "waccSource": "Calculated: market-value weights × cost of equity + debt weight × after-tax cost of debt",
        "waccFormula": "E/(D+E) × Ke + D/(D+E) × Kd × (1 − tax)",
    }


def risk_band(stock: dict) -> float:
    vol = stock.get("volatility")
    vol = (vol or 25.0) / 100.0
    return round(clamp(0.12 + vol * 0.5, 0.12, 0.30), 3)


# --------------------------------------------------------------------------
# Individual methods
# --------------------------------------------------------------------------
def _method(key, label, formula, base, bear, bull, weight, assumptions_used, details=None, extra=None):
    return {
        "key": key, "label": label, "applicable": True, "formula": formula, "base": round(base, 2), "bear": round(bear, 2), "bull": round(bull, 2),
        "weight": round(weight, 4), "kind": "estimate", "assumptions": assumptions_used, "details": details or {}, **(extra or {}),
    }


def pe_valuation(metrics, stock, profile_key, benchmarks, quality_pct, band, assumptions):
    eps = metrics.get("eps")
    if eps is None or eps <= 0:
        return {"key": "pe", "label": "P/E valuation", "applicable": False, "reason": "Requires positive reported EPS (currently unavailable or loss-making)."}
    bench = assumptions.get("benchmark_pe_override") or benchmarks.get("peBenchmark")
    bench_source = "user override" if assumptions.get("benchmark_pe_override") else benchmarks.get("peBenchmarkSource")
    if not bench:
        return {"key": "pe", "label": "P/E valuation", "applicable": False, "reason": "No peer or market P/E benchmark available from covered companies."}
    bench = clamp(float(bench), 4.0, 35.0)
    eps_g = metrics.get("eps_growth")
    growth_used = clamp(eps_g if eps_g is not None else 0.0, -0.20, 0.30)
    growth_factor = 1 + growth_used * 0.5
    quality_factor = 0.90 + 0.20 * clamp(quality_pct, 0, 1)
    justified = clamp(bench * growth_factor * quality_factor, 4.0, 35.0)
    base = eps * justified
    return _method(
        "pe", "P/E valuation", "Fair value = trailing EPS × justified P/E",
        base, base * (1 - band), base * (1 + band), 0.0,
        [
            f"Benchmark P/E {bench:.2f}× ({bench_source})",
            f"EPS growth used {growth_used*100:.1f}% → growth factor {growth_factor:.3f}",
            f"Quality factor {quality_factor:.3f} from pre-valuation fundamental score ({quality_pct*100:.0f}%)",
            f"Scenario band ±{band*100:.1f}% from share-price volatility",
        ],
        {
            "eps": eps, "benchmarkPe": round(bench, 2), "benchmarkSource": bench_source,
            "justifiedPe": round(justified, 2), "growthFactor": round(growth_factor, 3), "qualityFactor": round(quality_factor, 3),
            "currentPe": round(metrics.get("pe"), 2) if metrics.get("pe") is not None else None,
        },
    )


def pb_valuation(metrics, stock, profile_key, benchmarks, quality_pct, band, assumptions, coe):
    bvps = metrics.get("bvps")
    roe = metrics.get("roe")
    if bvps is None or bvps <= 0:
        return {"key": "pb", "label": "P/B valuation", "applicable": False, "reason": "Requires positive book value per share."}
    g = assumptions["terminal_growth"]
    if assumptions.get("benchmark_pb_override"):
        justified = clamp(assumptions["benchmark_pb_override"], 0.2, 8.0)
        detail_source = "user override"
    else:
        # Justified P/B = (ROE − g) / (CoE − g). Fall back to peer median P/B when ROE is unavailable.
        if roe is not None and coe - g > 0.01:
            justified = clamp((roe - g) / (coe - g), 0.3, 6.0)
            detail_source = "Gordon justified P/B: (ROE − g) ÷ (CoE − g)"
        elif benchmarks.get("pbBenchmark"):
            justified = clamp(float(benchmarks["pbBenchmark"]) * (0.90 + 0.20 * clamp(quality_pct, 0, 1)), 0.3, 6.0)
            detail_source = "Peer median P/B adjusted for fundamental quality (ROE unavailable)"
        else:
            return {"key": "pb", "label": "P/B valuation", "applicable": False, "reason": "ROE or peer P/B benchmark unavailable."}
    base = bvps * justified
    return _method(
        "pb", "P/B valuation", "Fair value = book value per share × justified P/B",
        base, base * (1 - band), base * (1 + band), 0.0,
        [
            f"Book value per share Rs {bvps:,.2f} (calculation: equity attributable ÷ shares)",
            f"Justified P/B {justified:.2f}× — {detail_source}",
            f"Cost of equity {coe*100:.2f}%, terminal growth {g*100:.2f}%, ROE {(roe*100 if roe is not None else float('nan')):.2f}%",
            f"Scenario band ±{band*100:.1f}% from share-price volatility",
        ],
        {"bvps": round(bvps, 2), "justifiedPb": round(justified, 2), "justification": detail_source, "roe": roe, "costOfEquity": coe, "terminalGrowth": g},
    )


def ddm_valuation(metrics, stock, profile_key, quality_pct, band, assumptions, coe):
    dps = metrics.get("dps")
    if dps is None or dps <= 0:
        return {"key": "ddm", "label": "Dividend (DDM) valuation", "applicable": False, "reason": "Requires a reported positive dividend per share."}
    g_term = assumptions["terminal_growth"]
    roe, payout = metrics.get("roe"), metrics.get("payout_ratio")
    if roe is not None and payout is not None:
        g_sus = clamp(roe * (1 - payout), 0.0, 0.15)
        g = min(g_term, g_sus)
        g_source = f"Lower of terminal growth ({g_term*100:.1f}%) and sustainable growth ROE × (1 − payout) = {g_sus*100:.1f}%"
    else:
        g = g_term
        g_source = "Terminal growth assumption (ROE or payout ratio unavailable)"
    max_g = coe - 0.02
    if g > max_g:
        g = max(0.0, max_g)
        g_source += "; capped so that cost of equity exceeds growth by at least 2%"
    base = dps * (1 + g) / (coe - g)
    # scenario cases with their own growth & discount rate
    def scenario(dps_mult, coe_delta, g_delta):
        c2 = max(0.03, coe + coe_delta)
        g2 = max(-0.02, min(g + g_delta, c2 - 0.02))
        d2 = dps * dps_mult
        # allow negative growth for bear case (mathematically valid as long as c2-g2 > 0)
        return max(0.0, d2 * (1 + g2) / (c2 - g2))
    bear = scenario(1 - band, 0.01, -0.01)
    bull = scenario(1 + band, -0.005, 0.005)
    return _method(
        "ddm", "Dividend (DDM) valuation", "Fair value = DPS × (1 + g) ÷ (cost of equity − g)",
        base, bear, bull, 0.0,
        [
            f"Reported DPS Rs {dps:,.2f}",
            f"Cost of equity {coe*100:.2f}% (risk-free + beta × ERP)",
            f"Growth {g*100:.2f}% — {g_source}",
            f"Bear/bull vary DPS by ±{band*100:.1f}%, cost of equity and growth",
        ],
        {"dps": round(dps, 2), "growth": g, "growthSource": g_source, "costOfEquity": coe},
    )


def _dcf_calc(fcf0, shares, net_debt, g1, g_term, wacc_rate, years):
    if wacc_rate - g_term < 0.015:
        return None
    pv_sum = 0.0
    rows = []
    fcf = fcf0
    for t in range(1, years + 1):
        g_t = g1 + (g_term - g1) * ((t - 1) / max(1, years - 1))
        fcf = fcf * (1 + g_t)
        df = 1 / ((1 + wacc_rate) ** t)
        pv = fcf * df
        pv_sum += pv
        rows.append({"year": t, "growth": round(g_t, 4), "fcf": round(fcf, 2), "discountFactor": round(df, 5), "presentValue": round(pv, 2)})
    tv = fcf * (1 + g_term) / (wacc_rate - g_term)
    pv_tv = tv / ((1 + wacc_rate) ** years)
    ev = pv_sum + pv_tv
    equity = ev - net_debt
    per_share = equity / shares if shares and shares > 0 else None
    return {"rows": rows, "pvExplicit": pv_sum, "terminalValue": tv, "pvTerminal": pv_tv, "enterpriseValue": ev, "equityValue": equity, "perShare": per_share}


def dcf_valuation(metrics, stock, profile_key, quality_pct, band, assumptions, wacc_info):
    if profile_key in ("bank", "financial"):
        return {"key": "dcf", "label": "Discounted cash flow (DCF)", "applicable": False, "reason": "DCF is not used for banks / financials — cash flow is not a meaningful free-cash-flow proxy."}
    fcf = metrics.get("fcf")
    if fcf is None:
        return {"key": "dcf", "label": "Discounted cash flow (DCF)", "applicable": False, "reason": "Requires both operating cash flow and capital expenditure."}
    if fcf <= 0:
        return {"key": "dcf", "label": "Discounted cash flow (DCF)", "applicable": False, "reason": "Free cash flow is negative or zero — a positive-FCF DCF would require unverified assumptions."}
    net_debt = metrics.get("net_debt")
    shares = metrics.get("shares")
    if net_debt is None:
        return {"key": "dcf", "label": "Discounted cash flow (DCF)", "applicable": False, "reason": "Requires total debt and cash to bridge enterprise value to equity value."}
    if not shares:
        return {"key": "dcf", "label": "Discounted cash flow (DCF)", "applicable": False, "reason": "Shares issued unavailable."}
    years = int(assumptions["forecast_years"])
    g_term = assumptions["terminal_growth"]
    wacc_rate = wacc_info["wacc"]
    if assumptions.get("dcf_growth_override") is not None:
        g1, g1_source = assumptions["dcf_growth_override"], "User override"
    else:
        rev_g, eps_g = metrics.get("revenue_growth"), metrics.get("eps_growth")
        parts = [x for x in (rev_g, eps_g) if x is not None]
        if parts:
            raw = sum(parts) / len(parts)
            g1 = clamp(raw, -0.05, 0.20)
            g1_source = f"Average of revenue growth ({rev_g*100:.1f}%) and EPS growth ({eps_g*100:.1f}%)" if (rev_g is not None and eps_g is not None) else "Single available growth rate (revenue or EPS)"
            if raw != g1:
                g1_source += f"; capped at {g1*100:.1f}%"
        else:
            g1 = clamp(g_term + 0.03, 0.03, 0.12)
            g1_source = "Assumption: terminal growth + 3% (historical growth unavailable)"
    base_calc = _dcf_calc(fcf, shares, net_debt, g1, g_term, wacc_rate, years)
    if not base_calc or base_calc["perShare"] is None or base_calc["perShare"] <= 0:
        return {"key": "dcf", "label": "Discounted cash flow (DCF)", "applicable": False, "reason": "DCF produced a non-positive equity value under these assumptions."}
    bear_calc = _dcf_calc(fcf, shares, net_debt, max(-0.10, g1 - 0.04), max(0.0, g_term - 0.01), wacc_rate + 0.015, years)
    bull_calc = _dcf_calc(fcf, shares, net_debt, min(0.30, g1 + 0.03), min(g_term + 0.005, wacc_rate - 0.01 - 0.02), max(0.05, wacc_rate - 0.01), years)
    base = base_calc["perShare"]
    bear = bear_calc["perShare"] if bear_calc and bear_calc["perShare"] and bear_calc["perShare"] > 0 else base * (1 - band)
    bull = bull_calc["perShare"] if bull_calc and bull_calc["perShare"] and bull_calc["perShare"] > 0 else base * (1 + band)
    return _method(
        "dcf", "Discounted cash flow (DCF)", "Equity value = PV(explicit FCF) + PV(terminal value) − net debt; ÷ shares",
        base, bear, bull, 0.0,
        [
            f"Base FCF (CFO − capex) Rs {fcf:,.0f}",
            f"Initial FCF growth {g1*100:.2f}% ({g1_source}), fading linearly to terminal growth {g_term*100:.2f}% over {years} years",
            f"WACC {wacc_rate*100:.2f}% — {wacc_info.get('waccSource')}",
            f"Net debt Rs {net_debt:,.0f} (total debt − cash)",
            "Bear: growth −4pp, WACC +1.5pp, terminal growth −1pp; Bull: growth +3pp, WACC −1pp, terminal growth +0.5pp",
        ],
        {
            "fcf0": fcf, "initialGrowth": g1, "initialGrowthSource": g1_source, "terminalGrowth": g_term, "years": years,
            "wacc": wacc_rate, "netDebt": net_debt, "shares": shares,
            "projection": base_calc["rows"], "pvExplicit": round(base_calc["pvExplicit"], 2), "terminalValue": round(base_calc["terminalValue"], 2),
            "pvTerminal": round(base_calc["pvTerminal"], 2), "enterpriseValue": round(base_calc["enterpriseValue"], 2),
            "equityValue": round(base_calc["equityValue"], 2),
            "scenarios": {"bear": round(bear, 2), "base": round(base, 2), "bull": round(bull, 2)},
        },
    )


def sotp_valuation(segments: list[dict], net_debt_millions: float, holding_discount: float, shares: float, price: float | None = None) -> dict:
    """Sum-of-the-parts calculator from user-supplied segment inputs.

    segments: [{name, metric, value_millions, multiple}]
    """
    if not isinstance(segments, list) or not segments:
        raise ValueError("At least one segment is required")
    if len(segments) > 12:
        raise ValueError("At most 12 segments are supported")
    rows = []
    ev = 0.0
    for i, seg in enumerate(segments):
        name = str(seg.get("name") or f"Segment {i+1}").strip()[:80]
        metric = str(seg.get("metric") or "EBITDA")[:40]
        try:
            val = float(seg.get("value_millions"))
            mult = float(seg.get("multiple"))
        except (TypeError, ValueError):
            raise ValueError(f"Segment {i+1}: value and multiple must be numbers")
        if not (math.isfinite(val) and math.isfinite(mult)) or val < 0 or mult < 0 or mult > 40 or val > 1e9:
            raise ValueError(f"Segment {i+1}: invalid value or multiple")
        value_lkr = val * 1e6
        contrib = value_lkr * mult
        ev += contrib
        rows.append({"name": name, "metric": metric, "valueMillions": val, "multiple": mult, "valueLkr": value_lkr, "enterpriseValue": contrib, "kind": "estimate"})
    try:
        net_debt = float(net_debt_millions or 0) * 1e6
        hd = clamp(float(holding_discount if holding_discount is not None else 0.15), 0.0, 0.40)
        sh = float(shares)
    except (TypeError, ValueError):
        raise ValueError("net debt, holding discount and shares must be numbers")
    if sh <= 0:
        raise ValueError("shares must be positive")
    gross_equity = ev - net_debt
    discounted_equity = gross_equity * (1 - hd)
    per_share = discounted_equity / sh
    result = {
        "rows": rows, "enterpriseValue": ev, "netDebt": net_debt, "grossEquityValue": gross_equity,
        "holdingDiscount": hd, "holdingDiscountAmount": gross_equity - discounted_equity,
        "equityValue": discounted_equity, "shares": sh, "perShare": max(0.0, per_share),
        "currentPrice": price, "upside": ((per_share - price) / price) if (price and price > 0 and per_share > 0) else None,
        "kind": "estimate", "assumptions": [
            f"Segment values and multiples are user inputs (estimates, not reported facts).",
            f"Net debt Rs {net_debt:,.0f}; holding-company discount {hd*100:.1f}%; shares {sh:,.0f}.",
            "Equity value = (Σ segment metric × multiple − net debt) × (1 − holding discount); per share = equity value ÷ shares.",
        ],
    }
    return result


# --------------------------------------------------------------------------
# Combine methods, fair-value range, buying zones, verdicts
# --------------------------------------------------------------------------
METHOD_LABELS = {"pe": "P/E valuation", "pb": "P/B valuation", "ddm": "Dividend (DDM) valuation", "dcf": "Discounted cash flow (DCF)", "sotp": "Sum-of-the-parts (SOTP)"}


def value_company(stock: dict, metrics: dict, profile_key: str, profile: dict, quality_pct: float, assumptions: dict, sotp_input: dict | None = None) -> dict:
    band = risk_band(stock)
    benchmarks = peer_benchmarks(stock, metrics)
    coe_info = cost_of_equity(stock, assumptions)
    coe = coe_info["costOfEquity"]
    wacc_info = wacc(stock, metrics, profile_key, assumptions)
    results = {}
    results["pe"] = pe_valuation(metrics, stock, profile_key, benchmarks, quality_pct, band, assumptions)
    results["pb"] = pb_valuation(metrics, stock, profile_key, benchmarks, quality_pct, band, assumptions, coe)
    results["ddm"] = ddm_valuation(metrics, stock, profile_key, quality_pct, band, assumptions, coe)
    results["dcf"] = dcf_valuation(metrics, stock, profile_key, quality_pct, band, assumptions, wacc_info)

    # SOTP: auto-included only when the caller supplied segment assumptions
    if sotp_input and sotp_input.get("segments"):
        try:
            sotp_res = sotp_valuation(sotp_input["segments"], sotp_input.get("net_debt_millions", 0), sotp_input.get("holding_discount", assumptions["holding_discount"]), metrics.get("shares") or 0, metrics.get("price"))
            base_s = sotp_res["perShare"]
            # scenario band around SOTP per-share value
            results["sotp"] = _method(
                "sotp", "Sum-of-the-parts (SOTP)", "Equity value = (Σ segment value × multiple − net debt) × (1 − holding discount); ÷ shares",
                base_s, base_s * (1 - band), base_s * (1 + band), 0.0,
                sotp_res["assumptions"], {"rows": sotp_res["rows"], "enterpriseValue": sotp_res["enterpriseValue"], "netDebt": sotp_res["netDebt"], "holdingDiscount": sotp_res["holdingDiscount"], "equityValue": sotp_res["equityValue"]},
            )
        except ValueError as exc:
            results["sotp"] = {"key": "sotp", "label": "Sum-of-the-parts (SOTP)", "applicable": False, "reason": str(exc)}
    else:
        results["sotp"] = {"key": "sotp", "label": "Sum-of-the-parts (SOTP)", "applicable": False, "reason": "Segment revenue/profit data is not available from CSE. Use the SOTP calculator with segment inputs for conglomerates."}

    base_weights = dict(profile["methods"])
    if results.get("sotp", {}).get("applicable"):
        base_weights = {k: v * 0.65 for k, v in base_weights.items()}
        base_weights["sotp"] = 0.35
    elif not base_weights.get("sotp"):
        base_weights["sotp"] = 0.0

    methods = []
    available_weight = 0.0
    for key in ("pe", "pb", "ddm", "dcf", "sotp"):
        r = results.get(key)
        w = base_weights.get(key, 0.0)
        if r.get("applicable"):
            r2 = dict(r)
            r2["applicable"] = True
            methods.append(r2)
            available_weight += w
        else:
            r2 = dict(r)
            r2["applicable"] = False
            r2["weight"] = 0.0
            methods.append(r2)

    if available_weight <= 0:
        return {
            "methods": methods, "applicableMethods": [], "weightsRebalanced": False,
            "central": None, "bear": None, "bull": None, "methodCount": 0,
            "benchmarks": benchmarks, "costOfEquity": coe_info, "wacc": wacc_info,
            "riskBand": band, "assumptions": assumptions, "assumptionNotes": ASSUMPTION_EXPLANATIONS,
            "reason": "No valuation method is applicable — verified fundamental inputs are incomplete.",
            "label": "estimate",
        }

    for m in methods:
        if m.get("applicable"):
            m["weight"] = base_weights.get(m["key"], 0.0) / available_weight
    applicable = [m for m in methods if m.get("applicable") and m.get("weight", 0) > 0]
    central = sum(m["base"] * m["weight"] for m in applicable)
    bear = sum(m["bear"] * m["weight"] for m in applicable)
    bull = sum(m["bull"] * m["weight"] for m in applicable)
    return {
        "methods": methods, "applicableMethods": [m["key"] for m in applicable], "weightsRebalanced": True,
        "central": round(central, 2), "bear": round(bear, 2), "bull": round(bull, 2),
        "methodCount": len(applicable), "benchmarks": benchmarks, "costOfEquity": coe_info, "wacc": wacc_info,
        "riskBand": band, "assumptions": assumptions, "assumptionNotes": ASSUMPTION_EXPLANATIONS,
        "blendFormula": "Weighted average of applicable method fair values; method weights renormalised over applicable methods.",
        "label": "estimate",
    }


def buying_zones(stock: dict, metrics: dict, valuation: dict, score: dict | None, flags: dict) -> dict:
    price = metrics.get("price")
    base = valuation.get("central")
    bear = valuation.get("bear")
    bull = valuation.get("bull")
    if not base or price is None:
        return {
            "available": False, "verdict": "WAIT", "reasons": ["Verified fundamentals are insufficient to estimate fair value. Wait for a complete analysis."],
            "buyZone": None, "label": "inference",
        }
    quality = ((score or {}).get("score") or 50) / 100.0
    coverage = (score or {}).get("coverage") or 0.0
    vol = (stock.get("volatility") or 25.0) / 100.0
    mos_required = clamp(0.20 + (1 - quality) * 0.15 + (0.05 if vol > 0.35 else 0.0), 0.15, 0.40)
    strong_ceiling = max(0.0, base * (1 - mos_required - 0.10))
    buy_high = max(0.0, base * (1 - mos_required))
    margin_of_safety = (base - price) / base
    upside = (base - price) / price
    downside_to_bear = ((bear - price) / price) if bear else None
    downside_to_base = (base - price) / base

    red_flags = []
    if flags.get("negative_equity"):
        red_flags.append("Shareholders' equity is negative.")
    if flags.get("negative_cfo_with_profit"):
        red_flags.append("Operating cash flow is negative despite reported profit — earnings are not converting to cash.")
    if flags.get("negative_fcf"):
        red_flags.append("Free cash flow is negative.")
    if flags.get("negative_earnings"):
        red_flags.append("Attributable earnings are negative.")
    if flags.get("low_interest_cover"):
        red_flags.append(f"Interest cover is thin ({metrics.get('interest_coverage'):.1f}×).")
    if flags.get("high_leverage"):
        red_flags.append(f"Debt/equity is high ({metrics.get('debt_to_equity'):.2f}×).")
    if flags.get("liquidity_shortfall"):
        red_flags.append(f"Current ratio below 1.0 ({metrics.get('current_ratio'):.2f}×).")

    score_val = (score or {}).get("score")
    reasons = []
    if score_val is None or coverage < 0.40:
        verdict = "WAIT"
        reasons.append("Fundamental data coverage is too low to issue a buy/sell classification.")
    elif flags.get("negative_equity") or (flags.get("negative_cfo_with_profit") and flags.get("negative_fcf")) or (score_val is not None and score_val < 45):
        verdict = "AVOID"
        reasons.append("Severe fundamental red flags or a fundamental score below 45.")
    elif price <= strong_ceiling and score_val >= 70 and coverage >= 0.60 and not (flags.get("negative_cfo_with_profit") or flags.get("negative_fcf")):
        verdict = "STRONG BUY"
        reasons.append(f"Price is at least {mos_required*100 + 10:.0f}% below base fair value with a {score_val}/100 fundamental score.")
    elif price <= buy_high and score_val >= 65 and coverage >= 0.60 and not (flags.get("negative_cfo_with_profit") or flags.get("negative_fcf")):
        verdict = "BUY"
        reasons.append(f"Price is inside the buying zone (≥{mos_required*100:.0f}% margin of safety) with a {score_val}/100 fundamental score.")
    elif price <= base and score_val >= 55:
        verdict = "ACCUMULATE"
        reasons.append("Price is below base fair value but not yet at the required margin of safety, or the score is not yet in buy territory.")
    elif price > bull:
        if score_val >= 80:
            verdict = "HOLD"
            reasons.append("Price is above the bull-case value, but business quality is exceptional — hold rather than chase; consider trimming only for concentration.")
        else:
            verdict = "REDUCE"
            reasons.append("Price is above even the bull-case fair value without exceptional quality support.")
    elif price > base:
        if score_val >= 65:
            verdict = "HOLD"
            reasons.append("Price is above base fair value but within the bull case; quality supports holding, not adding.")
        else:
            verdict = "WAIT"
            reasons.append("Price is above base fair value and quality is not strong enough to justify holding; wait for a better entry.")
    elif score_val < 60:
        verdict = "WAIT"
        reasons.append("Price is below fair value but the fundamental score is below 60 — wait for improving fundamentals.")
    else:
        verdict = "HOLD"
        reasons.append("Fair value is not yet attractive enough versus risk; hold/wait.")

    if score_val is not None and score_val >= 80 and verdict in ("BUY", "STRONG BUY") and flags.get("negative_cfo_with_profit"):
        verdict = "WAIT"
        reasons.append("Quality score is high, but negative operating cash flow blocks a buy classification.")
    if verdict in ("BUY", "STRONG BUY") and (flags.get("high_leverage") or flags.get("liquidity_shortfall") or flags.get("low_interest_cover")):
        verdict = "ACCUMULATE"
        reasons.append("Balance-sheet risk flags cap the classification at ACCUMULATE.")

    return {
        "available": True, "verdict": verdict, "reasons": reasons, "redFlags": red_flags,
        "requiredMarginOfSafety": mos_required,
        "buyZone": {"strongBuyBelow": round(strong_ceiling, 2), "buyBelow": round(buy_high, 2), "accumulateBelow": round(base, 2), "currency": "LKR"},
        "buyZoneText": f"Strong buy below Rs {strong_ceiling:,.2f} · Buy zone Rs {strong_ceiling:,.2f}–{buy_high:,.2f} · Accumulate below Rs {base:,.2f}",
        "central": base, "bear": bear, "bull": bull, "currentPrice": price,
        "marginOfSafety": margin_of_safety, "upside": upside, "downsideToBear": downside_to_bear,
        "bestBuyingZone": f"Rs {strong_ceiling:,.2f} – Rs {buy_high:,.2f}",
        "label": "inference",
    }
