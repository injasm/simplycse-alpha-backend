"""DB-backed end-of-day market snapshot refresh from the public CSE API.

Runs on weekdays at 14:35 and 15:05 Asia/Colombo, once on startup when the
stored snapshot trade date is older than the latest trading day, and via the
protected admin endpoint. Core endpoints (tradeSummary, marketSummery,
marketStatus) must succeed; optional extras degrade gracefully to the previous
values and are listed in the result. A successful snapshot is persisted to the
SQLite database *before* it is applied in memory, so redeploys and restarts
restore the freshest snapshot from the database instead of the baked seed.
A failed fetch/validation keeps the existing snapshot untouched and records
the attempt and error for /api/status.
"""
from __future__ import annotations

import concurrent.futures
import copy
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config, cse_data
from . import db as dbmod

SL_TZ = timezone(timedelta(hours=5, minutes=30))
API_BASE = (os.environ.get("CSE_PUBLIC_API_BASE") or "https://www.cse.lk/api/").strip()
if not API_BASE.endswith("/"):
    API_BASE += "/"
ENABLED = (os.environ.get("CSE_SNAPSHOT_REFRESH") or "1").strip().lower() not in {
    "0", "off", "false", "no",
}

SCHEDULE_SLOTS = ((14, 35), (15, 5))
SCHEDULE_LABEL = "Weekdays 14:35 and 15:05 Asia/Colombo"
SNAPSHOT_SOURCE = "Colombo Stock Exchange (cse.lk) public market data"
SNAPSHOT_SOURCE_URL = "https://www.cse.lk/"
MIN_ORDINARY_QUOTES = 100
NEW_SYMBOL_ENRICH_WORKERS = 4


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


TIMEOUT = _env_float("CSE_SNAPSHOT_TIMEOUT", 20.0, 3.0)
MAX_RESPONSE_BYTES = 6 * 1024 * 1024

BASE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.cse.lk",
    "Referer": "https://www.cse.lk/",
}

# Static sector fallback for the securities added since the baked seed was
# built, used only when the live companyProfile lookup fails or is unmapped.
NEW_SYMBOL_SECTORS = {
    "AINS": "Insurance",
    "CALF": "Diversified Financials",
    "CIT": "Diversified Financials",
    "COLO": "Retailing",
    "HUNA": "Consumer Services",
    "SMOT": "Retailing",
    "TRAN": "Consumer Services",
}


class SnapshotError(RuntimeError):
    pass


def _log(message: str) -> None:
    print(f"[snapshot-refresh] {message}", file=sys.stderr, flush=True)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _utcnow_iso() -> str:
    return _utcnow().isoformat()


def _now_sl() -> datetime:
    return datetime.now(SL_TZ)


# ---------------------------------------------------------------------------
# Embedded normalisation helpers (kept in sync with tools/build_cse_data.py;
# tools/ is not part of the Railway backend repository).
# ---------------------------------------------------------------------------

def as_float(value, default=None):
    try:
        number = float(value)
        if math.isfinite(number):
            return number
    except (TypeError, ValueError):
        pass
    return default


def as_int(value, default=0):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


ACRONYMS = {
    "PLC", "CSE", "DFCC", "LOLC", "HNB", "NDB", "SAMP", "JKH", "CTC",
    "DIAL", "CEB", "LECO", "CDB", "SDB", "MBSL", "AMW", "CIC", "AIT",
    "BOC", "NSB", "HDFC", "SMB", "CBL", "CTB", "ACT", "APL", "ACL",
    "TKYO", "CIPM", "CICRA", "SFT", "LOLC", "NPL", "PABC", "UML",
}


def title_case(name: str) -> str:
    """Display-friendly company name while keeping known acronyms and initials."""
    if not name:
        return name
    name = re.sub(r"\s+", " ", name).strip()
    small = {"of", "and", "the", "for", "in", "on", "at", "to", "a", "an", "by"}
    formatted = name.title()
    parts = re.split(r"(\s+)", formatted)
    seen_word = False
    output = []
    for part in parts:
        if not part or part.isspace():
            output.append(part)
            continue
        core = part.strip("(),.&")
        if core and core.upper() in ACRONYMS:
            part = part.replace(core, core.upper())
        elif core and core.lower() in small and seen_word:
            part = part.replace(core, core.lower())
        seen_word = True
        output.append(part)
    return "".join(output)


def pct_change(series: list[float], sessions: int) -> float | None:
    if len(series) < 2:
        return None
    index = max(0, len(series) - 1 - sessions)
    base = series[index]
    if not base:
        return None
    return (series[-1] / base - 1.0) * 100.0


def percentile_rank(values: list[float], value: float) -> int:
    if not values:
        return 0
    below = sum(1 for item in values if item <= value)
    return max(0, min(100, round(below / len(values) * 100)))


