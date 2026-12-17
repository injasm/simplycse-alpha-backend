"""Official licensed CSE market-data connector and synchronisation service.

Production updates only run through an explicitly configured, authorised CSE
feed. Credentials are read from server-side environment variables and are never
returned to the browser or written to disk. Public-page scraping is not used as
a runtime update path.

Required environment (all server-side):
  CSE_FEED_PRODUCT            e.g. EDWMA, DTWMA, RTWMA, EDEMD, DTEMD, RTEMD, CA
  CSE_FEED_URL                HTTPS endpoint returning the normalised JSON contract
  CSE_FEED_API_KEY            credential issued with the licensed feed
  CSE_FEED_API_KEY_HEADER     optional (default: Authorization: Bearer <key>;
                              use X-API-Key if the licensed vendor requires it)
  CSE_FEED_LICENSE_ACK=1      confirms subscription + display/redistribution rights
  CSE_FEED_REDISTRIBUTION_ACK=1  confirms permission to display to website users
  CSE_FEED_AI_ACK=1           confirms AI Application (AIAD) / non-display use rights
  CSE_FEED_ALLOWED_HOSTS      optional comma-separated allowlist if the licensed
                              endpoint is hosted by an authorised vendor

The endpoint contract is documented in docs/official-feed-contract.md.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config, cse_data

PRODUCT_MODE = {
    "RTEMD": "REAL-TIME", "RTWMA": "REAL-TIME",
    "DTEMD": "DELAYED", "DTWMA": "DELAYED",
    "EDEMD": "END-OF-DAY", "EDWMA": "END-OF-DAY",
    "CA": "CORPORATE ACTIONS",
}
ALLOWED_PRODUCTS = set(PRODUCT_MODE) | {"CA"}

ENV_KEYS = {
    "product": "CSE_FEED_PRODUCT",
    "url": "CSE_FEED_URL",
    "api_key": "CSE_FEED_API_KEY",
    "api_key_header": "CSE_FEED_API_KEY_HEADER",
    "license_ack": "CSE_FEED_LICENSE_ACK",
    "redistribution_ack": "CSE_FEED_REDISTRIBUTION_ACK",
    "ai_ack": "CSE_FEED_AI_ACK",
    "allowed_hosts": "CSE_FEED_ALLOWED_HOSTS",
    "interval_minutes": "CSE_SYNC_INTERVAL_MINUTES",
}

REQUIRED_ACKS = ("license_ack", "redistribution_ack", "ai_ack")
ACK_LABELS = {
    "license_ack": "CSE_FEED_LICENSE_ACK (subscription agreed)",
    "redistribution_ack": "CSE_FEED_REDISTRIBUTION_ACK (display/redistribution permitted)",
    "ai_ack": "CSE_FEED_AI_ACK (AI Application / non-display use permitted)",
}


class FeedNotConfigured(RuntimeError):
    def __init__(self, missing: list[str]):
        self.missing = missing
        super().__init__("Authorised CSE feed is not configured: " + ", ".join(missing))


class FeedError(RuntimeError):
    pass


def _env(name: str, default: str = "") -> str:
    return (os.environ.get(name) or default).strip()


def products_catalog() -> dict:
    path = config.ALPHA_DATA_DIR / "cse_products.json"
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return {"products": [], "source": "CSE data product documentation"}


def feed_config() -> dict:
    product = _env(ENV_KEYS["product"]).upper()
    url = _env(ENV_KEYS["url"])
    key = _env(ENV_KEYS["api_key"])
    header = _env(ENV_KEYS["api_key_header"], "Authorization")
    acks = {k: _env(ENV_KEYS[k]) == "1" for k in REQUIRED_ACKS}
    missing = []
    if not product:
        missing.append(ENV_KEYS["product"])
    elif product not in ALLOWED_PRODUCTS:
        missing.append(f"{ENV_KEYS['product']} (unsupported product '{product}')")
    if not url:
        missing.append(ENV_KEYS["url"])
    if not key:
        missing.append(ENV_KEYS["api_key"])
    for k in REQUIRED_ACKS:
        if not acks[k]:
            missing.append(ACK_LABELS[k])
    parsed = urllib.parse.urlparse(url) if url else None
    allowed_hosts = [h.strip().lower() for h in _env(ENV_KEYS["allowed_hosts"]).split(",") if h.strip()]
    host = (parsed.hostname or "").lower() if parsed else ""
    host_ok = False
    if parsed:
        host_ok = host == "cse.lk" or host.endswith(".cse.lk") or any(
            host == h or host.endswith("." + h) or parsed.netloc.lower() == h for h in allowed_hosts
        )
        if parsed.scheme != "https" and host not in ("127.0.0.1", "localhost"):
            host_ok = False
        if host in ("127.0.0.1", "localhost") and not allowed_hosts:
            host_ok = False
    if url and not host_ok:
        missing.append(f"{ENV_KEYS['url']} (host must be an approved CSE / licensed vendor HTTPS host; set CSE_FEED_ALLOWED_HOSTS for a vendor host)")
    interval_raw = _env(ENV_KEYS["interval_minutes"], "0")
    try:
        interval = max(0.0, float(interval_raw)) if interval_raw not in ("", "0") else 0.0
    except ValueError:
        interval = 0.0
    return {
        "product": product,
        "url": url,
        "api_key": key,
        "api_key_header": header,
        "acks": acks,
        "allowed_hosts": allowed_hosts,
        "host": host,
        "missing": missing,
        "configured": len(missing) == 0,
        "mode": PRODUCT_MODE.get(product, "UNKNOWN"),
        "interval_minutes": interval,
    }


def public_config(cfg: dict | None = None) -> dict:
    """Config safe to send to the browser (no URL, key or host secrets)."""
    cfg = cfg or feed_config()
    return {
        "configured": cfg["configured"],
        "product": cfg["product"] if cfg["product"] in ALLOWED_PRODUCTS else "",
        "mode": cfg["mode"] if cfg["configured"] else "NOT CONNECTED",
        "missing": cfg["missing"],
        "acks": cfg["acks"],
        "intervalMinutes": cfg["interval_minutes"],
    }


def _connect(db_path=None):
    from . import db as dbmod
    return dbmod.connect(db_path)


def feed_status(conn=None) -> dict:
    """Return licensing-aware feed status merged with the latest sync log."""
    own = conn is None
    conn = conn or _connect()
    try:
        cfg = feed_config()
        meta = {}
        try:
            row = conn.execute("SELECT key, value FROM meta WHERE key LIKE 'feed_%'").fetchall()
            meta = {r["key"]: r["value"] for r in row}
        except Exception:
            meta = {}
        last_log = None
        try:
            r = conn.execute("SELECT * FROM sync_logs WHERE kind='market' ORDER BY id DESC LIMIT 1").fetchone()
            last_log = dict(r) if r else None
        except Exception:
            last_log = None
    finally:
        if own:
            conn.close()
    if cfg["configured"]:
        if last_log and last_log.get("status") == "error":
            state = "ERROR"
        elif meta.get("feed_last_success_at"):
            state = "CONNECTED"
        else:
            state = "READY — awaiting first sync"
    else:
        state = "NOT CONNECTED"
    mode = cfg["mode"] if cfg["configured"] else "NOT CONNECTED"
    return {
        "state": state,
        "configured": cfg["configured"],
        "product": cfg["product"] if cfg["product"] in ALLOWED_PRODUCTS else "",
        "mode": mode,
        "displayBadge": mode,
        "missing": cfg["missing"],
        "acks": cfg["acks"],
        "lastSuccessAt": meta.get("feed_last_success_at"),
        "lastAttemptAt": last_log.get("run_at") if last_log else meta.get("feed_last_attempt_at"),
        "lastError": last_log.get("error") if (last_log and last_log.get("status") == "error") else None,
        "lastRecords": last_log.get("records") if last_log else None,
        "intervalMinutes": cfg["interval_minutes"],
        "note": (
            "Live synchronisation is active through the licensed feed."
            if cfg["configured"] and state == "CONNECTED"
            else "No authorised CSE feed is connected. The site is showing the last verified END-OF-DAY snapshot, not live data. A CSE data subscription and display / AI-use permissions are required before feed sync can be enabled."
        ),
        "licensing": {
            "subscriptionRequired": True,
            "aiApplicationLicence": "AIAD",
            "note": "CSE's published product list prices AI Applications (AIAD) and Non-Display Usage separately. Confirm permitted use in writing with the CSE before enabling a licensed feed for CSE Alpha features.",
        },
    }


def _feed_headers(cfg: dict) -> dict:
    headers = {
        "Accept": "application/json",
        "User-Agent": "SimplyCSE-Alpha/1.0 (licensed CSE feed connector)",
    }
    key = cfg["api_key"]
    if cfg["api_key_header"].lower() == "x-api-key":
        headers["X-API-Key"] = key
    elif cfg["api_key_header"].lower() == "authorization":
        headers["Authorization"] = "Bearer " + key
    else:
        headers[cfg["api_key_header"]] = key
    return headers


MAX_FEED_BYTES = 25 * 1024 * 1024


def fetch_feed(cfg: dict | None = None, timeout: int = 30) -> dict:
    cfg = cfg or feed_config()
    if not cfg["configured"]:
        raise FeedNotConfigured(cfg["missing"])
    req = urllib.request.Request(cfg["url"], headers=_feed_headers(cfg), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                raise FeedError(f"Feed returned HTTP {resp.status}")
            raw = resp.read(MAX_FEED_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise FeedError(f"Feed returned HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise FeedError(f"Feed connection failed: {exc.reason}") from exc
    except TimeoutError as exc:
        raise FeedError("Feed request timed out") from exc
    if len(raw) > MAX_FEED_BYTES:
        raise FeedError("Feed response exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise FeedError("Feed returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise FeedError("Feed JSON root must be an object")
    return payload


def _num(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _parse_iso(v):
    if not v or not isinstance(v, str):
        return None
    try:
        s = v.strip().replace("Z", "+00:00")
        if "." in s:
            # fromisoformat in 3.11+ handles arbitrary microseconds, keep as-is
            pass
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def validate_feed_payload(payload: dict, universe: dict | None = None) -> dict:
    """Validate a normalised licensed feed payload. Never raises on bad data."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(payload, dict):
        return {"ok": False, "errors": ["Payload must be a JSON object"], "warnings": [], "companies": []}
    as_of = payload.get("as_of") or payload.get("asOf")
    if not as_of or not _parse_iso(as_of):
        errors.append("Missing or invalid ISO timestamp 'as_of'")
    companies = payload.get("companies")
    if not isinstance(companies, list) or not companies:
        errors.append("'companies' must be a non-empty list")
        companies = []
    known = set()
    if universe:
        known = {s["ticker"] for s in universe.get("stocks", [])}
    elif config.UNIVERSE_PATH.exists():
        try:
            with open(config.UNIVERSE_PATH, encoding="utf-8") as fh:
                known = {s["ticker"] for s in json.load(fh).get("stocks", [])}
        except Exception:
            known = set()
    seen = set()
    valid = []
    for i, item in enumerate(companies[:2000]):
        if not isinstance(item, dict):
            errors.append(f"companies[{i}] is not an object")
            continue
        ticker = str(item.get("ticker") or item.get("symbol") or "").strip().upper()
        if not ticker:
            errors.append(f"companies[{i}] missing ticker")
            continue
        if known and ticker not in known:
            warnings.append(f"Unknown ticker skipped: {ticker}")
            continue
        if not known and not (ticker.endswith(".N0000") or ticker.endswith(".X0000")):
            warnings.append(f"Non-standard ticker skipped: {ticker}")
            continue
        if ticker in seen:
            errors.append(f"Duplicate ticker in feed: {ticker}")
            continue
        seen.add(ticker)
        price = _num(item.get("price", item.get("lastPrice", item.get("last_traded_price"))))
        if price is None or price <= 0:
            errors.append(f"{ticker}: price must be a positive number (got {item.get('price')!r})")
            continue
        clean = {"ticker": ticker, "price": price}
        for src, dest in [
            ("name", "name"), ("sector", "sector"), ("code", "code"),
            ("previousClose", "previousClose"), ("previous_close", "previousClose"),
            ("open", "open"), ("high", "high"), ("low", "low"), ("closingPrice", "closingPrice"),
            ("volume", "volume"), ("trades", "trades"), ("turnover", "turnover"),
            ("marketCap", "marketCap"), ("market_cap", "marketCap"), ("sharesIssued", "sharesIssued"),
            ("shares_issued", "sharesIssued"), ("betaASPI", "betaASPI"), ("beta_aspi", "betaASPI"),
            ("betaSPSL", "betaSPSL"), ("lastTradedTime", "lastTradedTime"),
            ("high52", "high52"), ("low52", "low52"),
        ]:
            if src in item and item[src] is not None:
                val = item[src]
                if dest not in ("name", "sector", "code", "lastTradedTime"):
                    nv = _num(val)
                    if nv is None:
                        warnings.append(f"{ticker}: ignored non-numeric {src}")
                        continue
                    if dest in ("volume", "trades", "sharesIssued", "marketCap", "turnover") and nv < 0:
                        errors.append(f"{ticker}: {src} cannot be negative")
                        continue
                    val = nv
                if dest == "code":
                    val = str(val).upper()[:12]
                clean[dest] = val
        if clean.get("name") is not None:
            clean["name"] = str(clean["name"])[:180]
        if clean.get("sector") is not None:
            clean["sector"] = str(clean["sector"])[:90]
        clean["changePct"] = _num(item.get("changePct", item.get("change_pct")))
        clean["change"] = _num(item.get("change"))
        if clean["change"] is None and clean.get("previousClose"):
            clean["change"] = clean["price"] - clean["previousClose"]
        if clean["changePct"] is None and clean.get("previousClose") and clean["previousClose"] > 0:
            clean["changePct"] = (clean["price"] / clean["previousClose"] - 1) * 100
        if clean.get("marketCap") is None and clean.get("sharesIssued"):
            clean["marketCap"] = clean["price"] * clean["sharesIssued"]
        # optional per-company history points [[ms, close, mcap?], ...]
        hist = item.get("history")
        if isinstance(hist, list):
            pts = []
            for p in hist[:60]:
                if isinstance(p, (list, tuple)) and len(p) >= 2:
                    ms, close = _num(p[0]), _num(p[1])
                    if ms and close and close > 0 and ms > 0:
                        pts.append([int(ms), close] + ([_num(p[2])] if len(p) > 2 and _num(p[2]) is not None else []))
            if pts:
                clean["history"] = pts
        valid.append(clean)
    if not valid and not errors:
        errors.append("Feed contained no usable companies")
    # indices / market optional validation
    indices = payload.get("indices")
    if indices is not None and not isinstance(indices, list):
        errors.append("'indices' must be a list when provided")
    actions = payload.get("corporate_actions") or payload.get("corporateActions") or []
    if not isinstance(actions, list):
        errors.append("'corporate_actions' must be a list when provided")
        actions = []
    clean_actions = []
    for i, a in enumerate(actions[:500]):
        if not isinstance(a, dict):
            warnings.append(f"corporate_actions[{i}] ignored (not an object)")
            continue
        ca_ticker = str(a.get("ticker") or "").strip().upper()
        category = str(a.get("category") or a.get("type") or "CORPORATE ACTION").strip()[:80]
        if known and ca_ticker and ca_ticker not in known:
            warnings.append(f"Corporate action for unknown ticker skipped: {ca_ticker}")
            continue
        clean_actions.append({
            "ticker": ca_ticker, "category": category,
            "date": str(a.get("date") or "")[:40], "title": str(a.get("title") or category)[:240],
            "url": str(a.get("url") or "")[:600], "detail": str(a.get("detail") or "")[:1000],
        })
    return {
        "ok": len(errors) == 0,
        "errors": errors[:40],
        "warnings": warnings[:40],
        "companies": valid,
        "corporateActions": clean_actions,
        "indices": indices if isinstance(indices, list) else None,
        "market": payload.get("market") if isinstance(payload.get("market"), dict) else None,
        "sectors": payload.get("sectors") if isinstance(payload.get("sectors"), list) else None,
        "as_of": as_of,
        "published_at": payload.get("published_at") or payload.get("publishedAt") or as_of,
        "market_status": payload.get("market_status") or payload.get("marketStatus"),
    }


