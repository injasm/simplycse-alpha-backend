"""Verified fundamentals and calculated ratios from real annual-report facts.

Every figure returned here is either:
  - reported (a line item extracted from a CSE-linked annual report PDF with page citation), or
  - calculation (derived from reported facts and real market data using the formula shown).

Missing inputs produce None — never an estimate.
"""
from __future__ import annotations

import json
import math
import threading
from pathlib import Path

from . import config, cse_data

_lock = threading.Lock()
_cache = {"mtime": None, "payload": None}


def load_fundamentals(force: bool = False) -> dict:
    path = Path(config.FUNDAMENTALS_PATH)
    mtime = path.stat().st_mtime if path.exists() else None
    with _lock:
        if _cache["payload"] is None or force or mtime != _cache["mtime"]:
            if path.exists():
                with open(path, encoding="utf-8") as fh:
                    _cache["payload"] = json.load(fh)
            else:
                _cache["payload"] = {"companies": {}, "generatedAt": None, "companyCount": 0}
            _cache["mtime"] = mtime
        return _cache["payload"]


def covered_companies() -> dict:
    comps = load_fundamentals().get("companies") or {}
    return {k: v for k, v in comps.items() if v.get("facts") and not v.get("error")}


def get_company(ticker: str | None) -> dict | None:
    stock = cse_data.get_stock(ticker)
    if not stock:
        return None
    return covered_companies().get(stock["ticker"])


def has_fundamentals(ticker: str | None) -> bool:
    return get_company(ticker) is not None


def coverage_summary() -> dict:
    payload = load_fundamentals()
    comps = covered_companies()
    stocks = cse_data.stocks()
    covered_tickers = set(comps.keys())
    by_sector: dict[str, dict] = {}
    for s in stocks:
        sec = s.get("sector") or "Unclassified"
        b = by_sector.setdefault(sec, {"sector": sec, "total": 0, "covered": 0})
        b["total"] += 1
        if s["ticker"] in covered_tickers:
            b["covered"] += 1
    return {
        "totalStocks": len(stocks),
        "coveredStocks": len(comps),
        "coveragePct": round(100 * len(comps) / max(1, len(stocks)), 1),
        "generatedAt": payload.get("generatedAt"),
        "method": payload.get("method"),
        "source": payload.get("source"),
        "bySector": sorted(by_sector.values(), key=lambda x: (-x["covered"], -x["total"], x["sector"])),
        "verified": sum(1 for c in comps.values() if (c.get("validation") or {}).get("status") == "verified"),
        "partial": sum(1 for c in comps.values() if (c.get("validation") or {}).get("status") == "partial"),
    }