def iso_from_ms(value) -> str | None:
    number = as_float(value)
    if not number:
        return None
    try:
        return datetime.fromtimestamp(number / 1000.0, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


CDN_BASE = "https://cdn.cse.lk/"


def cse_url(path: str | None) -> str | None:
    """Resolve a CSE media path to the public CDN that cse.lk itself uses."""
    if not path:
        return None
    path = path.strip().lstrip("/")
    if path.startswith("http"):
        return path.replace("http://", "https://")
    if path.startswith("cmt/") or path.startswith("cms-internal/"):
        return CDN_BASE + path
    if path.startswith("upload_logo/") or path.startswith("upload_"):
        return CDN_BASE + "cmt/" + path
    return CDN_BASE + path


SECTOR_ALIASES = {
    "banks finance & insurance": "Banks",
    "consumer finance": "Diversified Financials",
    "diversified financial": "Diversified Financials",
    "diversified financial services": "Diversified Financials",
    "investment banking & brokerage": "Diversified Financials",
    "multi-line insurance": "Insurance",
    "property & casualty insurance": "Insurance",
    "power and energy": "Utilities",
    "independent power producers & energy traders": "Utilities",
    "food beverage & tobacco": "Food, Beverage & Tobacco",
    "food & staples retailing": "Food & Staples Retailing",
    "healthcare equipment & services": "Health Care Equipment & Services",
    "application software": "Software & Services",
    "software & services": "Software & Services",
    "real estate development": "Real Estate Management & Development",
    "real estate": "Real Estate Management & Development",
    "real estate management&development": "Real Estate Management & Development",
    "industrials": "Transportation",
    "services": "Transportation",
    "trading": "Food, Beverage & Tobacco",
    "telecommunications services": "Telecommunication Services",
}

SECTOR_CANON = {
    "energy": "Energy",
    "materials": "Materials",
    "capital goods": "Capital Goods",
    "commercial & professional services": "Commercial & Professional Services",
    "transportation": "Transportation",
    "automobiles & components": "Automobiles & Components",
    "consumer durables & apparel": "Consumer Durables & Apparel",
    "consumer services": "Consumer Services",
    "retailing": "Retailing",
    "food & staples retailing": "Food & Staples Retailing",
    "food, beverage & tobacco": "Food, Beverage & Tobacco",
    "household & personal products": "Household & Personal Products",
    "health care equipment & services": "Health Care Equipment & Services",
    "banks": "Banks",
    "diversified financials": "Diversified Financials",
    "insurance": "Insurance",
    "software & services": "Software & Services",
    "telecommunication services": "Telecommunication Services",
    "utilities": "Utilities",
    "real estate management & development": "Real Estate Management & Development",
}


def normalise_sector(raw: str | None) -> str:
    if not raw:
        return "Unclassified"
    text = re.sub(r"\s+", " ", raw).strip().strip(".-– ").strip()
    text = re.sub(r"^[-–]?\s*\d{3,}\s*[-–]\s*", "", text)
    text = re.sub(r"\s*\(\d+\)\s*$", "", text)
    text = re.sub(r"^(?:-|\d{3,}\s*-)\s*", "", text).strip()
    key = text.lower()
    if key in SECTOR_ALIASES:
        return SECTOR_ALIASES[key]
    if key in SECTOR_CANON:
        return SECTOR_CANON[key]
    return " ".join(word[:1].upper() + word[1:] for word in text.split()) or "Unclassified"


def compact_money(value: float) -> str:
    if not value:
        return "—"
    if value >= 1e12:
        return "Rs " + f"{value / 1e12:.2f}T"
    if value >= 1e9:
        return "Rs " + f"{value / 1e9:.2f}B"
    if value >= 1e6:
        return "Rs " + f"{value / 1e6:.2f}M"
    if value >= 1e3:
        return "Rs " + f"{value / 1e3:.1f}K"
    return "Rs " + f"{value:.0f}"


def compact_count(value: float) -> str:
    if not value:
        return "0"
    if value >= 1e9:
        return f"{value / 1e9:.2f}B"
    if value >= 1e6:
        return f"{value / 1e6:.2f}M"
    if value >= 1e3:
        return f"{value / 1e3:.1f}K"
    return f"{value:.0f}"


def assign_lenses(records: list[dict]) -> None:
    axes = [
        ("week", "w1"),
        ("month", "m1"),
        ("quarter", "m3"),
        ("year", "y1"),
    ]
    values: dict[str, list[float]] = {key: [] for key, _ in axes}
    ranges = [r["rangePos"] for r in records if r.get("rangePos") is not None]
    turnovers = [r.get("todayTurnover") or 0.0 for r in records if (r.get("todayTurnover") or 0) > 0]

    for record in records:
        for key, field in axes:
            value = record["returns"].get(field)
            if value is not None:
                values[key].append(value)

    for record in records:
        scores = {}
        for key, field in axes:
            value = record["returns"].get(field)
            scores[key] = percentile_rank(values[key], value) if value is not None else 0
        scores["range"] = (
            percentile_rank(ranges, record["rangePos"])
            if record.get("rangePos") is not None else 0
        )
        turnover = record.get("todayTurnover") or 0.0
        scores["activity"] = percentile_rank(turnovers, turnover) if turnover > 0 else 0
        available = [v for v in scores.values() if v > 0]
        record["lens"] = scores
        record["overall"] = round(sum(available) / len(available)) if available else 0


LENS_META = {
    "title": "CSE Lens",
    "subtitle": "Price and activity, computed from CSE market data",
    "labels": {
        "week": "1 week",
        "month": "1 month",
        "quarter": "3 months",
        "year": "1 year",
        "range": "52-week range",
        "activity": "Activity",
    },
    "descriptions": {
        "week": "Percentile of this security's 1-week price return across the CSE universe.",
        "month": "Percentile of this security's 1-month price return across the CSE universe.",
        "quarter": "Percentile of this security's 3-month price return across the CSE universe.",
        "year": "Percentile of this security's 1-year price return across the CSE universe.",
        "range": "Percentile of this security's 52-week range position (last price between its official 52-week low and high) across the CSE universe.",
        "activity": "Percentile of today's turnover across the CSE universe.",
    },
    "colors": {
        "week": "#0E6D5E",
        "month": "#3F78D8",
        "quarter": "#D99A26",
        "year": "#7C65C6",
        "range": "#D95F4C",
        "activity": "#168C7D",
    },
    "disclaimer": (
        "The CSE Lens is a transparent momentum and activity summary derived from "
        "official CSE price and turnover data. It is not a valuation, a fundamental "
        "rating or investment advice."
    ),
}


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _multipart(fields: dict[str, str]) -> tuple[bytes, str]:
    boundary = "----SimplyCSE" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def _request(endpoint: str, data: dict | None = None, method: str = "form"):
    data = data or {}
    headers = dict(BASE_HEADERS)
    url = API_BASE + endpoint
    if method == "get":
        if data:
            url += "?" + urllib.parse.urlencode(data)
        return urllib.request.Request(url, headers=headers, method="GET")
    if method == "multipart":
        body, content_type = _multipart(data)
        headers["Content-Type"] = content_type
        return urllib.request.Request(url, data=body, headers=headers, method="POST")
    headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
    return urllib.request.Request(
        url, data=urllib.parse.urlencode(data).encode("utf-8"), headers=headers, method="POST"
    )


def _fetch_json(endpoint: str, data: dict | None = None, *, method: str = "form",
                retries: int = 2, timeout: float | None = None):
    """Fetch one CSE API endpoint with a timeout and a single retry."""
    last_error: str = "unknown error"
    for attempt in range(max(1, retries)):
        try:
            req = _request(endpoint, data, method)
            with urllib.request.urlopen(req, timeout=timeout or TIMEOUT) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise SnapshotError(f"HTTP {status}")
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise SnapshotError("response too large")
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as exc:
                raise SnapshotError("invalid JSON") from exc
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
        except SnapshotError as exc:
            last_error = str(exc)[:180]
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"connection failed ({str(exc)[:140]})"
        if attempt + 1 < retries:
            time.sleep(0.6 * (attempt + 1))
    raise SnapshotError(f"{endpoint}: {last_error}")


def _optional(name: str, errors: list[str], fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - optional extras never fail the refresh
        errors.append(f"{name}: {str(exc)[:180]}")
        return None


# ---------------------------------------------------------------------------
# Record construction
# ---------------------------------------------------------------------------

def _base_record(quote: dict) -> dict:
    symbol = quote["symbol"]
    return {
        "ticker": symbol,
        "code": symbol.split(".")[0],
        "market": symbol.split(".")[-1] if "." in symbol else "",
        "name": title_case(quote.get("name") or symbol),
        "legalName": (quote.get("name") or symbol).strip(),
        "price": as_float(quote.get("price"), 0.0),
        "change": as_float(quote.get("change"), 0.0),
        "changePct": as_float(quote.get("percentageChange"), 0.0),
        "previousClose": as_float(quote.get("previousClose"), 0.0),
        "open": as_float(quote.get("open"), 0.0),
        "high": as_float(quote.get("high"), 0.0),
        "low": as_float(quote.get("low"), 0.0),
        "closingPrice": as_float(quote.get("closingPrice"), 0.0),
        "volume": as_int(quote.get("sharevolume")),
        "trades": as_int(quote.get("tradevolume")),
        "turnover": as_float(quote.get("turnover"), 0.0),
        "marketCap": as_float(quote.get("marketCap"), 0.0),
        "marketCapPct": as_float(quote.get("marketCapPercentage"), 0.0),
        "lastTradedTime": as_int(quote.get("lastTradedTime")),
        "issueDate": quote.get("issueDate"),
        "sector": "Unclassified",
        "board": None,
        "website": None,
        "summary": None,
        "contact": {},
        "logo": cse_url(quote.get("logoUrl")),
        "sharesIssued": None,
        "parValue": None,
        "isin": None,
        "betaASPI": None,
        "betaSPSL": None,
        "high52": None,
        "low52": None,
        "highAll": None,
        "lowAll": None,
        "highYTD": None,
        "lowYTD": None,
        "highWeek": None,
        "lowWeek": None,
        "reports": [],
        "announcements": [],
        "history": [],
        "errors": [],
        "established": None,
        "directors": [],
        "companyId": None,
    }


RICH_FIELDS = (
    "sector", "board", "website", "summary", "contact", "established",
    "directors", "logo", "sharesIssued", "parValue", "isin", "betaASPI",
    "betaSPSL", "high52", "low52", "highAll", "lowAll", "highYTD", "lowYTD",
    "highWeek", "lowWeek", "reports", "announcements", "history", "errors",
    "companyId",
)


def _merge_existing(old: dict, quote: dict) -> dict:
    """Fresh quote fields + preserved rich fields/history from the last snapshot."""
    record = _base_record(quote)
    for key in RICH_FIELDS:
        value = old.get(key)
        if value in (None, "", [], {}):
            continue
        record[key] = copy.deepcopy(value)
    if not record.get("legalName"):
        record["legalName"] = old.get("legalName") or record["name"]
    if not record.get("name"):
        record["name"] = old.get("name") or title_case(record["legalName"])
    if not record.get("issueDate") and old.get("issueDate"):
        record["issueDate"] = old.get("issueDate")
    return record


def _enrich_new_record(record: dict) -> None:
    """Best-effort profile/info/history enrichment for a newly listed symbol."""
    symbol = record["ticker"]
    old_errors = list(record.get("errors") or [])

    try:
        profile = _fetch_json("companyProfile", {"symbol": symbol}, method="multipart")
        company = (profile.get("reqComSumInfo") or [{}])[0] if isinstance(profile, dict) else {}
        record["sector"] = normalise_sector(company.get("sector"))
        record["board"] = company.get("boardType")
        record["website"] = company.get("web")
        record["established"] = company.get("established")
        record["contact"] = {
            "phone": company.get("tel1"),
            "fax": company.get("fax"),
            "email": company.get("email1"),
            "address": company.get("registerOffice"),
            "secretaries": company.get("secretaries"),
            "auditors": company.get("auditors"),
        }
        summaries = profile.get("infoCompanyBusinessSummary") or []
        record["summary"] = " ".join(
            item.get("body", "").strip() for item in summaries if item.get("body")
        ) or None
        director_role = re.compile(r"^(.*?)\s*\((.*?)\)\s*$")
        directors = []
        for director in (profile.get("infoCompanyDirector") or [])[:12]:
            first = " ".join((director.get("firstName") or "").split())
            last = " ".join((director.get("lastName") or "").split())
            role = ""
            match = director_role.match(first)
            if match:
                first = match.group(1).strip()
                role = " ".join(match.group(2).split())
            name = " ".join(part for part in (first, last) if part)
            if name:
                directors.append({"name": name, "role": role or None})
        record["directors"] = directors
        logo = profile.get("reqLogo") or {}
        if logo.get("path"):
            record["logo"] = cse_url(logo["path"])
    except Exception as exc:  # noqa: BLE001
        old_errors.append("profile: " + str(exc)[:120])

    try:
        info = _fetch_json("companyInfoSummery", {"symbol": symbol}, method="multipart")
        meta = info.get("reqSymbolInfo") or {} if isinstance(info, dict) else {}
        beta = info.get("reqSymbolBetaInfo") or {} if isinstance(info, dict) else {}
        record["companyId"] = as_int(meta.get("id")) or None
        record["legalName"] = (meta.get("name") or record["legalName"]).strip()
        record["name"] = title_case(record["legalName"])
        record["sharesIssued"] = as_int(meta.get("quantityIssued")) or None
        record["parValue"] = as_float(meta.get("parValue"))
        record["isin"] = meta.get("isin")
        record["betaASPI"] = as_float(beta.get("triASIBetaValue"))
        record["betaSPSL"] = as_float(beta.get("betaValueSPSL"))
        record["high52"] = as_float(meta.get("p12HiPrice"))
        record["low52"] = as_float(meta.get("p12LowPrice"))
        record["highAll"] = as_float(meta.get("allHiPrice"))
        record["lowAll"] = as_float(meta.get("allLowPrice"))
        record["highYTD"] = as_float(meta.get("ytdHiPrice"))
        record["lowYTD"] = as_float(meta.get("ytdLowPrice"))
        record["highWeek"] = as_float(meta.get("wtdHiPrice"))
        record["lowWeek"] = as_float(meta.get("wtdLowPrice"))
        record["issueDate"] = meta.get("issueDate") or record.get("issueDate")
        if (record.get("marketCap") or 0) <= 0:
            record["marketCap"] = as_float(meta.get("marketCap"), 0.0)
        if (record.get("price") or 0) <= 0:
            record["price"] = as_float(meta.get("lastTradedPrice"), 0.0)
    except Exception as exc:  # noqa: BLE001
        old_errors.append("info: " + str(exc)[:120])

    if record.get("sector") in (None, "", "Unclassified"):
        record["sector"] = NEW_SYMBOL_SECTORS.get(record.get("code") or "", "Unclassified")

    if record.get("companyId"):
        try:
            chart = _fetch_json(
                "companyChartDataByStock",
                {"stockId": str(record["companyId"]), "period": "5"},
                method="form",
            )
            points = []
            for row in (chart.get("chartData") or []) if isinstance(chart, dict) else []:
                timestamp = as_int(row.get("t"))
                close = as_float(row.get("p"))
                if timestamp and close and close > 0:
                    points.append([timestamp, round(close, 4), as_int(row.get("s"))])
            points.sort(key=lambda item: item[0])
            deduped: dict[int, list] = {}
            for point in points:
                day = datetime.fromtimestamp(point[0] / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
                deduped[day] = point
            record["history"] = [deduped[key] for key in sorted(deduped)]
        except Exception as exc:  # noqa: BLE001
            old_errors.append("history: " + str(exc)[:120])
    else:
        old_errors.append("history: missing company id")

    record["errors"] = old_errors


def _finalise(record: dict, today_turnovers: dict[str, float]) -> None:
    """Derived metrics from the refreshed quote and (preserved) price history.

    Repeated same-day refreshes replace the current trade-day point instead of
    duplicating or skipping it.
    """
    history = record.get("history") or []
    price = record.get("price") or 0.0

    if price > 0 and record.get("lastTradedTime"):
        quote_ts = as_int(record.get("lastTradedTime"))
        quote_day = datetime.fromtimestamp(quote_ts / 1000, tz=timezone.utc).date()
        point = [quote_ts, round(price, 4), record.get("volume") or 0]
        if history:
            try:
                last_day = datetime.fromtimestamp(history[-1][0] / 1000, tz=timezone.utc).date()
            except (TypeError, ValueError, IndexError, OSError, OverflowError):
                last_day = None
            if last_day == quote_day:
                history[-1] = point
            elif last_day is None or last_day < quote_day:
                history.append(point)
            # A history ending after the quote day is left untouched.
        else:
            history.append(point)
        record["history"] = history

    if not price and history:
        price = history[-1][1]
        record["price"] = price

    closes = [point[1] for point in history if isinstance(point, (list, tuple)) and len(point) > 1]
    record["returns"] = {
        "w1": pct_change(closes, 5),
        "m1": pct_change(closes, 21),
        "m3": pct_change(closes, 63),
        "m6": pct_change(closes, 126),
        "y1": pct_change(closes, len(closes) - 1) if len(closes) > 2 else None,
    }

    high52 = record.get("high52")
    low52 = record.get("low52")
    if price and high52 and price > high52:
        high52 = price
    if price and low52 and price < low52:
        low52 = price
    if not high52 or not low52:
        year = closes[-min(len(closes), 244):]
        if year:
            high52 = max(year) if not high52 else high52
            low52 = min(year) if not low52 else low52
    record["high52"] = high52
    record["low52"] = low52
    if price and high52 and low52 and high52 > low52:
        record["rangePos"] = max(0.0, min(100.0, (price - low52) / (high52 - low52) * 100.0))
    else:
        record["rangePos"] = None

    daily_returns = []
    for previous, current in zip(closes, closes[1:]):
        if previous > 0 and current > 0:
            daily_returns.append(math.log(current / previous))
    if len(daily_returns) > 20:
        record["volatility"] = statistics.stdev(daily_returns) * math.sqrt(252) * 100.0
    else:
        record["volatility"] = None

    record["sparkline"] = [round(value, 2) for value in closes[-60:]]
    record["marketCapText"] = compact_money(record.get("marketCap") or 0)
    record["volumeText"] = compact_count(record.get("volume") or 0)
    record["turnoverText"] = compact_money(record.get("turnover") or 0)
    record["dayRange"] = [record.get("low"), record.get("high")]
    record["todayTurnover"] = today_turnovers.get(record["ticker"], record.get("turnover") or 0.0)


# ---------------------------------------------------------------------------
# Payload assembly
# ---------------------------------------------------------------------------

def _index_item(key: str, short: str, name: str, payload, existing_index) -> dict:
    if isinstance(payload, dict) and as_float(payload.get("value")) is not None:
        return {
            "key": key,
            "short": short,
            "name": name,
            "value": as_float(payload.get("value"), 0.0),
            "change": as_float(payload.get("change"), 0.0),
            "changePct": as_float(payload.get("percentage"), 0.0),
            "high": as_float(payload.get("highValue")),
            "low": as_float(payload.get("lowValue")),
            "timestamp": iso_from_ms(payload.get("timestamp")),
        }
    base = existing_index if isinstance(existing_index, dict) else {}
    return {
        "key": base.get("key") or key,
        "short": base.get("short") or short,
        "name": base.get("name") or name,
        "value": as_float(base.get("value"), 0.0),
        "change": as_float(base.get("change"), 0.0),
        "changePct": as_float(base.get("changePct"), 0.0),
        "high": as_float(base.get("high")),
        "low": as_float(base.get("low")),
        "timestamp": base.get("timestamp"),
    }


def _build_sector_indices(all_sectors, fallback: list[dict]) -> list[dict]:
    if not isinstance(all_sectors, list):
        return copy.deepcopy(fallback or [])
    market_index_names = {"s&p sl20", "all share price index"}
    cleaned = []
    for item in all_sectors:
        if not isinstance(item, dict):
            continue
        raw_name = (item.get("name") or "").strip()
        if not raw_name or raw_name.lower() in market_index_names:
            continue
        cleaned.append({
            "name": normalise_sector(raw_name),
            "indexName": item.get("indexName"),
            "value": as_float(item.get("indexValue")),
            "change": as_float(item.get("change")),
            "changePct": as_float(item.get("percentage")),
            "turnover": as_float(item.get("sectorTurnoverToday")),
            "volume": as_int(item.get("sectorVolumeToday")),
        })
    cleaned.sort(key=lambda entry: entry.get("changePct") or 0, reverse=True)
    return cleaned


def _build_announcements(approved, fallback: list[dict]) -> list[dict]:
    if approved is None:
        return copy.deepcopy(fallback or [])
    items = approved.get("approvedAnnouncements") if isinstance(approved, dict) else approved
    if not isinstance(items, list):
        return copy.deepcopy(fallback or [])
    announcements = []
    for item in items[:12]:
        if not isinstance(item, dict):
            continue
        announcements.append({
            "company": title_case(item.get("company") or ""),
            "category": (item.get("announcementCategory") or "Announcement").strip(),
            "date": item.get("dateOfAnnouncement"),
            "url": "https://www.cse.lk/announcements",
        })
    return announcements


def _build_news(news, fallback: list[dict]) -> list[dict]:
    if news is None:
        return copy.deepcopy(fallback or [])
    entries = news.get("BN") if isinstance(news, dict) else None
    if not isinstance(entries, list):
        return copy.deepcopy(fallback or [])
    top_news = []
    for item in entries[:6]:
        if not isinstance(item, dict):
            continue
        localized = ((item.get("localization") or {}).get("en") or {}) if isinstance(item.get("localization"), dict) else {}
        top_news.append({
            "title": (item.get("title") or "").strip(),
            "summary": (item.get("shortDescription") or "").strip(),
            "source": item.get("source"),
            "date": (item.get("publishedDate") or "")[:10],
            "image": cse_url(item.get("image1")),
            "url": cse_url(localized.get("pdf")) or "https://www.cse.lk/",
        })
    return top_news


def _parse_daily(daily_raw) -> dict:
    daily = {}
    if isinstance(daily_raw, list) and daily_raw:
        first = daily_raw[0]
        if isinstance(first, list) and first:
            daily = first[0] if isinstance(first[0], dict) else {}
        elif isinstance(first, dict):
            daily = first
    return daily if isinstance(daily, dict) else {}


def _mover_item(record: dict) -> dict:
    return {
        "ticker": record["ticker"],
        "name": record["name"],
        "sector": record.get("sector"),
        "price": record["price"],
        "changePct": round(as_float(record.get("changePct"), 0.0) or 0.0, 2),
        "turnover": record.get("turnover") or 0,
        "volume": record.get("volume") or 0,
    }


def _assemble_payload(*, existing: dict, trade_rows: list[dict], summary: dict,
                      status_payload: dict, extras: dict, errors: list[str],
                      as_of: str, trade_date: str, as_of_ms: float) -> tuple[dict, list[str]]:
    existing_by_ticker = {
        stock["ticker"]: stock for stock in existing.get("stocks", [])
        if isinstance(stock, dict) and stock.get("ticker")
    }
    deduped_quotes: dict[str, dict] = {}
    for row in trade_rows:
        if not isinstance(row, dict):
            continue
        symbol = str(row.get("symbol") or "").strip()
        if not symbol.endswith(".N0000"):
            continue
        if (as_float(row.get("price")) or 0) <= 0:
            continue
        deduped_quotes[symbol] = row

    quotes = [deduped_quotes[sym] for sym in sorted(deduped_quotes)]
    if len(quotes) < MIN_ORDINARY_QUOTES:
        raise SnapshotError(
            f"tradeSummary: only {len(quotes)} ordinary securities with a last price "
            f"(expected at least {MIN_ORDINARY_QUOTES})"
        )

    records: list[dict] = []
    new_records: list[dict] = []
    for quote in quotes:
        symbol = quote["symbol"]
        old = existing_by_ticker.get(symbol)
        if old:
            records.append(_merge_existing(old, quote))
        else:
            record = _base_record(quote)
            records.append(record)
            new_records.append(record)

    if new_records:
        with concurrent.futures.ThreadPoolExecutor(max_workers=NEW_SYMBOL_ENRICH_WORKERS) as pool:
            list(pool.map(_enrich_new_record, new_records))

    records.sort(key=lambda item: item["ticker"])
    turnovers = {r["ticker"]: r.get("turnover") or 0.0 for r in records}
    for record in records:
        _finalise(record, turnovers)
    assign_lenses(records)

    advancers = sum(1 for r in records if (r.get("changePct") or 0) > 0)
    decliners = sum(1 for r in records if (r.get("changePct") or 0) < 0)
    unchanged = len(records) - advancers - decliners
    total_market_cap = sum(r.get("marketCap") or 0 for r in records)

    sectors = sorted({record["sector"] for record in records if record.get("sector")})
    sector_rows = []
    for sector in sectors:
        members = [r for r in records if r.get("sector") == sector]
        if not members:
            continue
        cap = sum(m.get("marketCap") or 0 for m in members)
        weighted = (
            sum((m.get("changePct") or 0) * (m.get("marketCap") or 0) for m in members) / cap
            if cap > 0 else 0.0
        )
        sector_rows.append({
            "name": sector,
            "count": len(members),
            "marketCap": cap,
            "marketCapText": compact_money(cap),
            "changePct": round(weighted, 2),
            "advancers": sum(1 for m in members if (m.get("changePct") or 0) > 0),
            "decliners": sum(1 for m in members if (m.get("changePct") or 0) < 0),
            "yearReturn": round(
                statistics.mean([m["returns"]["y1"] for m in members if m["returns"].get("y1") is not None])
                if any(m["returns"].get("y1") is not None for m in members) else 0.0,
                2,
            ),
        })
    sector_rows.sort(key=lambda row: row["changePct"], reverse=True)

    gainers = sorted(
        [r for r in records if (r.get("changePct") or 0) > 0],
        key=lambda r: (-(r.get("changePct") or 0), r["ticker"]),
    )[:8]
    losers = sorted(
        [r for r in records if (r.get("changePct") or 0) < 0],
        key=lambda r: ((r.get("changePct") or 0), r["ticker"]),
    )[:8]
    active = sorted(
        records,
        key=lambda r: (-(r.get("trades") or 0), -(r.get("turnover") or 0), r["ticker"]),
    )[:8]

    existing_indices = {
        item.get("key"): item for item in existing.get("indices", []) if isinstance(item, dict)
    }
    indices = [
        _index_item("aspi", "ASPI", "All Share Price Index", extras.get("aspi"), existing_indices.get("aspi")),
        _index_item("sp20", "S&P SL20", "S&P Sri Lanka 20", extras.get("snp"), existing_indices.get("sp20")),
    ]

    old_market = existing.get("market") if isinstance(existing.get("market"), dict) else {}
    daily = _parse_daily(extras.get("daily"))
    prev_turnover = as_float(daily.get("marketTurnover"))
    if prev_turnover is None:
        prev_turnover = as_float(old_market.get("previousTurnover"), 0.0)
    prev_trades = as_int(daily.get("marketTrades"), 0) if daily.get("marketTrades") is not None else as_int(old_market.get("previousTrades"), 0)
    prev_volume = as_float(daily.get("volumeOfTurnOverNumber"))
    if prev_volume is None:
        prev_volume = as_float(old_market.get("previousVolume"), 0.0)

    raw_status = str(status_payload.get("status") or "").strip()
    market = {
        "status": raw_status,
        "turnover": as_float(summary.get("tradeVolume"), 0.0),
        "volume": as_float(summary.get("shareVolume"), 0.0),
        "trades": as_int(summary.get("trades")),
        "tradeDate": as_of,
        "previousTurnover": prev_turnover,
        "previousTrades": prev_trades,
        "previousVolume": prev_volume,
        "marketCap": total_market_cap,
        "marketCapText": compact_money(total_market_cap),
        "advancers": advancers,
        "decliners": decliners,
        "unchanged": unchanged,
    }

    fetched_at = _utcnow_iso()
    payload = {
        "source": SNAPSHOT_SOURCE,
        "sourceUrl": SNAPSHOT_SOURCE_URL,
        "asOf": as_of,
        "fetchedAt": fetched_at,
        "marketStatus": raw_status,
        "indices": indices,
        "market": market,
        "sectors": sector_rows,
        "sectorIndices": _build_sector_indices(extras.get("allSectors"), existing.get("sectorIndices") or []),
        "movers": {
            "gainers": [_mover_item(r) for r in gainers],
            "losers": [_mover_item(r) for r in losers],
            "active": [_mover_item(r) for r in active],
        },
        "stocks": records,
        "lens": copy.deepcopy(existing.get("lens") or LENS_META),
        "announcements": _build_announcements(extras.get("approved"), existing.get("announcements") or []),
        "news": _build_news(extras.get("news"), existing.get("news") or []),
        "lensMeta": copy.deepcopy(existing.get("lensMeta") or {
            "strong": "Strong momentum",
            "mixed": "Mixed momentum",
            "soft": "Soft momentum",
        }),
        "companyCount": len(records),
        "defaultWatchlist": copy.deepcopy(existing.get("defaultWatchlist") or []),
        "portfolioHoldings": copy.deepcopy(existing.get("portfolioHoldings") or []),
        "alerts": copy.deepcopy(existing.get("alerts") or []),
        "snapshotAsOf": as_of,
        "snapshotFetchedAt": fetched_at,
        "snapshotMarketStatus": raw_status,
        "snapshotTradeDate": trade_date,
    }
    return payload, [r["ticker"] for r in new_records]


# ---------------------------------------------------------------------------
# Refresh state (persisted in the meta table for restarts and /api/status)
# ---------------------------------------------------------------------------

META_ATTEMPT = "snapshot_refresh_last_attempt_at"
META_ATTEMPT_OK = "snapshot_refresh_last_attempt_succeeded"
META_ERROR = "snapshot_refresh_last_error"
META_SUCCESS_AT = "snapshot_refresh_last_success_at"
META_SUCCESS_AS_OF = "snapshot_refresh_last_success_as_of"
META_SUCCESS_TRADE_DATE = "snapshot_refresh_last_success_trade_date"
META_SUCCESS_COUNT = "snapshot_refresh_success_count"
META_DURATION_MS = "snapshot_refresh_last_duration_ms"
META_LAST_RESULT = "snapshot_refresh_last_result_json"

_lock = threading.Lock()
_refresh_lock = threading.Lock()
_state = {
    "lastAttemptAt": None,
    "lastAttemptSucceeded": False,
    "lastError": None,
    "lastSuccessAt": None,
    "successfulRefreshes": 0,
    "lastDurationMs": None,
    "lastTradeDate": None,
    "lastAsOf": None,
    "lastResult": None,
}
_state_loaded = False
_thread: threading.Thread | None = None
_stop = threading.Event()


def _ensure_state_loaded() -> None:
    global _state_loaded
    with _lock:
        if _state_loaded:
            return
    loaded: dict = {}
    try:
        if Path(config.DB_PATH).exists():
            with dbmod.db() as conn:
                def meta(key):
                    return dbmod.get_meta(conn, key)

                success_count = as_int(meta(META_SUCCESS_COUNT), 0)
                duration = meta(META_DURATION_MS)
                result_raw = meta(META_LAST_RESULT)
                last_result = None
                if result_raw:
                    try:
                        last_result = json.loads(result_raw)
                    except ValueError:
                        last_result = None
                loaded = {
                    "lastAttemptAt": meta(META_ATTEMPT) or None,
                    "lastAttemptSucceeded": str(meta(META_ATTEMPT_OK) or "").strip().lower() in {"1", "true", "yes"},
                    "lastError": meta(META_ERROR) or None,
                    "lastSuccessAt": meta(META_SUCCESS_AT) or None,
                    "successfulRefreshes": success_count,
                    "lastDurationMs": as_int(duration) if duration not in (None, "") else None,
                    "lastTradeDate": meta(META_SUCCESS_TRADE_DATE) or None,
                    "lastAsOf": meta(META_SUCCESS_AS_OF) or None,
                    "lastResult": last_result,
                }
    except Exception as exc:  # noqa: BLE001 - status must never fail because of meta
        _log(f"state load skipped: {exc}")
        loaded = {}
    with _lock:
        if not _state_loaded:
            if loaded.get("lastAttemptAt") or loaded.get("lastSuccessAt"):
                for key, value in loaded.items():
                    if key in _state:
                        _state[key] = value
            _state_loaded = True


def _persist_state(*, success: bool, result: dict | None = None) -> None:
    """Write attempt/error/success metadata; never raises into the refresh path."""
    try:
        with _lock:
            snapshot = dict(_state)
        values = {
            META_ATTEMPT: snapshot.get("lastAttemptAt") or "",
            META_ATTEMPT_OK: "1" if (success and snapshot.get("lastAttemptSucceeded")) else "0",
            META_ERROR: snapshot.get("lastError") or "",
            META_DURATION_MS: str(snapshot.get("lastDurationMs") or 0),
        }
        if success:
            values.update({
                META_SUCCESS_AT: snapshot.get("lastSuccessAt") or "",
                META_SUCCESS_AS_OF: snapshot.get("lastAsOf") or "",
                META_SUCCESS_TRADE_DATE: snapshot.get("lastTradeDate") or "",
                META_SUCCESS_COUNT: str(snapshot.get("successfulRefreshes") or 0),
                META_LAST_RESULT: json.dumps(snapshot.get("lastResult") or {}, ensure_ascii=False, separators=(",", ":")),
            })
        with dbmod.db() as conn:
            for key, value in values.items():
                dbmod.set_meta(conn, key, value)
    except Exception as exc:  # noqa: BLE001
        _log(f"could not persist refresh state: {exc}")


def _stored_snapshot_trade_date(universe: dict) -> str | None:
    day = universe.get("snapshotTradeDate")
    if day:
        return str(day)[:10]
    return cse_data.trade_date_from_iso(universe.get("snapshotAsOf") or universe.get("asOf"))


def latest_trading_day(now_sl: datetime | None = None) -> str:
    """Latest expected weekday trading session date in Asia/Colombo (pre-open -> previous weekday)."""
    now_sl = (now_sl or _now_sl()).astimezone(SL_TZ)
    day = now_sl.date()
    if now_sl.hour < 9:
        day = day - timedelta(days=1)
    while day.weekday() >= 5:
        day = day - timedelta(days=1)
    return day.isoformat()


def next_refresh_slot(now_sl: datetime | None = None) -> datetime:
    now_sl = (now_sl or _now_sl()).astimezone(SL_TZ)
    day = now_sl.date()
    for offset in range(0, 10):
        candidate_day = day + timedelta(days=offset)
        if candidate_day.weekday() >= 5:
            continue
        for hour, minute in SCHEDULE_SLOTS:
            candidate = datetime(candidate_day.year, candidate_day.month, candidate_day.day,
                                 hour, minute, 0, tzinfo=SL_TZ)
            if candidate > now_sl:
                return candidate
    return now_sl + timedelta(days=1)


def startup_catch_up_needed(now_sl: datetime | None = None) -> tuple[bool, str | None, str]:
    universe = cse_data.load_universe()
    stored = _stored_snapshot_trade_date(universe)
    latest = latest_trading_day(now_sl)
    return (not stored or stored < latest), stored, latest


# ---------------------------------------------------------------------------
# Refresh entry point
# ---------------------------------------------------------------------------

def _validate_core(status_payload, trade_payload, summary) -> tuple[list[dict], str, float, str]:
    if not isinstance(status_payload, dict):
        raise SnapshotError("marketStatus: expected a JSON object")
    raw_status = str(status_payload.get("status") or "").strip()
    if not raw_status:
        raise SnapshotError("marketStatus: missing status")
    if not isinstance(trade_payload, dict) or not isinstance(trade_payload.get("reqTradeSummery"), list):
        raise SnapshotError("tradeSummary: missing reqTradeSummery list")
    if not isinstance(summary, dict):
        raise SnapshotError("marketSummery: expected a JSON object")
    as_of_ms = as_float(summary.get("tradeDate"))
    if not as_of_ms or as_of_ms <= 0:
        raise SnapshotError("marketSummery: missing tradeDate")
    for field in ("tradeVolume", "shareVolume", "trades"):
        if as_float(summary.get(field)) is None:
            raise SnapshotError(f"marketSummery: missing numeric {field}")
    as_of = iso_from_ms(as_of_ms)
    if not as_of:
        raise SnapshotError("marketSummery: tradeDate out of range")
    return trade_payload["reqTradeSummery"], raw_status, as_of_ms, as_of


def refresh_once(*, manual: bool = False, trigger: str | None = None) -> dict:
    """Fetch, validate, persist and apply one fresh snapshot; failures keep the old one."""
    trigger = trigger or ("manual" if manual else "scheduled")
    if not ENABLED and not manual:
        return {"ok": False, "disabled": True, "trigger": trigger,
                "error": "Snapshot refresh is disabled by CSE_SNAPSHOT_REFRESH=0."}
    if not _refresh_lock.acquire(blocking=False):
        return {"ok": False, "busy": True, "trigger": trigger,
                "error": "A snapshot refresh is already running."}
    started = time.monotonic()
    attempt_at = _utcnow_iso()
    _ensure_state_loaded()
    with _lock:
        _state["lastAttemptAt"] = attempt_at
    try:
        status_payload = _fetch_json("marketStatus", method="form")
        trade_payload = _fetch_json("tradeSummary", method="form")
        summary = _fetch_json("marketSummery", method="form")
        trade_rows, raw_status, as_of_ms, as_of = _validate_core(status_payload, trade_payload, summary)
        trade_date = datetime.fromtimestamp(as_of_ms / 1000.0, tz=timezone.utc).astimezone(SL_TZ).strftime("%Y-%m-%d")

        existing = cse_data.load_universe()
        stored_date = _stored_snapshot_trade_date(existing)
        if stored_date and trade_date < stored_date:
            raise SnapshotError(
                f"refusing stale CSE payload: trade date {trade_date} is older than stored snapshot {stored_date}; keeping the newer snapshot"
            )

        errors: list[str] = []
        extras = {
            "allSectors": _optional("allSectors", errors, lambda: _fetch_json("allSectors", method="form")),
            "approved": _optional("approvedAnnouncement", errors, lambda: _fetch_json("approvedAnnouncement", method="form")),
            "daily": _optional("dailyMarketSummery", errors, lambda: _fetch_json("dailyMarketSummery", method="form")),
            "aspi": _optional("aspiData", errors, lambda: _fetch_json("aspiData", method="form")),
            "snp": _optional("snpData", errors, lambda: _fetch_json("snpData", method="form")),
            "news": _optional("news", errors, lambda: _fetch_json(
                "news/web", {"top": "true", "type": "BN", "security": ""}, method="get")),
        }
        payload, new_symbols = _assemble_payload(
            existing=existing, trade_rows=trade_rows, summary=summary,
            status_payload=status_payload, extras=extras, errors=errors,
            as_of=as_of, trade_date=trade_date, as_of_ms=as_of_ms,
        )
        if new_symbols:
            for record in payload["stocks"]:
                if record["ticker"] in new_symbols and record.get("errors"):
                    errors.extend(f"{record['ticker']} {err}" for err in record["errors"])

        snapshot_id = dbmod.save_market_snapshot(payload, trade_date=trade_date)
        cse_data.apply_snapshot(payload)

        # Best-effort: sync live index/status cache immediately so /api/status
        # reflects the same session without waiting for the next live cycle.
        try:
            from . import live_refresh
            live_refresh.refresh_once()
        except Exception:  # noqa: BLE001
            pass

        duration_ms = round((time.monotonic() - started) * 1000)
        market = payload["market"]
        result = {
            "ok": True,
            "trigger": trigger,
            "manual": bool(manual),
            "snapshotId": snapshot_id,
            "asOf": payload["asOf"],
            "tradeDate": trade_date,
            "fetchedAt": payload["fetchedAt"],
            "marketStatus": payload.get("marketStatus"),
            "turnover": market["turnover"],
            "volume": market["volume"],
            "trades": market["trades"],
            "advancers": market["advancers"],
            "decliners": market["decliners"],
            "unchanged": market["unchanged"],
            "marketCap": market["marketCap"],
            "stocks": len(payload["stocks"]),
            "sectors": len(payload["sectors"]),
            "sectorIndices": len(payload["sectorIndices"]),
            "newSymbols": new_symbols,
            "durationMs": duration_ms,
            "degraded": errors,
        }
        success_at = _utcnow_iso()
        with _lock:
            _state["lastAttemptSucceeded"] = True
            _state["lastError"] = None
            _state["lastSuccessAt"] = success_at
            _state["successfulRefreshes"] = int(_state.get("successfulRefreshes") or 0) + 1
            _state["lastDurationMs"] = duration_ms
            _state["lastTradeDate"] = trade_date
            _state["lastAsOf"] = payload["asOf"]
            _state["lastResult"] = {
                key: result[key] for key in (
                    "snapshotId", "asOf", "tradeDate", "turnover", "advancers",
                    "decliners", "unchanged", "stocks", "sectors", "durationMs",
                    "trigger",
                )
            }
            _state["lastResult"]["degradedCount"] = len(errors)
        _persist_state(success=True)
        suffix = f" degraded={errors}" if errors else ""
        _log(
            f"refreshed {trade_date} asOf={payload['asOf']} stocks={len(payload['stocks'])} "
            f"turnover={market['turnover']:.2f} breadth={market['advancers']}/{market['decliners']}/{market['unchanged']} "
            f"in {duration_ms}ms ({trigger}){suffix}"
        )
        return result
    except Exception as exc:  # noqa: BLE001 - every failure keeps the previous snapshot
        duration_ms = round((time.monotonic() - started) * 1000)
        message = (str(exc) or exc.__class__.__name__)[:400]
        with _lock:
            _state["lastAttemptSucceeded"] = False
            _state["lastError"] = message
            _state["lastDurationMs"] = duration_ms
        _persist_state(success=False)
        _log(f"FAILED ({trigger}) in {duration_ms}ms: {message}; previous snapshot kept")
        return {
            "ok": False,
            "trigger": trigger,
            "manual": bool(manual),
            "error": message,
            "lastSnapshotAttempt": attempt_at,
            "lastSnapshotError": message,
            "durationMs": duration_ms,
        }
    finally:
        _refresh_lock.release()


# ---------------------------------------------------------------------------
# Scheduler and public status
# ---------------------------------------------------------------------------

def _run() -> None:
    try:
        need, stored, latest = startup_catch_up_needed()
        if need:
            _log(f"startup catch-up: stored trade date {stored or 'none'} is older than latest trading day {latest}")
            if ENABLED:
                refresh_once(trigger="startup")
            else:
                _log("startup catch-up skipped (disabled)")
    except Exception as exc:  # noqa: BLE001
        _log(f"startup catch-up check failed: {exc}")
    while not _stop.is_set():
        try:
            target = next_refresh_slot()
            while not _stop.is_set():
                remaining = (target - _now_sl()).total_seconds()
                if remaining <= 0:
                    break
                _stop.wait(min(remaining, 30.0))
            if _stop.is_set():
                break
            if ENABLED:
                refresh_once(trigger="schedule")
        except Exception as exc:  # noqa: BLE001 - the scheduler must never die
            _log(f"scheduler error: {exc}")
            _stop.wait(30.0)


def start() -> threading.Thread | None:
    global _thread
    if not ENABLED:
        return None
    if _thread and _thread.is_alive():
        return _thread
    _stop.clear()
    _thread = threading.Thread(target=_run, name="cse-snapshot-refresh", daemon=True)
    _thread.start()
    return _thread


def stop() -> None:
    """Test/shutdown helper: stop the scheduler thread."""
    _stop.set()


def status_line() -> str:
    if not ENABLED:
        return "disabled by CSE_SNAPSHOT_REFRESH=0"
    return f"{SCHEDULE_LABEL} + startup catch-up, DB-backed, timeout {int(TIMEOUT)}s"


def public_status() -> dict:
    """Snapshot refresh state for /api/status (no network calls)."""
    _ensure_state_loaded()
    with _lock:
        saved = dict(_state)
    return {
        "enabled": ENABLED,
        "schedule": SCHEDULE_LABEL,
        "scheduleSlots": ["14:35", "15:05"],
        "timezone": "Asia/Colombo",
        "catchUpOnStartup": True,
        "lastAttemptAt": saved.get("lastAttemptAt"),
        "lastAttemptSucceeded": bool(saved.get("lastAttemptSucceeded")),
        "lastError": saved.get("lastError") or None,
        "lastSuccessAt": saved.get("lastSuccessAt"),
        "lastAsOf": saved.get("lastAsOf"),
        "lastTradeDate": saved.get("lastTradeDate"),
        "successfulRefreshes": int(saved.get("successfulRefreshes") or 0),
        "lastDurationMs": saved.get("lastDurationMs"),
        "lastResult": saved.get("lastResult"),
    }