FEED_STOCK_FIELDS = [
    "price", "previousClose", "open", "high", "low", "closingPrice", "volume", "trades", "turnover",
    "marketCap", "sharesIssued", "betaASPI", "betaSPSL", "lastTradedTime", "high52", "low52",
    "change", "changePct",
]


def merge_feed_payload(universe: dict, validated: dict, product: str, now_iso: str) -> tuple[dict, dict]:
    """Merge a validated licensed feed into a copy of the universe snapshot."""
    out = copy.deepcopy(universe)
    by_ticker = {s["ticker"]: s for s in out.get("stocks", [])}
    mode = PRODUCT_MODE.get(product, "END-OF-DAY")
    updated = 0
    history_added = 0
    for item in validated["companies"]:
        stock = by_ticker.get(item["ticker"])
        if not stock:
            continue
        for field in FEED_STOCK_FIELDS:
            if field in item and item[field] is not None:
                stock[field] = item[field]
        for field in ("name", "sector"):
            if item.get(field):
                stock[field] = item[field]
        if item.get("marketCap") is not None and stock.get("sharesIssued"):
            stock["marketCapText"] = _compact_text(stock["marketCap"])
        if item.get("history"):
            existing = {int(p[0]): p for p in stock.get("history") or [] if p}
            for p in item["history"]:
                if int(p[0]) not in existing:
                    history_added += 1
                existing[int(p[0])] = p
            stock["history"] = [existing[k] for k in sorted(existing)]
        updated += 1
    if validated.get("indices"):
        # Keep existing index keys; update values only where matching fields exist
        idx_by_key = {i.get("key") or i.get("short"): i for i in out.get("indices", [])}
        for inc in validated["indices"]:
            if not isinstance(inc, dict):
                continue
            key = inc.get("key") or inc.get("short")
            if key in idx_by_key:
                for f in ("value", "change", "changePct", "high", "low", "timestamp"):
                    if inc.get(f) is not None:
                        idx_by_key[key][f] = inc[f]
    if validated.get("market"):
        for f in ("turnover", "volume", "trades", "marketCap", "advancers", "decliners", "unchanged", "tradeDate"):
            if validated["market"].get(f) is not None:
                out.setdefault("market", {})[f] = validated["market"][f]
    if validated.get("sectors"):
        for sec in validated["sectors"]:
            if not isinstance(sec, dict) or not sec.get("name"):
                continue
            for existing in out.get("sectors", []):
                if existing.get("name") == sec["name"]:
                    for f in ("changePct", "marketCap", "advancers", "decliners", "count"):
                        if sec.get(f) is not None:
                            existing[f] = sec[f]
                    break
    # corporate actions → announcements lists
    actions = validated.get("corporateActions") or []
    added_actions = 0
    for a in actions:
        stock = by_ticker.get(a.get("ticker"))
        if not stock:
            continue
        ann = {"category": a["category"], "date": a["date"], "type": "new"}
        if a.get("url"):
            ann["url"] = a["url"]
        existing = stock.setdefault("announcements", [])
        if ann not in existing:
            existing.insert(0, ann)
            stock["announcements"] = existing[:20]
            added_actions += 1
        out.setdefault("announcements", [])
        if a.get("ticker") and a.get("title"):
            top = {"company": stock.get("name"), "ticker": a["ticker"], "category": a["category"], "date": a["date"],
                   "title": a["title"], "url": a.get("url") or "https://www.cse.lk/announcements"}
            if not any(x.get("company") == top["company"] and x.get("category") == top["category"] and x.get("date") == top["date"] for x in out["announcements"][:200]):
                out["announcements"].insert(0, top)
    out["announcements"] = (out.get("announcements") or [])[:80]
    out["source"] = f"Official licensed CSE feed ({product}, {mode})"
    out["sourceUrl"] = "https://www.cse.lk/"
    out["asOf"] = validated["as_of"]
    out["fetchedAt"] = now_iso
    out["dataMode"] = mode
    out["feedProduct"] = product
    out["publishedAt"] = validated.get("published_at")
    if validated.get("market_status"):
        out["marketStatus"] = validated["market_status"]
        out.setdefault("market", {})["status"] = validated["market_status"]
    return out, {"companiesUpdated": updated, "historyPointsAdded": history_added, "corporateActionsAdded": added_actions, "corporateActionsReceived": len(actions)}