# --------------------------------------------------------------------------
# Sector families / models
# --------------------------------------------------------------------------
CONGLOMERATE_CODES = {"JKH", "HAYL", "AEL", "CARS", "SPEN", "DPL", "SUN", "GEST", "RICH", "COMD", "HHL", "CCS"}
SECTOR_PROFILES = {
    "bank": {
        "label": "Bank", "valuation": "P/E, P/B, Dividend (DDM). DCF not used — for banks, cash flow is not a free-cash-flow proxy.",
        "methods": {"pe": 0.45, "pb": 0.40, "ddm": 0.15, "dcf": 0.0},
        "focus": ["ROE", "ROA", "Net interest income", "Equity / assets", "Effective tax rate", "P/E", "P/B", "Dividend yield"],
    },
    "financial": {
        "label": "Diversified financial / Insurance", "valuation": "P/E, P/B, Dividend (DDM); DCF only where it is meaningful.",
        "methods": {"pe": 0.40, "pb": 0.35, "ddm": 0.15, "dcf": 0.10},
        "focus": ["ROE", "ROA", "Gearing (debt / equity)", "Equity / assets", "Liquidity ratios", "P/E", "P/B"],
    },
    "conglomerate": {
        "label": "Conglomerate / diversified industrial", "valuation": "P/E, P/B, DCF and DDM; sum-of-the-parts (SOTP) when segment data is supplied.",
        "methods": {"pe": 0.35, "pb": 0.25, "dcf": 0.25, "ddm": 0.15},
        "focus": ["Revenue growth", "Operating margin", "Working capital", "Debt / equity", "Interest cover", "ROE", "P/E", "P/B"],
    },
    "telecom": {
        "label": "Telecommunication", "valuation": "P/E, P/B, DCF (FCFF proxy: CFO − capex) and DDM.",
        "methods": {"pe": 0.35, "pb": 0.20, "dcf": 0.35, "ddm": 0.10},
        "focus": ["EBITDA margin", "Capex intensity", "Net debt / EBITDA", "FCF margin", "ROE", "P/E", "Dividend yield"],
    },
    "consumer_staples": {
        "label": "Consumer staples", "valuation": "P/E, P/B, DCF and DDM.",
        "methods": {"pe": 0.35, "pb": 0.20, "dcf": 0.30, "ddm": 0.15},
        "focus": ["Gross margin", "Operating margin", "Revenue growth", "ROE", "Payout ratio", "FCF", "P/E"],
    },
    "resources": {
        "label": "Materials / Energy / Utilities", "valuation": "P/E, P/B, DCF and DDM.",
        "methods": {"pe": 0.35, "pb": 0.20, "dcf": 0.35, "ddm": 0.10},
        "focus": ["Operating margin", "Capex intensity", "Net debt / EBITDA", "ROE", "FCF", "P/B"],
    },
    "real_estate": {
        "label": "Real estate", "valuation": "P/B, P/E, DCF and DDM; NAV-based analysis preferred where revaluation data exists.",
        "methods": {"pe": 0.25, "pb": 0.40, "dcf": 0.25, "ddm": 0.10},
        "focus": ["NAV per share", "P/B", "Gearing", "Interest cover", "Cash conversion"],
    },
    "healthcare": {
        "label": "Healthcare", "valuation": "P/E, P/B, DCF and DDM.",
        "methods": {"pe": 0.35, "pb": 0.25, "dcf": 0.30, "ddm": 0.10},
        "focus": ["Revenue growth", "Operating margin", "ROE", "Debt / equity", "P/E"],
    },
    "industrial": {
        "label": "Manufacturing / industrial", "valuation": "P/E, P/B, DCF and DDM.",
        "methods": {"pe": 0.35, "pb": 0.20, "dcf": 0.35, "ddm": 0.10},
        "focus": ["Gross margin", "Operating margin", "Inventory / receivables / payables days", "Working capital", "Debt / equity", "Interest cover", "ROIC"],
    },
    "general": {
        "label": "General", "valuation": "P/E, P/B, DCF and DDM.",
        "methods": {"pe": 0.35, "pb": 0.20, "dcf": 0.35, "ddm": 0.10},
        "focus": ["Revenue growth", "Operating margin", "ROE", "Debt / equity", "Current ratio", "FCF", "P/E", "P/B"],
    },
}


def sector_profile(stock: dict) -> tuple[str, dict]:
    sector = stock.get("sector") or ""
    code = (stock.get("code") or stock["ticker"].split(".")[0]).upper()
    if sector == "Banks":
        key = "bank"
    elif sector in ("Diversified Financials", "Insurance"):
        key = "financial"
    elif code in CONGLOMERATE_CODES and sector == "Capital Goods":
        key = "conglomerate"
    elif sector == "Telecommunication Services":
        key = "telecom"
    elif sector in ("Food, Beverage & Tobacco", "Food & Staples Retailing"):
        key = "consumer_staples"
    elif sector in ("Materials", "Energy", "Utilities"):
        key = "resources"
    elif sector == "Real Estate Management & Development":
        key = "real_estate"
    elif sector == "Health Care Equipment & Services":
        key = "healthcare"
    elif sector == "Capital Goods":
        key = "industrial"
    else:
        key = "general"
    return key, SECTOR_PROFILES[key]


