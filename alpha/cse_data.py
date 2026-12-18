"""Access to the real CSE market snapshot.

The freshest snapshot is persisted in the SQLite database (market_snapshots)
and loaded from there on boot; data/cse-universe.json is only the last-resort
baked seed used when the database has no snapshot yet.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import config
from . import db as dbmod

_SL_TZ = timezone(timedelta(hours=5, minutes=30))

_lock = threading.Lock()
_universe = None
_universe_mtime = None
_universe_source = None
_history_cache: dict[str, dict] = {}


def _parse_iso(value):
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def trade_date_from_iso(value) -> str | None:
    """Calendar trade date in Asia/Colombo for an ISO timestamp."""
    dt = _parse_iso(value)
    if not dt:
        return None
    return dt.astimezone(_SL_TZ).strftime("%Y-%m-%d")


def _bind_indexes(universe: dict) -> None:
    stocks = universe.get("stocks", [])
    universe["_by_ticker"] = {s["ticker"]: s for s in stocks if s.get("ticker")}
    by_code: dict[str, dict] = {}
    for stock in stocks:
        if not stock.get("ticker"):
            continue
        by_code.setdefault((stock.get("code") or stock["ticker"].split(".")[0]).upper(), stock)
    universe["_by_code"] = by_code


def _decorate_snapshot(universe: dict) -> None:
    """Normalise snapshot provenance fields on a loaded/applied payload."""
    as_of = universe.get("snapshotAsOf") or universe.get("asOf")
    universe["snapshotAsOf"] = as_of
    universe["snapshotFetchedAt"] = universe.get("snapshotFetchedAt") or universe.get("fetchedAt")
    universe["snapshotMarketStatus"] = universe.get("snapshotMarketStatus") or universe.get("marketStatus")
    if not universe.get("snapshotTradeDate"):
        universe["snapshotTradeDate"] = trade_date_from_iso(as_of)
    for key in ("liveAsOf", "liveUpdatedAt", "liveRawMarketStatus"):
        universe.pop(key, None)
    _bind_indexes(universe)


def _load_db_payload() -> dict | None:
    try:
        if not Path(config.DB_PATH).exists():
            return None
        row = dbmod.latest_market_snapshot()
        if not row:
            return None
        payload = json.loads(row.get("payload_json") or "")
        if isinstance(payload, dict) and isinstance(payload.get("stocks"), list) and payload["stocks"]:
            if not payload.get("snapshotTradeDate") and row.get("trade_date"):
                payload["snapshotTradeDate"] = row["trade_date"]
            return payload
    except Exception:  # noqa: BLE001 - fall back to the baked seed
        return None
    return None


def _load_file_payload() -> tuple[dict | None, float | None]:
    path = Path(config.UNIVERSE_PATH)
    if not path.exists():
        return None, None
    try:
        mtime = path.stat().st_mtime
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        return (payload if isinstance(payload, dict) else None), mtime
    except (OSError, ValueError):
        return None, None


def _choose_payload() -> tuple[dict, str, float | None]:
    file_payload, file_mtime = _load_file_payload()
    db_payload = _load_db_payload()
    if db_payload is not None and file_payload is not None:
        db_as = _parse_iso(db_payload.get("snapshotAsOf") or db_payload.get("asOf"))
        file_as = _parse_iso(file_payload.get("asOf"))
        if db_as and file_as and file_as > db_as:
            return file_payload, "file", file_mtime
        return db_payload, "db", file_mtime
    if db_payload is not None:
        return db_payload, "db", file_mtime
    if file_payload is not None:
        return file_payload, "file", file_mtime
    raise FileNotFoundError(str(config.UNIVERSE_PATH))


def load_universe(force: bool = False) -> dict:
    global _universe, _universe_mtime, _universe_source
    path = Path(config.UNIVERSE_PATH)
    try:
        mtime = path.stat().st_mtime if path.exists() else None
    except OSError:
        mtime = None
    with _lock:
        needs_reload = (
            _universe is None
            or force
            or (_universe_source == "file" and mtime is not None and mtime != _universe_mtime)
        )
        if not needs_reload:
            return _universe
    payload, source, file_mtime = _choose_payload()
    _decorate_snapshot(payload)
    with _lock:
        if _universe is None:
            _universe = payload
        else:
            _universe.clear()
            _universe.update(payload)
        _universe_mtime = file_mtime
        _universe_source = source
        _history_cache.clear()
        return _universe


def apply_snapshot(payload: dict) -> dict:
    """Atomically replace the in-memory universe with a freshly built snapshot.

    The existing universe dict is updated in place so modules holding a
    reference to it (and tests) keep observing the current snapshot.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("stocks"), list) or not payload["stocks"]:
        raise ValueError("snapshot payload must contain a non-empty stocks list")
    global _universe_mtime, _universe_source
    data = {
        key: value for key, value in payload.items()
        if key not in ("_by_ticker", "_by_code")
    }
    _decorate_snapshot(data)
    load_universe()
    path = Path(config.UNIVERSE_PATH)
    with _lock:
        _universe.clear()
        _universe.update(data)
        try:
            _universe_mtime = path.stat().st_mtime if path.exists() else None
        except OSError:
            _universe_mtime = None
        _universe_source = "db"
        _history_cache.clear()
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


def stock_detail(identifier: str | None) -> dict | None:
    """Full persisted company record (profile, disclosures, history, derived
    metrics) for the on-demand company page. /api/market stays compact."""
    stock = get_stock(identifier)
    if not stock:
        return None
    universe = load_universe()
    out = {key: value for key, value in stock.items() if not str(key).startswith("_")}
    out["snapshotAsOf"] = universe.get("snapshotAsOf") or universe.get("asOf")
    out["snapshotTradeDate"] = universe.get("snapshotTradeDate") or trade_date_from_iso(out["snapshotAsOf"])
    return out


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
    "turnoverText", "dayRange", "returns", "lens", "overall", "rangePos",
    "volatility", "sparkline", "high52", "low52",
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
    snapshot_trade_date = u.get("snapshotTradeDate") or trade_date_from_iso(snapshot_as_of)
    stock_rows = u.get("stocks", [])
    movers = u.get("movers") or {}
    return {
        "source": u.get("source"),
        "sourceUrl": u.get("sourceUrl"),
        "asOf": u.get("asOf"),
        "snapshotAsOf": snapshot_as_of,
        "snapshotTradeDate": snapshot_trade_date,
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
    in_memory = stock.get("history")
    if isinstance(in_memory, list) and in_memory:
        universe = load_universe()
        return {
            "ticker": t,
            "name": stock.get("name"),
            "points": in_memory,
            "source": "Colombo Stock Exchange",
            "asOf": universe.get("snapshotAsOf") or universe.get("asOf"),
        }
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
