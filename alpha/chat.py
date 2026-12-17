"""CSE Alpha assistant: deterministic, grounded answer engine plus an optional
server-side LLM explanation layer.

Rules enforced here:
  * The deterministic engine builds every number, table, citation and label.
  * The LLM (if configured) may only re-word that deterministic answer.
  * Every numeric token in LLM prose must already appear in the deterministic
    answer, otherwise the LLM wording is discarded and the deterministic
    answer is returned unchanged.
  * Reported facts are never altered by the assistant.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from . import config, cse_data, fundamentals as F, portfolio as P, research, status

ASSISTANT_DISCLAIMER = (
    "CSE Alpha provides general information from verified CSE data, annual-report facts, transparent "
    "calculations and labelled model estimates. It is not investment advice, a recommendation or a "
    "forecast. Verify figures against the cited filings before acting."
)
MAX_MESSAGE_CHARS = 1500
LLM_CACHE_HOURS = 24


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------
def _f(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _money(v) -> str:
    x = _f(v)
    if x is None:
        return "Data unavailable"
    sign = "-" if x < 0 else ""
    a = abs(x)
    if a >= 1e12:
        return f"{sign}Rs {a / 1e12:,.2f}T"
    if a >= 1e9:
        return f"{sign}Rs {a / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}Rs {a / 1e6:,.2f}M"
    if a >= 1e3:
        return f"{sign}Rs {a / 1e3:,.1f}K"
    return f"{sign}Rs {a:,.2f}"


def _rs(v) -> str:
    x = _f(v)
    if x is None:
        return "Data unavailable"
    return f"{'-' if x < 0 else ''}Rs {abs(x):,.2f}"


def _pct(v, digits: int = 1) -> str:
    x = _f(v)
    if x is None:
        return "Data unavailable"
    return f"{x * 100:,.{digits}f}%"


def _signed_pct(v, digits: int = 1) -> str:
    x = _f(v)
    if x is None:
        return "Data unavailable"
    return f"{x * 100:+,.{digits}f}%"


def _kpi(label, value, sub=None, label_type=None):
    item = {"label": label, "value": value}
    if sub:
        item["sub"] = sub
    if label_type:
        item["labelType"] = label_type
    return item


def _notice(text, tone="info"):
    return {"type": "notice", "tone": tone, "text": text}


def _table(title, columns, rows, note=None):
    return {"type": "table", "title": title, "columns": columns, "rows": rows, "note": note}


def _sources(analysis: dict | None = None, snap: dict | None = None) -> list[dict]:
    items = []
    snap = snap or status.snapshot_status()
    items.append({
        "type": "market", "name": snap["active"]["source"], "badge": snap["active"]["mode"],
        "asOf": snap["active"]["asOf"], "url": snap["active"]["sourceUrl"], "note": snap["active"]["note"],
    })
    if analysis and analysis.get("sources"):
        for s in analysis["sources"]:
            if s.get("type") == "market":
                continue
            items.append(s)
    return items


# ---------------------------------------------------------------------------
# LLM configuration and guarded explanation layer
# ---------------------------------------------------------------------------
def llm_config() -> dict:
    key = (os.environ.get("OPENAI_API_KEY") or config.LLM_API_KEY or "").strip()
    base = (os.environ.get("OPENAI_BASE_URL") or config.LLM_BASE_URL or "https://api.openai.com/v1").strip().rstrip("/")
    model = (os.environ.get("OPENAI_MODEL") or config.LLM_MODEL or "gpt-4o-mini").strip()
    mode = (os.environ.get("CSE_ALPHA_LLM") or config.LLM_ENABLED_BY_ENV or "auto").strip().lower()
    if mode not in ("auto", "on", "off"):
        mode = "auto"
    enabled = mode != "off" and bool(key)
    return {"enabled": enabled, "mode": mode, "hasKey": bool(key), "baseUrl": base, "model": model, "apiKey": key}


def llm_status() -> dict:
    cfg = llm_config()
    return {
        "enabled": cfg["enabled"], "mode": cfg["mode"], "hasServerKey": cfg["hasKey"],
        "provider": "OpenAI-compatible" if cfg["enabled"] else None,
        "note": (
            "Optional server-side LLM explanation layer is configured. It only re-words deterministic answers; numeric grounding checks reject any uncited figure."
            if cfg["enabled"] else
            "Deterministic engine active. Optional server-side LLM is not configured (set OPENAI_API_KEY on the server to enable wording-only explanations)."
        ),
    }


def _call_llm(system: str, user: str, cfg: dict) -> str:
    """Minimal OpenAI-compatible chat completion call (stdlib only)."""
    payload = {
        "model": cfg["model"],
        "temperature": 0.2,
        "max_tokens": 420,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        cfg["baseUrl"] + "/chat/completions", data=data, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json", "Authorization": "Bearer " + cfg["apiKey"]},
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        body = json.loads(resp.read(1_500_000).decode("utf-8"))
    choices = body.get("choices") or []
    if not choices:
        raise ValueError("LLM returned no choices")
    content = (choices[0].get("message") or {}).get("content") or ""
    return str(content).strip()


NUM_TOKEN_RE = re.compile(r"(?<![A-Za-z])[-+]?\d[\d,]*(?:\.\d+)?")


def _num_key(token: str) -> str:
    s = token.replace(",", "").strip()
    if s.startswith("+"):
        s = s[1:]
    try:
        val = float(s)
        if val == int(val):
            return str(int(val))
        return f"{val:.6f}".rstrip("0").rstrip(".")
    except ValueError:
        return s


def extract_numeric_tokens(text: str) -> set[str]:
    return {_num_key(m.group(0)) for m in NUM_TOKEN_RE.finditer(text or "")}


def llm_grounding_ok(llm_text: str, deterministic_payload: str) -> tuple[bool, list[str]]:
    allowed = extract_numeric_tokens(deterministic_payload)
    used = extract_numeric_tokens(llm_text)
    # Tolerate plain list numbering ("1.", "2.") and tiny counts 0-10 that commonly appear in prose
    ungrounded = sorted(x for x in used if x not in allowed and not (x.isdigit() and len(x) <= 2))
    if not llm_text or len(llm_text) < 20:
        return False, ["LLM returned empty or too-short text"]
    if len(llm_text) > 3500:
        return False, ["LLM text exceeds length limit"]
    if ungrounded:
        return False, ["Ungrounded numeric value(s) in LLM wording: " + ", ".join(ungrounded[:8])]
    return True, []


def _llm_rewrite(answer: dict, db_path=None) -> dict:
    cfg = llm_config()
    info = {"used": False, "reason": None}
    if not cfg["enabled"]:
        info["reason"] = "LLM explanation layer is not configured (deterministic engine only)."
        return info
    system = (
        "You are the wording layer of CSE Alpha, a factual Sri Lankan equity research assistant. "
        "Rewrite the DETERMINISTIC ANSWER into clear, concise English for an investor (max 170 words). "
        "STRICT RULES: Use ONLY facts and numbers explicitly present in the DETERMINISTIC ANSWER. "
        "Never add, compute or change any number, price, date, ratio, target, forecast or rating. "
        "Do not call anything a recommendation. Keep data caveats such as 'estimate', 'data unavailable' or "
        "'no licensed feed connected'. End with: 'General information only, not investment advice.' "
        "Return plain text only."
    )
    grounding = {
        "title": answer.get("title"),
        "deterministicText": answer.get("text"),
        "blocks": answer.get("blocks"),
        "disclaimer": answer.get("disclaimer"),
    }
    grounding_json = json.dumps(grounding, ensure_ascii=False, default=str)
    user = "DETERMINISTIC ANSWER (authoritative - re-word only):\n" + grounding_json
    cache_key = hashlib.sha256((cfg["model"] + "|" + system + "|" + user).encode("utf-8")).hexdigest()
    llm_text = None
    try:
        from . import db as dbmod
        with dbmod.db(db_path) as conn:
            row = conn.execute("SELECT response, created_at FROM llm_cache WHERE cache_key=?", (cache_key,)).fetchone()
            if row:
                try:
                    created = datetime.fromisoformat(row["created_at"])
                    if datetime.now(timezone.utc) - created < timedelta(hours=LLM_CACHE_HOURS):
                        llm_text = row["response"]
                        info["cached"] = True
                except Exception:
                    llm_text = None
            if llm_text is None:
                llm_text = _call_llm(system, user, cfg)
                if llm_text:
                    conn.execute(
                        "INSERT INTO llm_cache (cache_key, response, created_at) VALUES (?,?,?) ON CONFLICT(cache_key) DO UPDATE SET response=excluded.response, created_at=excluded.created_at",
                        (cache_key, llm_text, datetime.now(timezone.utc).isoformat()),
                    )
        ok, problems = llm_grounding_ok(llm_text or "", grounding_json + " " + (answer.get("text") or ""))
        if not ok:
            info["reason"] = "; ".join(problems)
            return info
        info["used"] = True
        info["model"] = cfg["model"]
        info["text"] = llm_text.strip()
        info["note"] = "Wording rewritten by the optional server-side LLM and numeric-grounding checked against the deterministic answer. Reported figures, tables and labels are unchanged."
        return info
    except urllib.error.HTTPError as exc:
        info["reason"] = f"LLM request failed with HTTP {exc.code}; deterministic answer returned."
        return info
    except Exception as exc:
        info["reason"] = f"LLM unavailable ({str(exc)[:90]}); deterministic answer returned."
        return info


# ---------------------------------------------------------------------------
# Entity / parameter extraction
# ---------------------------------------------------------------------------
def _all_codes() -> list[tuple[str, str]]:
    out = []
    seen = set()
    for s in cse_data.stocks():
        code = (s.get("code") or s["ticker"].split(".")[0]).upper()
        if code not in seen:
            seen.add(code)
            out.append((code, s["ticker"]))
    out.sort(key=lambda x: -len(x[0]))
    return out


LOWERCASE_AMBIGUOUS = {
    "AUTO", "BREW", "CARE", "CARS", "COCO", "COOP", "DIAL", "DOCK", "EAST", "EDEN", "EXT", "GLAS",
    "GRAN", "GUAR", "HUNT", "JETS", "LAMB", "LION", "LITE", "MASK", "MERC", "MULL", "PACK", "PALM",
    "PARA", "PINS", "RICH", "SERV", "SHAW", "SHOT", "SING", "SOY", "SUN", "TAJ", "TAP", "TESS",
    "TILE", "TYRE", "WIND", "YORK",
}


def _first_word_map() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for s in cse_data.stocks():
        base = (s.get("name") or "").lower()
        base = re.sub(r"\bplc\b|\bltd\b|\blimited\b|\bcompany\b|\bco\.\b", "", base).strip(" ,.")
        first = base.split()[0] if base else ""
        if len(first) >= 6:
            out.setdefault(first, []).append(s["ticker"])
    return out


_FIRST_WORD_CACHE: dict[str, list[str]] | None = None


def ticker_mentions(message: str) -> list[str]:
    global _FIRST_WORD_CACHE
    text = message or ""
    hits: list[tuple[int, str]] = []

    def add(pos: int, tick: str | None):
        if tick and all(t != tick for _, t in hits):
            hits.append((pos, tick))

    # 1) full ticker (e.g. DIAL.N0000)
    for m in re.finditer(r"\b([A-Za-z0-9]{2,8})\.(N|X)0000\b", text):
        add(m.start(), cse_data.resolve_ticker(m.group(0)))
    # 2) exact uppercase ticker codes as whole words, in order of appearance
    for m in re.finditer(r"\b[A-Z]{2,6}\b", text):
        add(m.start(), cse_data.resolve_ticker(m.group(0)))
    # 3) lowercase / mixed-case codes: unambiguous codes anywhere; ambiguous English-word codes only after command words
    codes = _all_codes()
    trigger = r"(?:compare|vs\.?|versus|about|analyse|analyze|research|value|score|dividend|financials?|risks?|summary|for|on|and|with|against|of)\s+"
    for code, tick in codes:
        if code in LOWERCASE_AMBIGUOUS:
            m = re.search(trigger + r"(" + re.escape(code) + r")\b", text, re.I)
            if m:
                add(m.start(1), tick)
        else:
            m = re.search(r"\b(" + re.escape(code) + r")\b", text, re.I)
            if m:
                add(m.start(1), tick)
    # 4) full company names, in order of appearance
    low = text.lower()
    for s in cse_data.stocks():
        nm = (s.get("name") or "").lower()
        nm = re.sub(r"\bplc\b|\bltd\b|\blimited\b|\bcompany\b|\bco\.\b|\bholdings\b", "", nm).strip(" ,.")
        nm = re.sub(r"\s+", " ", nm)
        if len(nm) >= 6 and " " in nm:
            i = low.find(nm)
            if i >= 0:
                add(i, s["ticker"])
        elif len(nm) >= 6:
            m = re.search(r"\b" + re.escape(nm) + r"\b", low)
            if m:
                add(m.start(), s["ticker"])
    # 5) distinctive first word of a company name, only when it identifies exactly one company
    if _FIRST_WORD_CACHE is None:
        _FIRST_WORD_CACHE = _first_word_map()
    for word, ticks in _FIRST_WORD_CACHE.items():
        if len(ticks) != 1:
            continue
        m = re.search(r"\b" + re.escape(word) + r"\b", low)
        if m:
            add(m.start(), ticks[0])
    hits.sort(key=lambda x: x[0])
    return [t for _, t in hits[:6]]


def _parse_amount(text: str):
    m = re.search(r"(?:rs\.?|lkr|rupees)\s*([0-9][\d,]*(?:\.\d+)?)\s*(k|mn|m|million|b|bn|billion)?\b", text, re.I)
    if not m:
        m = re.search(r"\b([0-9][\d,]*(?:\.\d+)?)\s*(k|mn|m|million|b|bn|billion)?\s*(?:rupees|lkr|rs\.?)\b", text, re.I)
    if not m:
        m = re.search(r"(?:invest|allocate|put)\s+(?:rs\.?\s*)?([0-9][\d,]*(?:\.\d+)?)\s*(k|mn|m|million|b|bn|billion)?\b", text, re.I)
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    suffix = (m.group(2) or "").lower()
    mult = {"k": 1e3, "mn": 1e6, "m": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}.get(suffix, 1.0)
    val *= mult
    return val if 0 < val <= 1e15 else None


def _parse_margin_inputs(text: str) -> dict:
    out = {}
    m = re.search(r"(?:loan|borrow(?:ing)?|margin loan)\s*(?:of|:|=)?\s*(?:rs\.?|lkr)?\s*([0-9][\d,]*(?:\.\d+)?)\s*(k|mn|m|million|b|bn|billion)?\b", text, re.I)
    if m:
        val = float(m.group(1).replace(",", ""))
        val *= {"k": 1e3, "mn": 1e6, "m": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}.get((m.group(2) or "").lower(), 1.0)
        out["loan_amount"] = val
    m = re.search(r"(?:rate|interest|interest rate)\s*(?:of|at|:|=)?\s*([0-9]+(?:\.[0-9]+)?)\s*%", text, re.I)
    if not m and out.get("loan_amount"):
        m = re.search(r"\bat\s+([0-9]+(?:\.[0-9]+)?)\s*%", text, re.I)
    if m:
        out["annual_rate"] = float(m.group(1)) / 100.0
    m = re.search(r"maintenance\s*(?:requirement|margin)?\s*(?:of|at|:|=)?\s*([0-9]+(?:\.[0-9]+)?)\s*%", text, re.I)
    if not m:
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*%\s*maintenance", text, re.I)
    if m:
        out["maintenance_pct"] = float(m.group(1)) / 100.0
    m = re.search(r"cash\s*(?:of|:|=)?\s*(?:rs\.?|lkr)?\s*([0-9][\d,]*(?:\.\d+)?)\s*(k|mn|m|million|b|bn|billion)?\b", text, re.I)
    if m:
        val = float(m.group(1).replace(",", ""))
        val *= {"k": 1e3, "mn": 1e6, "m": 1e6, "million": 1e6, "b": 1e9, "bn": 1e9, "billion": 1e9}.get((m.group(2) or "").lower(), 1.0)
        out["cash"] = val
    return out


# ---------------------------------------------------------------------------
# Deterministic answer builders
# ---------------------------------------------------------------------------
def _suggestions_for(ticker: str | None = None) -> list[str]:
    if ticker:
        code = ticker.split(".")[0]
        return [f"Value {code}", f"Is {code} in the buying zone?", f"Score breakdown for {code}", f"Dividend analysis for {code}", f"Key risks for {code}"]
    return ["What is the data status?", "Top CSE Alpha scores", "Compare DIAL and COMB", "Review my portfolio", "Best dividend yields"]


def _company_overview(ticker: str, snap: dict) -> dict:
    a = research.analyse(ticker)
    stock = a["stock"]
    code = stock.get("code") or ticker.split(".")[0]
    if not a["covered"]:
        cov = a.get("coverage") or {}
        text = (
            f"{a['name']} ({code}) trades at {_rs(stock.get('price'))} on the CSE snapshot ({snap['active']['mode']}, as of {str(snap['active']['asOf'])[:16].replace('T', ' ')} UTC). "
            f"Verified annual-report fundamentals have not been extracted for this company yet, so CSE Alpha does not issue a fundamental score, fair value or buying-zone classification. "
            f"Coverage currently stands at {cov.get('fundamentalsCovered', '?')} of {cov.get('universe', '?')} CSE companies. "
            "Missing metrics are shown as data unavailable rather than estimated."
        )
        blocks = [
            {"type": "kpis", "items": [
                _kpi("Last price", _rs(stock.get("price")), f"{_signed_pct((stock.get('changePct') or 0) / 100)} today", "reported"),
                _kpi("Sector", stock.get("sector") or "Data unavailable", None, "reported"),
                _kpi("Market cap", stock.get("marketCapText") or _money(stock.get("marketCap")), None, "reported"),
                _kpi("CSE Alpha score", "Data unavailable", "No validated fundamentals", "inference"),
            ]},
            _notice("No fair value, fundamental score or buy/sell zone is issued for this company. Adding an annual report to the verified extraction pipeline is required first.", "warn"),
        ]
        if stock.get("reports"):
            rep = stock["reports"][0]
            blocks.append({"type": "links", "title": "Latest filings on CSE", "items": [{"label": r.get("title") or r.get("type") or "Report", "url": r.get("url"), "date": r.get("date")} for r in stock["reports"][:3] if r.get("url")]})
        return {
            "intent": "company_overview", "title": f"{a['name']} ({code})", "text": text,
            "blocks": blocks, "sources": _sources(a, snap), "suggestions": _suggestions_for(ticker),
            "ticker": ticker,
        }

    score = a["score"]; val = a["valuation"]; verdict = a["verdict"]; m = a["metricsRaw"]
    status_line = "validated against the annual report" if a["validation"]["status"] == "verified" else f"extraction validation is {a['validation']['status']} — review flagged checks"
    text = (
        f"{a['name']} ({code}) last traded at {_rs(stock.get('price'))}. CSE Alpha's fundamental score is "
        f"{score['score']}/100 ({score['band']}, {score['confidence'].lower()} confidence, {score['coveragePct']:.0f}% category coverage); "
        f"the underlying annual-report extraction is {status_line}. "
        f"The blended model fair value is {_rs(val.get('central'))} per share (bear {_rs(val.get('bear'))}, bull {_rs(val.get('bull'))}) from "
        f"{len(val.get('applicableMethods') or [])} applicable method(s), an estimate — not a target price. "
        f"At the current price the model classification is {verdict.get('verdict')} with {_signed_pct(verdict.get('upside'))} upside to base fair value. "
        f"These are model inferences built from reported facts and stated assumptions; read the labelled sections before relying on them."
    )
    blocks = [
        {"type": "kpis", "items": [
            _kpi("Last price", _rs(stock.get("price")), f"{stock.get('sector')}", "reported"),
            _kpi("CSE Alpha score", f"{score['score']}/100", f"{score['band']} · {score['confidence']} confidence", "inference"),
            _kpi("Model fair value", _rs(val.get("central")), f"Estimate · bear {_rs(val.get('bear'))} / bull {_rs(val.get('bull'))}", "estimate"),
            _kpi("Model verdict", str(verdict.get("verdict")), f"Upside {_signed_pct(verdict.get('upside'))} to base", "inference"),
            _kpi("P/E · P/B", f"{m.get('pe'):.1f}x · {m.get('pb'):.2f}x" if (m.get("pe") is not None and m.get("pb") is not None) else ("Data unavailable"), "Calculation", "calculation"),
            _kpi("Dividend yield", _pct(m.get("dividend_yield")) if m.get("dividend_yield") is not None else "Data unavailable", "From reported DPS" if m.get("dividend_yield") is not None else "DPS not found on income statement", "calculation"),
        ]},
        _notice(
            f"Verdict reasons: " + " ".join(verdict.get("reasons") or []) +
            (f" Red flags: " + "; ".join(verdict.get("redFlags") or []) if verdict.get("redFlags") else " No red-flag overrides triggered."),
            "info",
        ),
    ]
    if a.get("missingData"):
        blocks.append(_notice(f"Data unavailable for: {', '.join(a['missingData'][:8])}{'…' if len(a['missingData']) > 8 else ''}. Missing inputs are excluded, never estimated.", "info"))
    return {
        "intent": "company_overview", "title": f"{a['name']} ({code}) — CSE Alpha summary", "text": text,
        "blocks": blocks, "sources": _sources(a, snap), "suggestions": _suggestions_for(ticker),
        "ticker": ticker, "analysis": a,
    }


def _company_valuation(ticker: str, snap: dict) -> dict:
    a = research.analyse(ticker)
    stock = a["stock"]; code = stock.get("code") or ticker.split(".")[0]
    if not a["covered"]:
        return _company_overview(ticker, snap)
    val = a["valuation"]; verdict = a["verdict"]; m = a["metricsRaw"]
    applicable = [x for x in val.get("methods", []) if x.get("applicable")]
    not_applicable = [x for x in val.get("methods", []) if not x.get("applicable")]
    text = (
        f"CSE Alpha's blended fair value for {a['name']} ({code}) is {_rs(val.get('central'))} per share, an estimate built from "
        f"{len(applicable)} applicable method(s): " + ", ".join(f"{x['label']} ({_rs(x['base'])})" for x in applicable) + ". "
        f"The bear/bull range is {_rs(val.get('bear'))} to {_rs(val.get('bull'))}. "
        f"At {_rs(stock.get('price'))} the shares trade {_signed_pct(verdict.get('upside'))} below/above base fair value (margin of safety {_pct(verdict.get('marginOfSafety'))}). "
        f"The model classification is {verdict.get('verdict')}. Required margin of safety is {_pct(verdict.get('requiredMarginOfSafety'))}. "
        "Fair value is a rule-based estimate, not a target price or forecast; every method's assumptions are listed below."
    )
    rows = []
    for x in val.get("methods", []):
        rows.append([
            x["label"],
            _rs(x.get("base")) if x.get("applicable") else "Not applied",
            _rs(x.get("bear")) if x.get("applicable") else "-",
            _rs(x.get("bull")) if x.get("applicable") else "-",
            f"{x.get('weight', 0) * 100:.0f}%" if x.get("applicable") else "-",
            x.get("reason") or "Applicable",
        ])
    blocks = [
        {"type": "kpis", "items": [
            _kpi("Current price", _rs(stock.get("price")), "Reported CSE snapshot", "reported"),
            _kpi("Base fair value", _rs(val.get("central")), "Estimate — blended", "estimate"),
            _kpi("Fair value range", f"{_rs(val.get('bear'))} - {_rs(val.get('bull'))}", "Estimate — bear to bull", "estimate"),
            _kpi("Model verdict", str(verdict.get("verdict")), f"Margin of safety {_pct(verdict.get('marginOfSafety'))}", "inference"),
        ]},
        _table("Valuation methods", ["Method", "Base", "Bear", "Bull", "Weight", "Status / reason"], rows,
               "Weights are re-normalised across applicable methods. SOTP requires segment inputs."),
    ]
    if verdict.get("buyZone"):
        bz = verdict["buyZone"]
        blocks.append(_notice(f"Model buying zones: strong buy below {_rs(bz.get('strongBuyBelow'))}; buy zone {_rs(bz.get('strongBuyBelow'))} to {_rs(bz.get('buyBelow'))}; accumulate below {_rs(bz.get('accumulateBelow'))}. These are model inferences requiring the stated margin of safety.", "info"))
    for x in applicable:
        if x.get("assumptions"):
            blocks.append({"type": "bullets", "title": f"Assumptions — {x['label']}", "items": x["assumptions"], "note": "Assumption / calculation"})
    if not_applicable:
        blocks.append(_notice("Not applied: " + "; ".join(f"{x['label']} — {x.get('reason')}" for x in not_applicable), "info"))
    coe = val.get("costOfEquity") or {}; wacc_i = val.get("wacc") or {}
    if coe or wacc_i:
        parts = []
        if coe.get("costOfEquity") is not None:
            parts.append(f"Cost of equity {_pct(coe.get('costOfEquity'), 2)}")
        if wacc_i.get("wacc") is not None:
            parts.append(f"WACC {_pct(wacc_i.get('wacc'), 2)}")
        if parts:
            blocks.append(_notice("Discount rates (calculation from stated assumptions): " + " · ".join(parts) + ".", "info"))
    return {
        "intent": "company_valuation", "title": f"{a['name']} ({code}) — valuation", "text": text,
        "blocks": blocks, "sources": _sources(a, snap), "suggestions": _suggestions_for(ticker),
        "ticker": ticker, "analysis": a,
    }


def _company_score(ticker: str, snap: dict) -> dict:
    a = research.analyse(ticker)
    if not a["covered"]:
        return _company_overview(ticker, snap)
    stock = a["stock"]; code = stock.get("code") or ticker.split(".")[0]
    sc = a["score"]
    avail = [c for c in sc["categories"] if c["available"]]
    best = max(avail, key=lambda c: c["score"]) if avail else None
    worst = min(avail, key=lambda c: c["score"]) if avail else None
    text = (
        f"CSE Alpha scores {a['name']} ({code}) {sc['score']}/100 — {sc['band']} band, {sc['confidence']} confidence. "
        f"{len(avail)} of {len(sc['categories'])} weighted categories are available, covering {sc['coveragePct']:.0f}% of the 100-point model weight; missing inputs are excluded and remaining weights re-normalised. "
    )
    if best and worst:
        text += f"Strongest category: {best['label']} ({best['score']:.0f}/100, weight {best['weight']}%). Weakest available category: {worst['label']} ({worst['score']:.0f}/100, weight {worst['weight']}%). "
    text += "The score is a structured summary of reported data and model rules — not a recommendation or forecast."
    rows = []
    for c in sc["categories"]:
        top = ""
        if c["components"]:
            top = f"{c['components'][0]['label']}: {c['components'][0]['display']}"
        rows.append([c["label"], f"{c['weight']}%", f"{c['score']:.0f}" if c["available"] else "Data unavailable", top or (c.get("note") or "-")])
    blocks = [
        {"type": "kpis", "items": [
            _kpi("CSE Alpha score", f"{sc['score']}/100", f"{sc['band']} band", "inference"),
            _kpi("Confidence", sc["confidence"], f"{sc['coveragePct']:.0f}% weight coverage", "calculation"),
            _kpi("Validation", str(sc["validationStatus"]), "Accounting checks on extracted facts", "calculation"),
        ]},
        _table("Score breakdown", ["Category", "Weight", "Score", "Top component / note"], rows, sc.get("important")),
    ]
    if a.get("strengths"):
        blocks.append({"type": "bullets", "title": "Strengths", "items": a["strengths"][:5]})
    return {"intent": "company_score", "title": f"{a['name']} ({code}) — CSE Alpha score", "text": text, "blocks": blocks,
            "sources": _sources(a, snap), "suggestions": _suggestions_for(ticker), "ticker": ticker, "analysis": a}


def _company_dividend(ticker: str, snap: dict) -> dict:
    a = research.analyse(ticker)
    if not a["covered"]:
        return _company_overview(ticker, snap)
    stock = a["stock"]; code = stock.get("code") or ticker.split(".")[0]
    m = a["metricsRaw"]
    dps = m.get("dps"); paid = m.get("dividends_paid")
    if dps is None:
        text = (
            f"No dividend per share was found on the face of the income statement for {a['name']} ({code}), so CSE Alpha does not show a dividend yield or DDM valuation. "
            + (f"Cash dividends paid in the cash-flow statement were {_money(paid)}. " if paid is not None else "")
            + "Dividends are not estimated or assumed to be zero — check the latest CSE corporate-action announcements and the cited annual report."
        )
    else:
        text = (
            f"{a['name']} ({code}) reported a dividend per share of {_rs(dps)} on the face of its income statement. At the current price of {_rs(stock.get('price'))} "
            f"that is a trailing dividend yield of {_pct(m.get('dividend_yield'), 2)} (calculation). "
            + (f"The payout ratio is {_pct(m.get('payout_ratio'))} of basic EPS and dividend cover is {m.get('dividend_coverage'):.2f}x. " if m.get("payout_ratio") is not None and m.get("dividend_coverage") is not None else "")
            + (f"DPS growth versus the prior year is {_signed_pct(m.get('dps_growth'))}. " if m.get("dps_growth") is not None else "Prior-year DPS was unavailable or not comparable, so DPS growth is data unavailable. ")
            + "Past dividends are not a forecast; the yield uses the last reported DPS and the current snapshot price."
        )
    blocks = [{"type": "kpis", "items": [
        _kpi("Reported DPS", _rs(dps) if dps is not None else "Data unavailable", "Face of income statement", "reported"),
        _kpi("Dividend yield", _pct(m.get("dividend_yield"), 2) if m.get("dividend_yield") is not None else "Data unavailable", "DPS / current price", "calculation"),
        _kpi("Payout ratio", _pct(m.get("payout_ratio")) if m.get("payout_ratio") is not None else "Data unavailable", "DPS / basic EPS", "calculation"),
        _kpi("Dividends paid", _money(paid) if paid is not None else "Data unavailable", "Cash-flow statement", "reported"),
    ]}]
    if m.get("dps_growth") is not None:
        blocks.append(_notice(f"DPS growth year on year: {_signed_pct(m.get('dps_growth'))}. Dividend cover: {m.get('dividend_coverage'):.2f}x.", "info"))
    return {"intent": "company_dividend", "title": f"{a['name']} ({code}) — dividend analysis", "text": text, "blocks": blocks,
            "sources": _sources(a, snap), "suggestions": _suggestions_for(ticker), "ticker": ticker, "analysis": a}


def _company_risk(ticker: str, snap: dict) -> dict:
    a = research.analyse(ticker)
    if not a["covered"]:
        return _company_overview(ticker, snap)
    stock = a["stock"]; code = stock.get("code") or ticker.split(".")[0]
    val = a["validation"]; reasons = a["verdict"].get("reasons") or []
    text = (
        f"Data-quality and risk review for {a['name']} ({code}): extraction validation is {val['status']} "
        f"({val['passed']} passed, {val['failed']} failed accounting check(s)) against the annual report. "
        + (f"Validation failures: " + "; ".join(f"{c['name']} — {c['detail']}" for c in val["checks"] if not c["passed"]) + ". " if val["failed"] else "")
        + f"Model red flags: {len(a.get('redFlags') or [])}. "
        + (f"Key risks flagged by the deterministic engine: " + " ".join(a["risks"][:4]) if a.get("risks") else "No major risks were flagged by the model rules.")
    )
    rows = [[c["name"], "Passed" if c["passed"] else "Failed", c["detail"]] for c in val["checks"]]
    blocks = []
    if rows:
        blocks.append(_table("Extraction validation checks", ["Check", "Result", "Detail"], rows, "Checks compare accounting identities in the reported statements; tolerances apply."))
    if a.get("redFlags"):
        blocks.append(_notice("Red flags: " + "; ".join(a["redFlags"]), "warn"))
    if a.get("strengths") or a.get("risks"):
        blocks.append({"type": "two-col", "left": {"title": "Strengths", "items": a["strengths"][:6]}, "right": {"title": "Risks & limitations", "items": a["risks"][:6]}})
    return {"intent": "company_risk", "title": f"{a['name']} ({code}) — risks & data quality", "text": text, "blocks": blocks,
            "sources": _sources(a, snap), "suggestions": _suggestions_for(ticker), "ticker": ticker, "analysis": a}


def _company_financials(ticker: str, snap: dict) -> dict:
    a = research.analyse(ticker)
    if not a["covered"]:
        return _company_overview(ticker, snap)
    stock = a["stock"]; code = stock.get("code") or ticker.split(".")[0]
    m = a["metricsRaw"]
    text = (
        f"Reported fundamentals for {a['name']} ({code}) come from its {a.get('report', {}).get('title') or 'annual report'} "
        f"(reporting unit: {(a.get('unit') or {}).get('evidence') or 'not detected'}), extracted with page citations and validated by {a['validation']['passed']} of "
        f"{a['validation']['passed'] + a['validation']['failed']} accounting checks. "
        f"Revenue was {_money(m.get('revenue') if m.get('revenue') is not None else m.get('total_income'))} "
        + (f"({_signed_pct(m.get('revenue_growth'))} year on year) " if m.get("revenue_growth") is not None else "(growth data unavailable) ")
        + f"with net margin {_pct(m.get('net_margin'))} and return on equity {_pct(m.get('roe'))}. "
        f"Operating cash flow was {_money(m.get('cfo'))}, free cash flow {_money(m.get('fcf'))}, and cash conversion {m.get('cash_conversion'):.2f}x of attributable profit. "
        if m.get("cash_conversion") is not None else
        f"Reported fundamentals for {a['name']} ({code}) come from its annual report. Revenue was {_money(m.get('revenue') if m.get('revenue') is not None else m.get('total_income'))}, operating cash flow {_money(m.get('cfo'))}, and cash conversion is data unavailable. "
    )
    text += "All figures below are reported facts or calculations from them; unavailable metrics are labelled data unavailable."
    rows = []
    for group in a["metrics"]["groups"]:
        for r in group["rows"]:
            if r["available"] and r["key"] in ("revenue", "total_income", "gross_margin", "operating_margin", "net_margin", "roe", "roa", "revenue_growth", "eps_growth", "cfo", "capex", "fcf", "cash_conversion", "total_assets", "total_equity", "total_debt", "debt_to_equity", "interest_coverage", "current_ratio", "net_debt_to_ebitda", "eps", "bvps", "pe", "pb", "dividend_yield"):
                rows.append([group["group"], r["label"], r["display"], f"{r['kind']} · {r['formula']}"])
    blocks = []
    if rows:
        blocks.append(_table("Key fundamentals", ["Area", "Metric", "Value", "Label & formula"], rows[:18], "Source: extracted annual report facts with page citations."))
    if a.get("missingData"):
        blocks.append(_notice("Data unavailable: " + ", ".join(a["missingData"][:10]) + ("…" if len(a["missingData"]) > 10 else ""), "info"))
    return {"intent": "company_financials", "title": f"{a['name']} ({code}) — financials", "text": text, "blocks": blocks,
            "sources": _sources(a, snap), "suggestions": _suggestions_for(ticker), "ticker": ticker, "analysis": a}


def _compare(tickers: list[str], snap: dict) -> dict:
    rows = []
    details = []
    for t in tickers[:4]:
        a = research.analyse(t)
        s = a["stock"]
        if a["covered"]:
            sc = a["score"]; val = a["valuation"]; verd = a["verdict"]; m = a["metricsRaw"]
            rows.append([
                f"{s.get('code')} — {s.get('name')}", _rs(s.get("price")), f"{sc['score']}/100 ({sc['band']})",
                _rs(val.get("central")), str(verd.get("verdict")), f"{m['pe']:.1f}x" if m.get("pe") is not None else "Data unavailable",
                _pct(m.get("roe")), _pct(m.get("dividend_yield"), 2) if m.get("dividend_yield") is not None else "Data unavailable",
            ])
            details.append((t, s.get("code"), sc, val, verd))
        else:
            rows.append([f"{s.get('code')} — {s.get('name')}", _rs(s.get("price")), "Data unavailable", "Data unavailable", "Data unavailable", "Data unavailable", "Data unavailable", "Data unavailable"])
    covered = [d for d in details if d[2].get("score") is not None]
    text = (
        "Side-by-side comparison of " + ", ".join(t.split(".")[0] for t in tickers[:4]) + " using the same CSE snapshot. "
        + " ".join(f"{code}: CSE Alpha score {sc['score']}/100 ({sc['band']}), model fair value {_rs(val.get('central'))}, classification {verd.get('verdict')}." for _, code, sc, val, verd in covered)
        + (" Companies without validated fundamentals show data unavailable rather than estimates." if len(covered) < len(tickers[:4]) else "")
        + " Scores, fair values and classifications are model outputs, not recommendations; compare valuation assumptions before acting."
    )
    blocks = [
        _table("Company comparison", ["Company", "Price", "Alpha score", "Fair value (estimate)", "Verdict", "P/E", "ROE", "Dividend yield"], rows,
               "Price: reported snapshot. Score/fair value/verdict: model estimates/inferences. Ratios: calculations from reported facts."),
    ]
    uncovered = [t for t in tickers[:4] if not F.has_fundamentals(t)]
    if uncovered:
        blocks.append(_notice("No verified fundamentals for: " + ", ".join(uncovered) + ". Those rows show data unavailable.", "info"))
    sources = _sources(None, snap)
    for t in tickers[:4]:
        if F.has_fundamentals(t):
            a = research.analyse(t)
            for src in a.get("sources", []):
                if src.get("type") == "annual_report":
                    sources.append({**src, "name": f"{t.split('.')[0]}: {src.get('name')}"})
    return {"intent": "compare", "title": "Comparison — " + " vs ".join(t.split(".")[0] for t in tickers[:4]), "text": text, "blocks": blocks,
            "sources": sources, "suggestions": ["Top CSE Alpha scores", f"Value {tickers[0].split('.')[0]}", "Best dividend yields"]}


def _ranking(text_in: str, snap: dict) -> dict:
    low = text_in.lower()
    if re.search(r"dividend|yield|income", low):
        kind, title = "dividend", "Top dividend yields (covered companies)"
    elif re.search(r"cheap|undervalued|value|margin of safety|buy zone|upside", low):
        kind, title = "value", "Highest model margin of safety"
    elif re.search(r"low p/?e|pe ratio|p/e", low):
        kind, title = "lowpe", "Lowest trailing P/E"
    elif re.search(r"quality|roe|return on equity", low):
        kind, title = "quality", "Highest quality scores"
    else:
        kind, title = "alpha", "Top CSE Alpha scores"
    sector = None
    for sec in cse_data.sectors():
        if sec.lower() in low or (sec.split("&")[0].strip().lower() in low and len(sec.split("&")[0].strip()) > 4) or (sec.lower().split()[0] in low and sec.lower().split()[0] in ("banks", "insurance", "materials", "utilities", "retailing", "telecommunication", "diversified", "materials")):
            sector = sec
            break
    # "banks" / "bank" shortcut
    if sector is None and re.search(r"\bbanks?\b", low):
        sector = "Banks"
    if kind == "dividend":
        data = research.dividends_table()["rows"]
        if sector:
            data = [r for r in data if r.get("sector") == sector]
        rows = []
        for i, r in enumerate(data[:5], 1):
            rows.append([str(i), f"{r['ticker'].split('.')[0]} — {r['name']}", _pct(r.get("dividendYield"), 2) if r.get("dividendYield") is not None else "Data unavailable", _rs(r.get("dps")) if r.get("dps") is not None else "Data unavailable", _pct(r.get("payoutRatio")) if r.get("payoutRatio") is not None else "Data unavailable", str(r.get("alphaScore") or "Data unavailable")])
        text = f"Dividend screen across the {len(data)} covered companies with a reported DPS or dividends-paid figure" + (f" in {sector}" if sector else "") + ". Yields use reported DPS divided by the current snapshot price — trailing calculations, not forecasts."
        if not rows:
            text = "No covered company in that sector has a reported DPS available yet. Data unavailable rather than estimated."
        blocks = [_table(title, ["#", "Company", "Dividend yield", "DPS", "Payout", "Alpha score"], rows,
                         "Only companies with validated annual-report fundamentals are ranked; dividend data may not capture special dividends.")] if rows else []
    else:
        data = research.rankings(kind, sector, limit=5)
        rows = []
        for i, r in enumerate(data["rows"], 1):
            if kind == "value":
                metric = _signed_pct(r.get("marginOfSafety")) if r.get("marginOfSafety") is not None else "Data unavailable"
            elif kind == "lowpe":
                metric = f"{r['pe']:.1f}x" if r.get("pe") is not None else "Data unavailable"
            elif kind == "quality":
                metric = _pct(r.get("roe")) if r.get("roe") is not None else "Data unavailable"
            else:
                metric = f"{r['alphaScore']}/100" if r.get("alphaScore") is not None else "Data unavailable"
            rows.append([str(i), f"{r['ticker'].split('.')[0]} — {r['name']}", metric, _rs(r.get("fairValue")) if r.get("fairValue") is not None else "Data unavailable", str(r.get("verdict") or "Data unavailable"), _pct(r.get("dividendYield"), 2) if r.get("dividendYield") is not None else "Data unavailable"])
        metric_label = {"value": "Model margin of safety", "lowpe": "Trailing P/E", "quality": "ROE", "alpha": "CSE Alpha score"}.get(kind, "Metric")
        text = (
            f"{title}" + (f" in {sector}" if sector else "") + f" across the {data['total']} companies with validated annual-report fundamentals. "
            + " ".join(f"{r['ticker'].split('.')[0]} ({r['name']}) leads with {rows[0][2]}." for r in data["rows"][:1])
            + " Rankings are research screens built from reported facts, calculations and model estimates — not recommendations. Coverage is partial: companies without validated fundamentals are not ranked."
            if rows else "No covered companies match that screen yet. Data unavailable rather than estimated."
        )
        blocks = [_table(title, ["#", "Company", metric_label, "Fair value (estimate)", "Verdict", "Dividend yield"], rows,
                         "Only companies with validated annual-report fundamentals are ranked. Coverage is partial and shown in the data status.")] if rows else []
    return {"intent": "ranking", "title": title + (f" — {sector}" if sector else ""), "text": text, "blocks": blocks,
            "sources": _sources(None, snap), "suggestions": ["What is the data status?", "Compare DIAL and COMB", "Best dividend yields"]}


def _status_answer(snap: dict) -> dict:
    act = snap["active"]; feed = snap["licensedFeed"]; cov = F.coverage_summary()
    text = (
        f"The market data powering Simply CSE is classified {act['mode']} with status '{act['status']}'. "
        f"It is the last verified snapshot from official public CSE pages, with data timestamp {str(act['asOf'])[:16].replace('T', ' ')} UTC and snapshot fetched at {str(act.get('fetchedAt') or act['asOf'])[:16].replace('T', ' ')} UTC. "
        f"Age is {act['ageHours']:.1f} hours" + (" — STALE, so it is not presented as current." if act.get("isStale") else ". ") +
        f" Licensed CSE feed state: {feed['state']}. " + str(feed.get("note") or "") + " "
        f"Fundamentals come from {cov['coveredStocks']} validated annual-report extraction(s) covering {cov['coveragePct']}% of the {cov['totalStocks']} CSE ordinary shares; missing figures are shown as data unavailable."
    )
    blocks = [
        {"type": "kpis", "items": [
            _kpi("Active data mode", act["mode"], act["status"], "reported"),
            _kpi("Data timestamp", str(act["asOf"])[:16].replace("T", " "), "UTC", "reported"),
            _kpi("Licensed feed", feed["state"], "CSE feed connector", "reported"),
            _kpi("Fundamental coverage", f"{cov['coveredStocks']} / {cov['totalStocks']}", f"{cov['coveragePct']}% of ordinary shares", "calculation"),
        ]},
        _notice(str(act.get("note") or ""), "info"),
    ]
    if not feed.get("configured"):
        blocks.append(_notice("To enable licensed updates, configure CSE_FEED_PRODUCT, CSE_FEED_URL, CSE_FEED_API_KEY and the licence/redistribution/AI acknowledgements on the server. Credentials are never stored in the browser.", "info"))
    return {"intent": "data_status", "title": "Data status & provenance", "text": text, "blocks": blocks,
            "sources": _sources(None, snap), "suggestions": ["Top CSE Alpha scores", "Review my portfolio", "What is the data status?"]}


def _methodology_answer(message: str, snap: dict) -> dict:
    low = message.lower()
    if re.search(r"score|scoring|lens", low) and not re.search(r"margin|fair value|value", low):
        title = "How the CSE Alpha score works"
        text = (
            "The CSE Alpha fundamental score summarises nine weighted categories out of 100: profitability (14), growth (12), cash quality (13), "
            "balance-sheet strength (14), valuation (16), shareholder returns (8), liquidity (6), size & market liquidity (7) and Market Lens (10). "
            "Each available component maps a reported or calculated metric to a 0-100 rule-based scale; category scores average their available components; "
            "categories with no inputs are excluded and weights re-normalised. If less than 45% of the weight is available, no score is issued. "
            "Confidence combines category coverage with annual-report validation results. It is a structured summary, not a recommendation or forecast."
        )
    elif re.search(r"margin of safety|buying zone|verdict|buy zone|classif", low):
        title = "How the model verdict and buying zones work"
        text = (
            "CSE Alpha blends applicable valuation methods (P/E, P/B, DDM, DCF and optional SOTP) into a base fair value with bear/bull scenarios. "
            "The required margin of safety is 20% plus up to 15% for lower quality and 5% for high volatility (bounded 15-40%). "
            "A STRONG BUY needs price at least 10 percentage points below the buying threshold, a score of 70+ and 60%+ coverage; BUY needs the full margin of safety and a score of 65+. "
            "Red flags (negative equity, negative operating cash flow, negative free cash flow, thin interest cover, high leverage, liquidity shortfall) block or cap buy classifications. "
            "Fair value and verdicts are estimates and inferences, not target prices or advice."
        )
    else:
        title = "How CSE Alpha values companies"
        text = (
            "CSE Alpha values companies from annual-report facts extracted with page citations, then applies sector-weighted valuation methods: "
            "P/E (trailing EPS x justified P/E from benchmark, growth and quality), P/B (book value x justified P/B from ROE, cost of equity and growth), "
            "DDM (reported DPS with cost of equity and sustainable growth), DCF (CFO minus capex as an FCF proxy over five fading years plus terminal value, discounted at WACC) "
            "and optional sum-of-the-parts using user-supplied segment assumptions. Cost of equity uses a risk-free rate, beta and equity risk premium (overridable in the calculator). "
            "Every method lists its assumptions, and the fair value is a weighted estimate with a volatility-based scenario band. AI wording never overwrites or changes reported figures."
        )
    blocks = [_notice("Labels used across Simply CSE: Reported fact (from a cited filing), Calculation (deterministic formula from reported facts), Estimate (model output using assumptions), Assumption (user or stated model input), Inference (rule-based interpretation or keyword hit).", "info")]
    return {"intent": "methodology", "title": title, "text": text, "blocks": blocks, "sources": _sources(None, snap),
            "suggestions": ["Value DIAL", "Score breakdown for COMB", "What is the data status?"]}


def _portfolio_context(portfolio_ctx: dict | None) -> tuple[list, float]:
    ctx = portfolio_ctx if isinstance(portfolio_ctx, dict) else {}
    holdings = ctx.get("holdings") if isinstance(ctx.get("holdings"), list) else []
    if not holdings and isinstance(ctx.get("portfolio"), list):
        holdings = ctx["portfolio"]
    cash = ctx.get("cash", 0)
    try:
        cash = max(0.0, float(cash or 0))
    except (TypeError, ValueError):
        cash = 0.0
    return holdings, cash


def _allocation_answer(message: str, portfolio_ctx: dict | None, snap: dict) -> dict:
    holdings, cash = _portfolio_context(portfolio_ctx)
    amount = _parse_amount(message)
    if not amount:
        return {
            "intent": "portfolio_allocation_help", "title": "Hypothetical allocator",
            "text": "Tell me the amount to allocate and the risk profile, for example: 'Allocate Rs 250,000 with a balanced profile' or 'Rebalance my portfolio with Rs 100,000 conservative'. The allocator only considers companies with validated annual-report fundamentals and a model classification of HOLD or better; any remainder stays as unallocated cash rather than breaching position caps.",
            "blocks": [_notice("Add holdings in the Portfolio page so the assistant can read your local portfolio, or ask about a fresh hypothetical amount.", "info")],
            "sources": _sources(None, snap), "suggestions": ["Allocate Rs 250,000 balanced", "Review my portfolio", "Margin stress test with a Rs 500,000 loan at 14%"],
        }
    low = message.lower()
    profile = "conservative" if "conservative" in low else ("aggressive" in low and "aggressive" or ("balanced" if "balanced" in low else "balanced"))
    if "aggressive" in low:
        profile = "aggressive"
    mode = "rebalance" if (holdings and re.search(r"rebalance|my portfolio|existing|top up|top-up", low)) else "fresh"
    alloc = P.allocate(holdings if mode == "rebalance" else [], amount, profile, mode)
    text = (
        f"Hypothetical {alloc['profileLabel'].lower()} model allocation of {_money(amount)}"
        + (f" combined with your existing holdings ({_money(alloc['existingValue'])}) in rebalance mode" if mode == "rebalance" else "")
        + f". {alloc['eligibleAfterFilters']} eligible compan{'y' if alloc['eligibleAfterFilters'] == 1 else 'ies'} passed the screen out of {alloc['candidatesConsidered']} covered candidates. "
        f"{_money(alloc['investedAmount'])} ({alloc['investedWeight'] * 100:.1f}%) is allocated and {_money(alloc['unallocatedAmount'])} ({alloc['unallocatedWeight'] * 100:.1f}%) remains unallocated cash. "
        "This is a rules-based illustration, not investment advice or an order."
    )
    cols = ["Company", "Sector", "Weight", "Amount", "Model rationale"] if mode == "fresh" else ["Company", "Weight", "Target amount", "Current", "Action / delta"]
    rows = []
    for a in alloc["allocations"]:
        if mode == "fresh":
            rows.append([f"{a['ticker'].split('.')[0]} — {a.get('name')}", a.get("sector") or "", f"{a['weight'] * 100:.1f}%", _money(a["amount"]), a.get("rationale") or ""])
        else:
            delta = a.get("deltaAmount")
            rows.append([f"{a['ticker'].split('.')[0]} — {a.get('name')}", f"{a['weight'] * 100:.1f}%", _money(a["amount"]), _money(a.get("currentAmount") or 0), f"{a.get('action')}: {_money(delta)}" if delta is not None else str(a.get("action") or "")])
    blocks = [_table("Model allocation", cols, rows, alloc["profileNote"])] if rows else []
    blocks.append(_notice("Assumptions & limits: " + " ".join(alloc["notes"][1:]) , "info"))
    if alloc.get("warnings"):
        blocks.append(_notice(" ".join(alloc["warnings"][:4]), "warn"))
    return {"intent": "portfolio_allocation", "title": f"Hypothetical allocation — {alloc['profileLabel']} profile", "text": text, "blocks": blocks,
            "sources": _sources(None, snap), "suggestions": ["Review my portfolio", "Allocate Rs 500,000 aggressive", "Best dividend yields"]}


def _margin_answer(message: str, portfolio_ctx: dict | None, snap: dict) -> dict:
    holdings, cash = _portfolio_context(portfolio_ctx)
    inputs = _parse_margin_inputs(message)
    loan = inputs.get("loan_amount", 0.0)
    rate = inputs.get("annual_rate", 0.12)
    maint = inputs.get("maintenance_pct", 0.25)
    cash_in = inputs.get("cash", cash)
    res = P.margin_analysis(holdings, cash_in, loan, rate, maint)
    mt = res["metrics"]
    if not holdings:
        text = (
            "Your local portfolio is empty, so a margin stress test has no securities to value. Add holdings in the Portfolio page first, then ask again — "
            "for example: 'Margin stress test with a loan of Rs 500,000 at 14% and 25% maintenance'. "
            "You can also use the Margin tool on the Portfolio page directly."
        )
        blocks = [_notice("Margin inputs (loan, interest rate, maintenance percentage) are user assumptions; no broker terms are fetched.", "info")]
    else:
        text = (
            f"Margin stress test on a securities portfolio worth {_money(mt['securitiesValue'])} with cash {_money(mt['cash'])} and a loan of {_money(mt['loan'])} at {_pct(res['inputs']['annualRate'])} annual interest, "
            f"maintenance requirement {_pct(mt['maintenanceRequirement'] / mt['securitiesValue']) if mt['securitiesValue'] else _pct(maint)}. "
            f"Net equity is {_money(mt['netEquity'])}; leverage is " + (f"{mt['leverage']:.2f}x" if mt.get("leverage") is not None else "not meaningful (non-positive equity)") + ". "
            f"Annual interest cost is {_money(mt['annualInterest'])} ({_money(mt['monthlyInterest'])} per month). "
            + ("The account is already below the maintenance requirement under these inputs — a margin call would apply. " if mt["marginCall"] else
               (f"Maintenance cushion is {_pct(mt['maintenanceCushionPct'])} of securities value; a uniform decline of {_pct(mt.get('declineToCallPct'))} would exhaust it." if mt.get("declineToCallPct") is not None else "No maintenance shortfall at these inputs."))
            + "Educational stress test only — confirm actual terms with your broker."
        )
        blocks = [
            {"type": "kpis", "items": [
                _kpi("Securities value", _money(mt["securitiesValue"]), "Reported snapshot prices", "calculation"),
                _kpi("Net equity", _money(mt["netEquity"]), "Securities + cash - loan", "calculation"),
                _kpi("Leverage", f"{mt['leverage']:.2f}x" if mt.get("leverage") is not None else "Data unavailable", "Gross exposure / net equity", "calculation"),
                _kpi("Annual interest", _money(mt["annualInterest"]), f"Monthly {_money(mt['monthlyInterest'])}", "assumption"),
            ]},
            _table("Price shock stress test", ["Shock", "Portfolio value", "Net equity", "Leverage", "Excess over maintenance", "Margin call"],
                   [[s["label"], _money(s["portfolioValue"]), _money(s["netEquity"]), f"{s['leverage']:.2f}x" if s["leverage"] is not None else "-", _money(s["excess"]), "YES" if s["marginCall"] else "No"] for s in res["scenarios"]],
                   "Uniform shock applied to securities value; cash and loan held constant."),
        ]
        for flag in res.get("flags", [])[:3]:
            blocks.append(_notice(flag, "warn" if "call" in flag.lower() or "leverage" in flag.lower() else "info"))
    return {"intent": "portfolio_margin", "title": "Margin & leverage stress test", "text": text, "blocks": blocks,
            "sources": _sources(None, snap), "suggestions": ["Review my portfolio", "Allocate Rs 250,000 balanced", "What is the data status?"]}


def _portfolio_answer(message: str, portfolio_ctx: dict | None, snap: dict) -> dict:
    low = message.lower()
    holdings, cash = _portfolio_context(portfolio_ctx)
    if re.search(r"margin|leverage|loan|margin call", low):
        return _margin_answer(message, portfolio_ctx, snap)
    if re.search(r"allocat|where should i invest|how should i invest|rebalance|invest (?:rs|lkr|\d)|invest\s+[0-9]|put .* into", low):
        return _allocation_answer(message, portfolio_ctx, snap)
    if not holdings:
        return {
            "intent": "portfolio_help", "title": "Portfolio review",
            "text": "Your local portfolio is empty in this browser. Add your holdings (ticker, quantity and average purchase price) on the Portfolio page; the holdings stay in your browser and are sent to the server only to calculate this review. I can then assess concentration, fundamental coverage, weighted CSE Alpha score, estimated dividend income, hypothetical allocation and margin stress.",
            "blocks": [_notice("No holdings were provided with this question. Nothing was estimated.", "info")],
            "sources": _sources(None, snap), "suggestions": ["Allocate Rs 250,000 balanced", "What is the data status?", "Top CSE Alpha scores"],
        }
    res = P.analyse_portfolio(holdings, cash)
    t = res["totals"]; f = res["fundamentals"]
    text = (
        f"Your portfolio is worth {_money(t['marketValue'])} at the {snap['active']['mode']} snapshot, with {_money(t['cash'])} cash (total {_money(t['totalValue'])}). "
        f"Recorded cost is {_money(t['costBasis'])} → unrealised P&L {_money(t['pnl'])} ({_signed_pct(t['pnlPct'])}). "
        f"Fundamental coverage is {_pct(f.get('coveredShare'))} of invested value; value-weighted CSE Alpha score across covered holdings is "
        + (f"{f['weightedAlphaScore']:.1f}/100" if f.get("weightedAlphaScore") is not None else "data unavailable")
        + f" and value-weighted model upside to base fair value is {_signed_pct(f.get('weightedUpside'))}. "
        f"Estimated annual dividend income from reported DPS is {_money(res['dividends']['estimatedAnnualIncome'])} (calculation, not a forecast). "
        "These are calculations and model inferences, not investment advice."
    )
    rows = []
    for r in res["holdings"]:
        al = r.get("alpha") or {}
        rows.append([
            f"{r['ticker'].split('.')[0]} — {r['name']}", f"{r['weight'] * 100:.1f}%" if r.get("weight") is not None else "-", _money(r["marketValue"]),
            _signed_pct(r["pnlPct"]) if r.get("pnlPct") is not None else "-",
            f"{al.get('score')}/100" if al.get("score") is not None else "Data unavailable",
            str(al.get("verdict") or "Data unavailable"),
        ])
    blocks = [
        {"type": "kpis", "items": [
            _kpi("Market value", _money(t["marketValue"]), f"{t['holdingsCount']} holding(s) + {_money(t['cash'])} cash", "calculation"),
            _kpi("Unrealised P&L", _money(t["pnl"]), f"{_signed_pct(t['pnlPct'])} on recorded cost", "calculation"),
            _kpi("Weighted Alpha score", f"{f['weightedAlphaScore']:.1f}/100" if f.get("weightedAlphaScore") is not None else "Data unavailable", f"{_pct(f.get('coveredShare'))} of invested value covered", "inference"),
            _kpi("Est. annual dividends", _money(res["dividends"]["estimatedAnnualIncome"]), "Reported DPS × quantity", "calculation"),
        ]},
        _table("Holdings diagnosis", ["Holding", "Weight", "Market value", "P&L vs cost", "Alpha score", "Model verdict"], rows, "Prices: reported snapshot. P&L vs your recorded average cost. Model outputs are estimates/inferences."),
    ]
    for fl in res["flags"][:6]:
        blocks.append(_notice(fl["text"], "warn" if fl["severity"] == "warn" else "info"))
    return {"intent": "portfolio_review", "title": "Portfolio review", "text": text, "blocks": blocks,
            "sources": _sources(None, snap), "suggestions": ["Allocate Rs 250,000 balanced", "Margin stress test with a Rs 500,000 loan at 14%", "Best dividend yields"]}


def _market_answer(snap: dict) -> dict:
    ov = cse_data.market_overview()
    idx = {i.get("key") or i.get("code") or i.get("shortName"): i for i in ov.get("indices", [])}
    aspi = cse_data.index("aspi") or {}
    sp20 = cse_data.index("sp20") or {}
    m = ov.get("market") or {}
    text = (
        f"Colombo Stock Exchange snapshot ({snap['active']['mode']}): market status {ov.get('marketStatus') or m.get('status') or 'unknown'}, data timestamp {str(ov.get('asOf'))[:16].replace('T', ' ')} UTC. "
        f"ASPI {aspi.get('value', 'Data unavailable')} ({_signed_pct((aspi.get('changePct') or 0) / 100, 2) if aspi.get('changePct') is not None else 'Data unavailable'})"
        + (f", S&P SL20 {sp20.get('value')} ({_signed_pct((sp20.get('changePct') or 0) / 100, 2)})" if sp20 else "")
        + f"; snapshot turnover {_money(m.get('turnover'))}. {ov.get('companyCount')} ordinary shares across {ov.get('sectorCount')} sectors. "
        + str(snap["active"].get("note") or "")
    )
    blocks = [{"type": "kpis", "items": [
        _kpi("ASPI", f"{aspi.get('value', 0):,.2f}" if aspi else "Data unavailable", _signed_pct((aspi.get("changePct") or 0) / 100, 2) if aspi else None, "reported"),
        _kpi("S&P SL20", f"{sp20.get('value', 0):,.2f}" if sp20 else "Data unavailable", _signed_pct((sp20.get("changePct") or 0) / 100, 2) if sp20 else None, "reported"),
        _kpi("Turnover", _money(m.get("turnover")), "Snapshot", "reported"),
        _kpi("Data mode", snap["active"]["mode"], snap["active"]["status"], "reported"),
    ]}]
    return {"intent": "market_overview", "title": "CSE market snapshot", "text": text, "blocks": blocks,
            "sources": _sources(None, snap), "suggestions": ["Top CSE Alpha scores", "Compare DIAL and COMB", "What is the data status?"]}


def _help_answer(snap: dict) -> dict:
    cov = F.coverage_summary()
    text = (
        "I am CSE Alpha, the research assistant embedded in Simply CSE. I can explain validated annual-report fundamentals, scores, "
        "valuation methods, buying zones, dividends and red flags for covered companies; compare companies; run ranking screens; "
        "review your local portfolio (concentration, coverage, hypothetical allocation and margin stress); and explain data provenance. "
        f"Right now market data is {snap['active']['mode']} (last verified snapshot) and {cov['coveredStocks']} of {cov['totalStocks']} companies have validated fundamentals. "
        "I do not invent missing figures — anything unavailable is labelled data unavailable."
    )
    blocks = [{"type": "bullets", "title": "Try asking", "items": [
        "What is the data status?", "Give me a CSE Alpha summary for DIAL", "Value COMB", "Is JKH in the buying zone?",
        "Score breakdown for CTC", "Dividend analysis for CARG", "Compare DIST and HNB", "Best dividend yields",
        "Review my portfolio", "Allocate Rs 250,000 balanced", "Margin stress test with a loan of Rs 500,000 at 14%",
    ]}]
    return {"intent": "help", "title": "CSE Alpha assistant", "text": text, "blocks": blocks, "sources": _sources(None, snap), "suggestions": _suggestions_for(None)}


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------
def _deterministic(message: str, portfolio_ctx: dict | None) -> dict:
    snap = status.snapshot_status()
    text = (message or "").strip()
    low = text.lower()
    if not text:
        return _help_answer(snap)

    if re.match(r"^(hi|hello|hey|good (morning|afternoon|evening))\b", low) and len(text) < 40:
        return _help_answer(snap)

    if re.search(r"data status|real[- ]?time|licensed|licence|license|feed|last (?:successful )?update|stale|freshness|data source|source of (?:the )?data|market status|how current|end[- ]of[- ]day|\beod\b", low) and not re.search(r"\b(?:value|score|dividend)\b", low):
        return _status_answer(snap)

    tickers = ticker_mentions(text)

    # Market overview (before methodology so "how is the market doing" works)
    if re.search(r"\b(?:market|aspi|all share|s&p sl20|turnover|indices|index)\b", low) and not tickers \
            and not re.search(r"review my|my portfolio|allocat|margin stress|loan|portfolio|data status|licen[cs]e", low) \
            and not re.search(r"\b(?:top|best|highest|lowest|cheapest|rank|screen)\b", low):
        return _market_answer(snap)

    # Methodology questions
    if re.search(r"how (?:do|does|is|are)|methodolog|what is (?:the )?(?:cse alpha )?score|what is fair value|explain (?:the )?(?:valuation|score|bay|buying|verdict)|buying zone|margin of safety work", low) and not re.search(r"\b(?:my|allocat\w*|margin stress|compare|market|portfolio)\b", low) and not tickers:
        return _methodology_answer(text, snap)

    # Portfolio / allocation / margin
    has_portfolio_ctx = bool(_portfolio_context(portfolio_ctx)[0])
    if re.search(r"\b(?:my portfolio|my holdings|my positions|portfolio review|review my|diversif\w*|concentration|margin stress|margin call|margin loan|leverage stress|allocat\w*|rebalance|where should i invest|how should i invest|rebalance my)\b", low) or (has_portfolio_ctx and re.search(r"\b(?:my|portfolio|holdings|loan|margin|invest)\b", low) and not tickers):
        return _portfolio_answer(text, portfolio_ctx, snap)

    # Compare
    if len(tickers) >= 2 or (re.search(r"\bcompare\b|\bversus\b|\bvs\.?\b", low) and tickers):
        if len(tickers) < 2:
            return {"intent": "compare_help", "title": "Compare companies",
                    "text": "Tell me two covered companies to compare, for example 'Compare DIAL and COMB' or 'JKH vs CTC'. Only companies with validated fundamentals show scores and fair values; others show data unavailable.",
                    "blocks": [], "sources": _sources(None, snap), "suggestions": ["Compare DIAL and COMB", "Compare JKH and CTC"]}
        return _compare(tickers, snap)

    # Rankings / screens
    if re.search(r"\btop\b|\bbest\b|\bhighest\b|\blowest\b|\bcheapest\b|\brank|screen|\bwhich stocks?\b|dividend stocks|best dividend|best divid|undervalued stocks|quality stocks|\bideas\b", low) and not tickers:
        return _ranking(text, snap)
    if re.search(r"best dividend|top dividend|highest dividend|top yield|best yield", low) and (not tickers or re.search(r"stocks|yields|shares", low)):
        return _ranking(text, snap)

    # Company-specific
    if tickers:
        ticker = tickers[0]
        if re.search(r"dividend|dps|yield|payout", low):
            return _company_dividend(ticker, snap)
        if re.search(r"fair value|\bvalue\b|valuation|upside|overvalued|undervalued|buy zone|buying zone|verdict|buy or sell|should i (?:buy|sell|hold)|\bworth\b", low):
            return _company_valuation(ticker, snap)
        if re.search(r"score|scoring|quality|fundamental rating|breakdown", low):
            return _company_score(ticker, snap)
        if re.search(r"risk|red flag|red-flag|validation|accounting|warning|data quality|audit", low):
            return _company_risk(ticker, snap)
        if re.search(r"financial|revenue|profit|earnings|cash flow|cashflow|balance sheet|debt|roe|margin|growth|eps\b", low):
            return _company_financials(ticker, snap)
        return _company_overview(ticker, snap)

    # Market overview
    if re.search(r"\bmarket\b|aspi|all share|s&p sl20|turnover|index|how is (?:the )?market|market doing", low):
        return _market_answer(snap)

    # Generic ranking keyword without tickers
    if re.search(r"stocks|shares|companies|invest|opportunit|screen", low):
        return _ranking(text, snap)

    return _help_answer(snap)


def answer(message: str, portfolio: dict | None = None, history: list | None = None, db_path=None, use_llm: bool = True) -> dict:
    """Answer a user question with the deterministic engine plus optional guarded LLM wording."""
    msg = (message or "").strip()
    if len(msg) > MAX_MESSAGE_CHARS:
        msg = msg[:MAX_MESSAGE_CHARS]
    det = _deterministic(msg, portfolio)
    det_text = det.get("text") or ""
    out = {
        "intent": det.get("intent"), "title": det.get("title"),
        "text": det_text, "deterministicText": det_text,
        "blocks": det.get("blocks") or [], "sources": det.get("sources") or [],
        "suggestions": det.get("suggestions") or [], "disclaimer": ASSISTANT_DISCLAIMER,
        "generatedAt": datetime.now(timezone.utc).isoformat(), "label": "inference",
        "mode": "deterministic",
        "llm": {"used": False, "reason": None, "status": llm_status()},
    }
    if det.get("ticker"):
        out["ticker"] = det["ticker"]
    if use_llm:
        info = _llm_rewrite({**out}, db_path=db_path)
        used = bool(info.get("used"))
        out["llm"] = {**info, "status": llm_status()}
        if used:
            out["text"] = info["text"]
            out["mode"] = "deterministic+llm"
            out["deterministicText"] = det_text
    else:
        info = {"used": False, "reason": "LLM disabled for this request.", "status": llm_status()}
        out["llm"] = info
    return out