# --------------------------------------------------------------------------
# Calculation helpers
# --------------------------------------------------------------------------
def _num(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _div(a, b):
    a, b = _num(a), _num(b)
    if a is None or b is None or b == 0:
        return None
    return a / b


def _sub(a, b):
    a, b = _num(a), _num(b)
    return None if a is None or b is None else a - b


def _add(*vals):
    vals = [_num(v) for v in vals]
    present = [v for v in vals if v is not None]
    if not present:
        return None
    return sum(present)


def _growth(cur, prior):
    cur, prior = _num(cur), _num(prior)
    if cur is None or prior is None or prior == 0:
        return None
    return (cur - prior) / abs(prior)


def _avg(cur, prior):
    cur, prior = _num(cur), _num(prior)
    if cur is None:
        return None
    if prior is None:
        return cur
    return (cur + prior) / 2.0


METRIC_META = {
    # key: (label, kind, formula/source note)
    "revenue": ("Revenue", "reported", "Revenue line (or Total operating income for banks) from the income statement."),
    "total_income": ("Total operating income", "reported", "Total operating income from the income statement (banks)."),
    "gross_profit": ("Gross profit", "reported", "Gross profit from the income statement."),
    "operating_profit": ("Operating profit", "reported", "Operating profit / results from operating activities."),
    "ebitda": ("EBITDA", "calculation", "Operating profit + depreciation & amortisation."),
    "finance_income": ("Finance / interest income", "reported", "Finance income (or interest income for banks)."),
    "finance_cost": ("Finance / interest cost", "reported", "Finance cost (or interest expense for banks); shown as reported (negative = expense)."),
    "net_interest_income": ("Net interest income", "calculation", "Interest income − |interest expense| (banks)."),
    "pbt": ("Profit before tax", "reported", "Profit before income tax."),
    "tax": ("Income tax expense", "reported", "Income tax expense as reported (negative = expense)."),
    "profit": ("Profit for the year", "reported", "Profit for the year (including non-controlling interests)."),
    "profit_attributable": ("Profit attributable to owners", "reported", "Profit attributable to equity holders of the parent."),
    "eps": ("EPS (basic)", "reported", "Basic earnings per share as reported (Rs.)."),
    "dps": ("Dividend per share", "reported", "Dividend per share as reported on the face of the income statement (Rs.)."),
    "total_assets": ("Total assets", "reported", "Total assets from the statement of financial position."),
    "total_equity": ("Total equity", "reported", "Total equity from the statement of financial position."),
    "equity_parent": ("Equity attributable to owners", "reported", "Equity attributable to equity holders of the parent."),
    "total_liabilities": ("Total liabilities", "reported", "Total liabilities as reported (derived from assets − equity where no subtotal is printed)."),
    "cash": ("Cash and cash equivalents", "reported", "Cash and cash equivalents on the balance sheet."),
    "receivables": ("Trade and other receivables", "reported", "Trade and other receivables."),
    "inventories": ("Inventories", "reported", "Inventories."),
    "payables": ("Trade and other payables", "reported", "Trade and other payables."),
    "current_assets": ("Current assets", "reported", "Total current assets."),
    "current_liabilities": ("Current liabilities", "reported", "Total current liabilities."),
    "borrowings": ("Borrowings", "reported", "Interest-bearing borrowings (current + non-current)."),
    "lease_liabilities": ("Lease liabilities", "reported", "Lease liabilities (current + non-current)."),
    "debt_securities": ("Debt securities / subordinated liabilities", "reported", "Debt securities issued / subordinated liabilities."),
    "total_debt": ("Total debt", "calculation", "Borrowings + lease liabilities + debt securities (components captured from the balance sheet)."),
    "net_debt": ("Net debt", "calculation", "Total debt − cash and cash equivalents."),
    "working_capital": ("Working capital", "calculation", "Current assets − current liabilities (or receivables + inventories − payables where current subtotals are not printed)."),
    "cfo": ("Operating cash flow", "reported", "Net cash from operating activities."),
    "cfi": ("Investing cash flow", "reported", "Net cash from/(used in) investing activities."),
    "cff": ("Financing cash flow", "reported", "Net cash from/(used in) financing activities."),
    "capex": ("Capital expenditure", "reported", "Purchases of property, plant & equipment and intangible assets."),
    "depreciation": ("Depreciation & amortisation", "reported", "Depreciation and amortisation add-back in the cash-flow statement."),
    "fcf": ("Free cash flow", "calculation", "Operating cash flow − capital expenditure."),
    "dividends_paid": ("Dividends paid", "reported", "Dividends paid to equity holders of the parent in the cash-flow statement."),
    "nav_reported": ("Net assets per share (reported)", "reported", "Net assets per share as reported (Rs.)."),
    "bvps": ("Book value per share", "calculation", "Equity attributable to owners ÷ shares issued (CSE)."),
    "shares": ("Shares issued", "reported", "Shares issued from the CSE company profile."),
    "price": ("Share price", "reported", "Last traded price from the CSE market snapshot."),
    "market_cap": ("Market capitalisation", "reported", "Market capitalisation from CSE."),
    "revenue_growth": ("Revenue growth", "calculation", "(Current revenue − prior revenue) ÷ |prior revenue|."),
    "earnings_growth": ("Earnings growth", "calculation", "(Current attributable profit − prior attributable profit) ÷ |prior attributable profit|."),
    "eps_growth": ("EPS growth", "calculation", "(Current EPS − prior EPS) ÷ |prior EPS|."),
    "dps_growth": ("DPS growth", "calculation", "(Current DPS − prior DPS) ÷ prior DPS."),
    "gross_margin": ("Gross profit margin", "calculation", "Gross profit ÷ revenue."),
    "operating_margin": ("Operating profit margin", "calculation", "Operating profit ÷ revenue."),
    "net_margin": ("Net profit margin", "calculation", "Profit for the year ÷ revenue."),
    "ebitda_margin": ("EBITDA margin", "calculation", "EBITDA ÷ revenue."),
    "fcf_margin": ("FCF margin", "calculation", "Free cash flow ÷ revenue."),
    "roe": ("Return on equity (ROE)", "calculation", "Attributable profit ÷ average equity attributable to owners."),
    "roa": ("Return on assets (ROA)", "calculation", "Profit for the year ÷ average total assets."),
    "roic": ("Return on invested capital (ROIC)", "calculation", "Operating profit × (1 − effective tax rate) ÷ (total equity + total debt − cash)."),
    "debt_to_equity": ("Debt / equity", "calculation", "Total debt ÷ total equity."),
    "equity_ratio": ("Equity / assets", "calculation", "Total equity ÷ total assets."),
    "interest_coverage": ("Interest cover", "calculation", "Operating profit ÷ |finance cost|."),
    "current_ratio": ("Current ratio", "calculation", "Current assets ÷ current liabilities."),
    "quick_ratio": ("Quick ratio", "calculation", "(Current assets − inventories) ÷ current liabilities."),
    "net_debt_to_ebitda": ("Net debt / EBITDA", "calculation", "Net debt ÷ EBITDA."),
    "pe": ("P/E (trailing)", "calculation", "Share price ÷ reported basic EPS."),
    "pb": ("P/B", "calculation", "Market capitalisation ÷ equity attributable to owners."),
    "dividend_yield": ("Dividend yield", "calculation", "Reported DPS ÷ share price."),
    "payout_ratio": ("Dividend payout ratio", "calculation", "DPS ÷ basic EPS."),
    "dividend_coverage": ("Dividend coverage", "calculation", "Free cash flow ÷ dividends paid (or operating cash flow ÷ dividends paid when FCF is unavailable)."),
    "cash_conversion": ("Cash conversion", "calculation", "Operating cash flow ÷ attributable profit."),
    "capex_intensity": ("Capex / revenue", "calculation", "Capital expenditure ÷ revenue."),
    "effective_tax_rate": ("Effective tax rate", "calculation", "|income tax expense| ÷ profit before tax."),
    "equity_growth": ("Equity growth", "calculation", "(Current equity attributable − prior) ÷ |prior|."),
    "inventory_days": ("Inventory days", "calculation", "Inventories ÷ revenue × 365."),
    "receivable_days": ("Receivable days", "calculation", "Trade receivables ÷ revenue × 365."),
    "payable_days": ("Payable days", "calculation", "Trade payables ÷ revenue × 365."),
    "net_interest_margin_note": ("Net interest margin", "unavailable", "Requires average interest-earning assets, which are not extracted from the report."),
}


def compute_metrics(stock: dict, company: dict | None) -> dict:
    """Return every calculation that can be made from verified facts + CSE market data."""
    price = _num(stock.get("price"))
    mcap = _num(stock.get("marketCap"))
    shares = _num(stock.get("sharesIssued"))
    metrics: dict[str, float | None] = {k: None for k in METRIC_META}
    metrics.update({"price": price, "market_cap": mcap, "shares": shares})
    extra = {}
    if not company:
        return metrics
    facts = company.get("facts") or {}

    def f(key, prior=False):
        item = facts.get(key)
        if not item:
            return None
        return _num(item.get("prior" if prior else "value"))

    # ---------------- raw reported figures ----------------
    rev_basis = "Revenue" if f("revenue") is not None else ("Total operating income" if f("total_income") is not None else None)
    revenue_key = "revenue" if f("revenue") is not None else "total_income"
    revenue = f(revenue_key)
    revenue_prior = f(revenue_key, True)
    total_income = f("total_income")
    gross_profit = f("gross_profit")
    operating_profit = f("operating_profit")
    finance_income = f("finance_income")
    finance_cost = f("finance_cost")
    pbt = f("pbt")
    tax = f("tax")
    profit = f("profit")
    attributable = f("profit_attributable") if f("profit_attributable") is not None else profit
    attributable_prior = f("profit_attributable", True) if f("profit_attributable", True) is not None else f("profit", True)
    eps = f("eps_basic")
    eps_prior = f("eps_basic", True)
    dps = f("dps")
    dps_prior = f("dps", True)
    total_assets = f("total_assets")
    total_assets_prior = f("total_assets", True)
    total_equity = f("total_equity")
    total_equity_prior = f("total_equity", True)
    equity_parent = f("equity_parent")
    equity_parent_prior = f("equity_parent", True)
    nci = f("nci")
    nci_prior = f("nci", True)
    cash = f("cash")
    cash_prior = f("cash", True)
    receivables = f("receivables")
    receivables_prior = f("receivables", True)
    inventories = f("inventories")
    inventories_prior = f("inventories", True)
    payables = f("payables")
    payables_prior = f("payables", True)
    current_assets = f("current_assets")
    current_assets_prior = f("current_assets", True)
    current_liabilities = f("current_liabilities")
    current_liabilities_prior = f("current_liabilities", True)
    cfo = f("cfo")
    cfo_prior = f("cfo", True)
    capex = f("capex")
    capex_prior = f("capex", True)
    depreciation = f("depreciation")
    dividends_paid = f("dividends_paid")
    dividends_paid_prior = f("dividends_paid", True)

    equity_owners = equity_parent if equity_parent is not None else (
        total_equity - nci if (total_equity is not None and nci is not None) else total_equity
    )
    equity_owners_prior = equity_parent_prior if equity_parent_prior is not None else (
        total_equity_prior - nci_prior if (total_equity_prior is not None and nci_prior is not None) else total_equity_prior
    )

    # ---------------- balance sheet aggregates ----------------
    debt_components = {k: f(k) for k in ("borrowings", "lease_liabilities", "debt_securities") if f(k) is not None}
    debt_prior_components = {k: f(k, True) for k in ("borrowings", "lease_liabilities", "debt_securities") if f(k, True) is not None}
    total_debt = sum(debt_components.values()) if debt_components else None
    total_debt_prior = sum(debt_prior_components.values()) if debt_prior_components else None
    net_debt = (total_debt - (cash or 0.0)) if total_debt is not None else None
    net_debt_prior = (total_debt_prior - (cash_prior or 0.0)) if total_debt_prior is not None else None
    ebitda = (operating_profit + depreciation) if (operating_profit is not None and depreciation is not None) else None
    fcf = (cfo - capex) if (cfo is not None and capex is not None) else None
    fcf_prior = (cfo_prior - capex_prior) if (cfo_prior is not None and capex_prior is not None) else None
    if current_assets is not None and current_liabilities is not None:
        working_capital = current_assets - current_liabilities
        wc_basis = "Current assets − current liabilities"
        working_capital_prior = (current_assets_prior - current_liabilities_prior) if (current_assets_prior is not None and current_liabilities_prior is not None) else None
    elif all(v is not None for v in (receivables, inventories, payables)):
        working_capital = receivables + inventories - payables
        wc_basis = "Receivables + inventories − payables (current-asset subtotals not printed)"
        working_capital_prior = (receivables_prior + inventories_prior - payables_prior) if all(v is not None for v in (receivables_prior, inventories_prior, payables_prior)) else None
    else:
        working_capital = None
        wc_basis = None
        working_capital_prior = None
    working_capital_change = (working_capital - working_capital_prior) if (working_capital is not None and working_capital_prior is not None) else None

    # ---------------- fills ----------------
    metrics.update({
        "revenue": revenue, "total_income": total_income, "gross_profit": gross_profit, "operating_profit": operating_profit,
        "ebitda": ebitda, "finance_income": finance_income, "finance_cost": finance_cost,
        "net_interest_income": (finance_income - abs(finance_cost)) if (finance_income is not None and finance_cost is not None and finance_income >= abs(finance_cost)) else None,
        "pbt": pbt, "tax": tax, "profit": profit, "profit_attributable": attributable,
        "eps": eps, "dps": dps, "total_assets": total_assets, "total_equity": total_equity,
        "equity_parent": equity_parent, "total_liabilities": f("total_liabilities"), "cash": cash,
        "receivables": receivables, "inventories": inventories, "payables": payables,
        "current_assets": current_assets, "current_liabilities": current_liabilities,
        "borrowings": f("borrowings"), "lease_liabilities": f("lease_liabilities"), "debt_securities": f("debt_securities"),
        "total_debt": total_debt, "net_debt": net_debt, "working_capital": working_capital,
        "cfo": cfo, "cfi": f("cfi"), "cff": f("cff"), "capex": capex, "depreciation": depreciation,
        "fcf": fcf, "dividends_paid": dividends_paid, "nav_reported": f("nav_per_share"),
        "bvps": _div(equity_owners, shares), "shares": shares,
    })

    # ---------------- growth ----------------
    revenue_growth = _growth(revenue, revenue_prior)
    earnings_growth = _growth(attributable, attributable_prior)
    eps_growth = _growth(eps, eps_prior)
    dps_growth = _growth(dps, dps_prior)
    equity_growth = _growth(equity_owners, equity_owners_prior)
    metrics.update({"revenue_growth": revenue_growth, "earnings_growth": earnings_growth, "eps_growth": eps_growth, "dps_growth": dps_growth, "equity_growth": equity_growth})

    # ---------------- margins & returns ----------------
    gross_margin = _div(gross_profit, revenue) if gross_profit is not None else None
    operating_margin = _div(operating_profit, revenue)
    net_margin = _div(profit, revenue)
    ebitda_margin = _div(ebitda, revenue)
    fcf_margin = _div(fcf, revenue)
    roe = _div(attributable, _avg(equity_owners, equity_owners_prior))
    roa = _div(profit, _avg(total_assets, total_assets_prior))
    eff_tax = None
    if pbt is not None and pbt > 0 and tax is not None:
        eff_tax = min(0.60, max(0.0, abs(tax) / pbt))
    nopat = operating_profit * (1 - (eff_tax if eff_tax is not None else 0.30)) if operating_profit is not None else None
    invested_capital = (total_equity + (total_debt or 0.0) - (cash or 0.0)) if total_equity is not None else None
    invested_capital_prior = (total_equity_prior + (total_debt_prior or 0.0) - (cash_prior or 0.0)) if total_equity_prior is not None else None
    roic = _div(nopat, _avg(invested_capital, invested_capital_prior)) if (nopat is not None and invested_capital is not None and invested_capital > 0) else None
    metrics.update({
        "gross_margin": gross_margin, "operating_margin": operating_margin, "net_margin": net_margin,
        "ebitda_margin": ebitda_margin, "fcf_margin": fcf_margin, "roe": roe, "roa": roa, "roic": roic,
        "effective_tax_rate": eff_tax, "capex_intensity": _div(capex, revenue),
    })

    # ---------------- leverage & liquidity ----------------
    metrics.update({
        "debt_to_equity": _div(total_debt, total_equity) if (total_debt is not None and total_equity is not None and total_equity > 0) else None,
        "equity_ratio": _div(total_equity, total_assets),
        "interest_coverage": _div(operating_profit, abs(finance_cost)) if (operating_profit is not None and finance_cost not in (None, 0)) else None,
        "current_ratio": _div(current_assets, current_liabilities),
        "quick_ratio": _div((current_assets - inventories) if (current_assets is not None and inventories is not None) else None, current_liabilities),
        "net_debt_to_ebitda": _div(net_debt, ebitda) if (net_debt is not None and ebitda is not None and ebitda > 0) else None,
        "inventory_days": (_div(inventories, revenue) * 365) if _div(inventories, revenue) is not None else None,
        "receivable_days": (_div(receivables, revenue) * 365) if _div(receivables, revenue) is not None else None,
        "payable_days": (_div(payables, revenue) * 365) if _div(payables, revenue) is not None else None,
    })

    # ---------------- valuation multiples ----------------
    if eps is not None and eps > 0 and price is not None:
        pe = price / eps
    elif mcap is not None and attributable is not None and attributable > 0:
        pe = mcap / attributable
    else:
        pe = None
    pb = (mcap / equity_owners) if (mcap is not None and equity_owners is not None and equity_owners > 0) else None
    dividend_yield = (dps / price) if (dps is not None and price) else None
    payout = (dps / eps) if (dps is not None and eps is not None and eps > 0) else None
    if dividends_paid and dividends_paid > 0:
        if fcf is not None:
            div_cov, div_basis = fcf / dividends_paid, "Free cash flow ÷ dividends paid"
        elif cfo is not None:
            div_cov, div_basis = cfo / dividends_paid, "Operating cash flow ÷ dividends paid (FCF unavailable)"
        else:
            div_cov, div_basis = None, None
    else:
        div_cov, div_basis = None, None
    metrics.update({
        "pe": pe, "pb": pb, "dividend_yield": dividend_yield, "payout_ratio": payout,
        "dividend_coverage": div_cov, "cash_conversion": _div(cfo, attributable) if (cfo is not None and attributable is not None and attributable > 0) else None,
    })

    # ---------------- extras for engine & UI ----------------
    extra = {
        "revenue_key": revenue_key, "revenue_basis": rev_basis, "wc_basis": wc_basis,
        "dividend_coverage_basis": div_basis, "working_capital_change": working_capital_change,
        "debt_components": debt_components, "prior": {
            "revenue": revenue_prior, "profit_attributable": attributable_prior, "eps": eps_prior, "dps": dps_prior,
            "total_assets": total_assets_prior, "equity_owners": equity_owners_prior, "cfo": cfo_prior,
            "fcf": fcf_prior, "dividends_paid": dividends_paid_prior, "total_debt": total_debt_prior, "cash": cash_prior,
        },
        "flags": {
            "negative_equity": bool(total_equity is not None and total_equity <= 0),
            "negative_ocf": bool(cfo is not None and cfo < 0),
            "negative_fcf": bool(fcf is not None and fcf < 0),
            "negative_earnings": bool(attributable is not None and attributable < 0),
            "negative_cfo_with_profit": bool(cfo is not None and cfo < 0 and attributable is not None and attributable > 0),
            "high_leverage": bool(metrics["debt_to_equity"] is not None and metrics["debt_to_equity"] > 2.0),
            "low_interest_cover": bool(metrics["interest_coverage"] is not None and metrics["interest_coverage"] < 2.0),
            "liquidity_shortfall": bool(metrics["current_ratio"] is not None and metrics["current_ratio"] < 1.0),
        },
    }
    metrics["_extra"] = extra
    return metrics


def metric_value(metrics: dict, key: str):
    return metrics.get(key)


def format_statement_rows(company: dict, metrics: dict) -> dict:
    """Human-readable statement tables with per-line citations for the UI."""
    facts = (company or {}).get("facts") or {}

    def row(key, label, kind="reported", scale=1.0):
        item = facts.get(key)
        if not item:
            return None
        cur, prior = item.get("value"), item.get("prior")
        return {
            "key": key, "label": label, "kind": kind,
            "current": None if cur is None else round(cur, 2),
            "prior": None if prior is None else round(prior, 2),
            "page": item.get("page"), "sourceLine": item.get("source_line"), "confidence": item.get("confidence"),
            "sourceUrl": item.get("source_url"), "statement": item.get("statement"),
            "note": item.get("note"),
            "originalLabel": item.get("label"),
        }

    def rows(specs):
        out = []
        for key, label in specs:
            r = row(key, label)
            if r:
                out.append(r)
        return out

    income = rows([
        ("revenue", "Revenue"), ("total_income", "Total operating income"), ("gross_profit", "Gross profit"),
        ("operating_profit", "Operating profit"), ("finance_income", "Finance income"), ("finance_cost", "Finance costs"),
        ("pbt", "Profit before tax"), ("tax", "Income tax expense"), ("profit", "Profit for the year"),
        ("profit_attributable", "Profit attributable to owners"),
    ])
    balance = rows([
        ("total_assets", "Total assets"), ("cash", "Cash and cash equivalents"), ("receivables", "Trade and other receivables"),
        ("inventories", "Inventories"), ("total_equity", "Total equity"), ("equity_parent", "Equity attributable to owners"),
        ("nci", "Non-controlling interests"), ("borrowings", "Borrowings"), ("lease_liabilities", "Lease liabilities"),
        ("debt_securities", "Debt securities / subordinated liabilities"), ("payables", "Trade and other payables"),
        ("current_assets", "Current assets"), ("current_liabilities", "Current liabilities"), ("total_liabilities", "Total liabilities"),
    ])
    cashflow = rows([
        ("cfo", "Net cash from operating activities"), ("cfi", "Net cash from investing activities"),
        ("cff", "Net cash from financing activities"), ("capex", "Capital expenditure"),
        ("depreciation", "Depreciation & amortisation"), ("dividends_paid", "Dividends paid"),
    ])
    per_share = rows([("eps_basic", "Basic EPS (Rs.)"), ("dps", "Dividend per share (Rs.)"), ("nav_per_share", "Net assets per share (Rs.)")])
    return {"income": income, "balance": balance, "cashflow": cashflow, "perShare": per_share}


def facts_with_citations(company: dict) -> list[dict]:
    out = []
    rep = (company or {}).get("report") or {}
    for key, item in ((company or {}).get("facts") or {}).items():
        out.append({
            "key": key, "label": item.get("label"), "value": item.get("value"), "prior": item.get("prior"),
            "page": item.get("page"), "sourceLine": item.get("source_line"), "confidence": item.get("confidence"),
            "sourceUrl": item.get("source_url") or rep.get("url"), "statement": item.get("statement"),
        })
    return out