def _compact_text(n: float) -> str:
    a = abs(n)
    if a >= 1e12:
        return f"Rs {n / 1e12:.2f}T"
    if a >= 1e9:
        return f"Rs {n / 1e9:.2f}B"
    if a >= 1e6:
        return f"Rs {n / 1e6:.2f}M"
    return f"Rs {n:,.0f}"


def _write_universe_files(universe: dict, universe_path: Path, js_data_path: Path | None, header_source: str):
    tmp = universe_path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(universe, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, universe_path)
    if js_data_path is not None:
        js = (
            "/* Generated by CSE Alpha licensed feed sync — official CSE feed (" + header_source + ").\n"
            "   Snapshot: " + str(universe.get("asOf")) + " */\n"
            "window.CSE_DATA = " + json.dumps(universe, ensure_ascii=False, separators=(",", ":")) + ";\n"
            "window.CSE_DATA.getStock = function (ticker) {\n"
            "  return this.stocks.find(function (stock) { return stock.ticker === ticker; }) || null;\n"
            "};\n"
        )
        tmp_js = js_data_path.with_suffix(".js.tmp")
        with open(tmp_js, "w", encoding="utf-8") as fh:
            fh.write(js)
        os.replace(tmp_js, js_data_path)


def run_sync(db_path=None, universe_path=None, js_data_path=None, write_static: bool = True, now_iso: str | None = None) -> dict:
    """Fetch, validate, archive and merge the licensed CSE feed.

    On any error the last verified snapshot is left untouched and the failure is
    recorded in sync_logs. Returns a result dict; raises FeedNotConfigured /
    FeedError for the API layer.
    """
    from . import db as dbmod
    cfg = feed_config()
    if not cfg["configured"]:
        raise FeedNotConfigured(cfg["missing"])
    started = time.time()
    now_iso = now_iso or datetime.now(timezone.utc).isoformat()
    u_path = Path(universe_path or config.UNIVERSE_PATH)
    j_path = Path(js_data_path) if js_data_path else (Path(config.ROOT) / "js" / "data.js")
    dbmod.init_db(db_path)
    log_id = None
    with dbmod.db(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO sync_logs (run_at, kind, source, status, detail, records, error, duration_ms) VALUES (?,?,?,?,?,?,?,?)",
            (now_iso, "market", f"licensed-feed:{cfg['product']}", "running", "", 0, None, None),
        )
        log_id = cur.lastrowid
        dbmod.set_meta(conn, "feed_last_attempt_at", now_iso)
    try:
        payload = fetch_feed(cfg)
        with open(u_path, encoding="utf-8") as fh:
            universe = json.load(fh)
        validated = validate_feed_payload(payload, universe)
        if not validated["ok"]:
            raise FeedError("Payload validation failed: " + "; ".join(validated["errors"][:6]))
        merged, stats = merge_feed_payload(universe, validated, cfg["product"], now_iso)
        checksum = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
        detail = json.dumps({
            "asOf": validated["as_of"], "publishedAt": validated["published_at"],
            "companiesUpdated": stats["companiesUpdated"], "historyPointsAdded": stats["historyPointsAdded"],
            "corporateActionsAdded": stats["corporateActionsAdded"], "warnings": validated["warnings"][:10],
        }, ensure_ascii=False)
        duration_ms = int((time.time() - started) * 1000)
        with dbmod.db(db_path) as conn:
            conn.execute("BEGIN")
            try:
                conn.execute(
                    "INSERT INTO feed_snapshots (received_at, as_of, product, mode, checksum, status, payload_json) VALUES (?,?,?,?,?,?,?)",
                    (now_iso, validated["as_of"], cfg["product"], cfg["mode"], checksum, "accepted", json.dumps(payload, ensure_ascii=False)),
                )
                for item in validated["companies"]:
                    stock = next((s for s in merged["stocks"] if s["ticker"] == item["ticker"]), None)
                    if not stock:
                        continue
                    close_price = item["price"]
                    trade_date = str(validated["as_of"])[:10]
                    conn.execute(
                        "INSERT INTO price_history (ticker, trade_date, close, volume, turnover, market_cap, source, fetched_at) VALUES (?,?,?,?,?,?,?,?)\n"
                        "ON CONFLICT(ticker, trade_date) DO UPDATE SET close=excluded.close, volume=excluded.volume, turnover=excluded.turnover, market_cap=excluded.market_cap, source=excluded.source, fetched_at=excluded.fetched_at",
                        (item["ticker"], trade_date, close_price, item.get("volume"), item.get("turnover"), item.get("marketCap") or stock.get("marketCap"), f"licensed:{cfg['product']}", now_iso),
                    )
                for a in validated["corporateActions"]:
                    dedupe = hashlib.sha256(f"{a['ticker']}|{a['category']}|{a['date']}|{a['title']}".encode("utf-8")).hexdigest()
                    conn.execute(
                        "INSERT OR IGNORE INTO corporate_actions_sync (dedupe, ticker, category, action_date, title, url, detail, source, fetched_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (dedupe, a["ticker"], a["category"], a["date"], a["title"], a["url"], a["detail"], f"licensed:{cfg['product']}", now_iso),
                    )
                conn.execute("UPDATE sync_logs SET status='ok', detail=?, records=?, duration_ms=? WHERE id=?",
                             (detail, stats["companiesUpdated"], duration_ms, log_id))
                dbmod.set_meta(conn, "feed_last_success_at", now_iso)
                dbmod.set_meta(conn, "feed_last_product", cfg["product"])
                dbmod.set_meta(conn, "feed_last_as_of", str(validated["as_of"]))
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
        if write_static:
            _write_universe_files(merged, u_path, j_path, f"{cfg['product']} · {cfg['mode']}")
            cse_data.load_universe(force=True)
        return {"ok": True, "product": cfg["product"], "mode": cfg["mode"], "asOf": validated["as_of"], "syncedAt": now_iso, **stats, "warnings": validated["warnings"], "durationMs": duration_ms}
    except Exception as exc:
        duration_ms = int((time.time() - started) * 1000)
        msg = str(exc)[:800]
        with dbmod.db(db_path) as conn:
            conn.execute("UPDATE sync_logs SET status='error', error=?, duration_ms=? WHERE id=?", (msg, duration_ms, log_id))
        if isinstance(exc, FeedError):
            raise
        raise FeedError(msg) from exc


def recent_logs(conn, limit: int = 20) -> list[dict]:
    try:
        rows = conn.execute("SELECT id, run_at, kind, source, status, detail, records, error, duration_ms FROM sync_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]
    except Exception:
        return []
