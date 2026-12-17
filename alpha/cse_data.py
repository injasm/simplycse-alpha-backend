"""Read-only access to the real CSE market snapshot (data/cse-universe.json + history/)."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from . import config

_lock = threading.Lock()
_universe = None
_universe_mtime = None
_history_cache: dict[str, dict] = {}


def load_universe(force: bool = False) -> dict:
    global _universe, _universe_mtime
    path = Path(config.UNIVERSE_PATH)
    mtime = path.stat().st_mtime if path.exists() else None
    with _lock:
        if _universe is None or force or (mtime and mtime != _universe_mtime):
            with open(path, encoding="utf-8") as fh:
                _universe = json.load(fh)
            _universe["_by_ticker"] = {s["ticker"]: s for s in _universe.get("stocks", [])}
            _universe["_by_code"] = {}
            for s in _universe.get("stocks", []):
                _universe["_by_code"].setdefault((s.get("code") or s["ticker"].split(".")[0]).upper(), s)
            _universe_mtime = mtime
        return _universe


def apply_live_market(*, aspi: dict, sp20: dict, market_status: str,
                      raw_market_status: str, as_of: str, fetched_at: str) -> None:
    """Atomically apply a successful live index/status refresh in memory.

    Stock prices, history and other end-of-day fields are deliberately left
    untouched. No file is written, so an ephemeral deployment disk is irrelevant.
    Snapshot provenance (asOf/fetchedAt) is preserved separately so company
    prices are never relabelled with the live index timestamp.
    """
    universe = load_universe()
    with _lock:
        universe.setdefault("snapshotAsOf", universe.get("asOf"))
        universe.setdefault("snapshotFetchedAt", universe.get("fetchedAt"))
        universe.setdefault("snapshotMarketStatus", universe.get("marketStatus"))
        for item in universe.get("indices", []):
            source = aspi if item.get("key") == "aspi" else sp20 if item.get("key") == "sp20" else None
            if not source:
                continue
            for field in ("value", "change", "changePct", "high", "low", "timestamp"):
                if source.get(field) is not None:
                    item[field] = source[field]
        universe["liveAsOf"] = as_of
        universe["liveUpdatedAt"] = fetched_at
        universe["marketStatus"] = market_status
        market = universe.setdefault("market", {})
        market["status"] = market_status
        market["statusAsOf"] = fetched_at
        universe["liveRawMarketStatus"] = raw_market_status


def stocks() -> list[dict]:
    return load_universe().get("stocks", [])


def get_stock(identifier: str | None) -> dict | None:
    if not identifier:
        return None
    u = load_universe()
    key = str(identifier).strip().upper()
    if key in u["_by_ticker"]:
        return u["_by_ticker"][key]
    if key in u["_by_code"]:
        return u["_by_code"][key]
    if "." not in key and key + ".N0000" in u["_by_ticker"]:
        return u["_by_ticker"][key + ".N0000"]
    # last resort: code match ignoring suffix
    base = key.split(".")[0]
    return u["_by_code"].get(base)


def resolve_ticker(text: str | None) -> str | None:
    s = get_stock(text)
    return s["ticker"] if s else None


def index(name: str) -> dict | None:
    u = load_universe()
    for item in u.get("indices", []):
        if (item.get("name") or item.get("code") or "").lower() == name.lower():
            return item
    # indices structure can vary; search by code/shortName
    for item in u.get("indices", []):
        blob = json.dumps(item).lower()
        if name.lower() in blob:
            return item
    return None


STOCK_QUOTE_FIELDS = (
    "ticker", "code", "name", "sector", "price", "change", "changePct",
    "previousClose", "open", "high", "low", "volume", "trades", "turnover",
    "marketCap", "marketCapText", "lastTradedTime", "volumeText",
    "turnoverText", "dayRange",
)


def _compact_stock(stock: dict) -> dict:
    return {key: stock.get(key) for key in STOCK_QUOTE_FIELDS if stock.get(key) is not None}


def _market_heatmap(universe: dict, snapshot_as_of: str | None) -> dict:
    """Sector and large-cap stock tiles for the frontend heatmap.

    Derived from the same server-side snapshot powers the stock directory.
    """
    stocks = universe.get("stocks", [])
    total_cap = sum((s.get("marketCap") or 0) for s in stocks) or 1.0
    ranked = sorted(stocks, key=lambda s: s.get("marketCap") or 0, reverse=True)
    tiles = []
    for stock in ranked[:60]:
        cap = stock.get("marketCap") or 0
        tiles.append({
            "ticker": stock.get("ticker"),
            "code": stock.get("code"),
            "name": stock.get("name"),
            "sector": stock.get("sector"),
            "price": stock.get("price"),
            "changePct": stock.get("changePct"),
            "marketCap": cap,
            "marketCapText": stock.get("marketCapText"),
            "weightPct": round((cap / total_cap) * 100, 3),
        })
    return {
        "asOf": snapshot_as_of,
        "source": "snapshot",
        "sectors": [
            {
                key: sector.get(key)
                for key in ("name", "count", "marketCap", "marketCapText",
                            "changePct", "advancers", "decliners", "yearReturn")
            }
            for sector in universe.get("sectors", [])
        ],
        "stocks": tiles,
    }


def market_overview() -> dict:
    u = load_universe()
    snapshot_as_of = u.get("snapshotAsOf") or u.get("asOf")
    stock_rows = u.get("stocks", [])
    movers = u.get("movers") or {}
    return {
        "source": u.get("source"),
        "sourceUrl": u.get("sourceUrl"),
        "asOf": u.get("asOf"),
        "snapshotAsOf": snapshot_as_of,
        "stockDataAsOf": snapshot_as_of,
        "stockSource": "snapshot",
        "fetchedAt": u.get("fetchedAt"),
        "marketStatus": u.get("marketStatus"),
        "indices": u.get("indices", []),
        "market": u.get("market", {}),
        "sectorCount": len(u.get("sectors", [])),
        "companyCount": u.get("companyCount") or len(stock_rows),
        "sectors": u.get("sectors", []),
        "sectorIndices": u.get("sectorIndices", []),
        "movers": movers,
        "gainers": movers.get("gainers", []),
        "losers": movers.get("losers", []),
        "heatmap": _market_heatmap(u, snapshot_as_of),
        "stocks": [_compact_stock(stock) for stock in stock_rows],
        "stockCount": len(stock_rows),
        "announcements": (u.get("announcements") or [])[:5],
        "news": (u.get("news") or [])[:5],
    }


def history(ticker: str) -> dict:
    stock = get_stock(ticker)
    if not stock:
        return {"ticker": ticker, "points": []}
    t = stock["ticker"]
    if t in _history_cache:
        return _history_cache[t]
    path = Path(config.HISTORY_DIR) / f"{t}.json"
    data = {"ticker": t, "points": []}
    if path.exists():
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            pass
    _history_cache[t] = data
    # keep cache bounded
    if len(_history_cache) > 80:
        for k in list(_history_cache.keys())[:20]:
            _history_cache.pop(k, None)
    return data


def history_for_chart(ticker: str, max_points: int = 260) -> list[dict]:
    pts = history(ticker).get("points") or []
    if len(pts) > max_points:
        step = max(1, len(pts) // max_points)
        pts = pts[::step] + ([pts[-1]] if pts and pts[-1] != pts[::step][-1] else [])
    return [{"t": p[0], "close": p[1], "marketCap": p[2] if len(p) > 2 else None} for p in pts]


def search(q: str, limit: int = 12) -> list[dict]:
    q = (q or "").strip().lower()
    out = []
    for s in stocks():
        hay = f"{s.get('code','')} {s.get('ticker','')} {s.get('name','')} {s.get('sector','')}".lower()
        if not q or q in hay:
            out.append({"ticker": s["ticker"], "code": s.get("code"), "name": s.get("name"), "sector": s.get("sector"), "price": s.get("price"), "changePct": s.get("changePct")})
            if len(out) >= limit:
                break
    return out


def peers(ticker: str, limit: int = 8) -> list[dict]:
    stock = get_stock(ticker)
    if not stock:
        return []
    rows = [s for s in stocks() if s.get("sector") == stock.get("sector") and s["ticker"] != stock["ticker"]]
    rows.sort(key=lambda s: -abs((s.get("marketCap") or 0) - (stock.get("marketCap") or 0)))
    return rows[:limit]


def sectors() -> list[str]:
    seen = []
    for s in stocks():
        if s.get("sector") and s["sector"] not in seen:
            seen.append(s["sector"])
    return seen
