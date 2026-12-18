#!/usr/bin/env python3
"""Simply CSE application server (Python standard library only).

Serves the existing static Simply CSE site and the CSE Alpha API:

  * static files: only index.html, css/, js/, assets/ (data/, alpha/, tools/,
    docs/, dotfiles and source files are never served)
  * market data:  last verified END-OF-DAY snapshot, or the authorised licensed
                  CSE feed when it is configured and acknowledged via env
  * fundamentals: validated annual-report facts with page citations
  * accounts:     PBKDF2 passwords, hashed HttpOnly session cookies, CSRF header
                  + origin check on mutations, per-user portfolios/history/uploads
  * security:     rate limits, security headers, body limits, parameterised SQL,
                  validation, audit log

Run:  python server.py            (CSE_ALPHA_HOST / CSE_ALPHA_PORT env, default 127.0.0.1:8000)
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import math
import mimetypes
import os
import posixpath
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
import urllib.parse
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from alpha import (  # noqa: E402
    chat as chatmod,
    config,
    cse_data,
    cse_feed,
    db as dbmod,
    documents,
    fundamentals as F,
    live_refresh,
    portfolio as P,
    reports,
    research,
    snapshot_refresh,
    status,
)

APP_NAME = "Simply CSE"
API_VERSION = "1.0"
SERVER_STARTED = datetime.now(timezone.utc)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
SESSION_COOKIE = "cse_alpha_session"
SESSION_DAYS = config.SESSION_DAYS
PBKDF2_ITERATIONS = 240_000
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 200

MAX_JSON_BYTES = 512 * 1024
MAX_DOCUMENT_BODY_BYTES = 44 * 1024 * 1024  # base64 of a 30 MB file + JSON overhead
MAX_DOCUMENT_BYTES = config.MAX_UPLOAD_BYTES
MAX_CHAT_CHARS = chatmod.MAX_MESSAGE_CHARS
MAX_HOLDINGS = P.MAX_HOLDINGS
MAX_HOLDINGS_BODY_BYTES = 256 * 1024

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,190}\.[A-Za-z]{2,24}$")
TICKER_PATH_RE = re.compile(r"^/api/research/([A-Za-z0-9.]{1,24})$")
COMPANY_PATH_RE = re.compile(r"^/api/company/([A-Za-z0-9.]{1,24})$")
REPORT_PATH_RE = re.compile(r"^/api/report/([A-Za-z0-9.]{1,24})\.pdf$")
UUID_RE = re.compile(r"^[a-f0-9]{8,40}$")

STATIC_ROOT_FILES = {"index.html"}
STATIC_DIRS = ("css", "js", "assets")
STATIC_EXT = {
    ".html", ".css", ".js", ".mjs", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".ico",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp4", ".webm", ".mp3", ".vtt", ".txt",
}

# Requests per window (seconds) per client IP per bucket.
RATE_LIMITS = {
    "api": (360, 60),
    "auth": (12, 300),
    "chat": (40, 60),
    "documents": (10, 600),
    "report": (60, 300),
    "admin": (20, 300),
}

ASSUMPTION_BOUNDS = {
    "risk_free_rate": (0.0, 0.30),
    "equity_risk_premium": (0.01, 0.15),
    "terminal_growth": (0.0, 0.08),
    "statutory_tax_rate": (0.0, 0.50),
    "holding_discount": (0.0, 0.40),
    "dcf_growth_override": (-0.15, 0.35),
    "dcf_wacc_override": (0.05, 0.40),
    "benchmark_pe_override": (3.0, 40.0),
    "benchmark_pb_override": (0.20, 10.0),
}


# ---------------------------------------------------------------------------
# Errors, responses, caches, rate limiting
# ---------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details=None, headers: dict | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.headers = headers or {}


class RawResponse:
    def __init__(self, data: bytes, content_type: str, headers: dict | None = None):
        self.data = data
        self.content_type = content_type
        self.headers = headers or {}


class RateLimiter:
    def __init__(self):
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}
        self._last_prune = time.monotonic()

    def check(self, key: str, limit: int, window: int) -> tuple[bool, float, int]:
        now = time.monotonic()
        with self._lock:
            if now - self._last_prune > 300:
                cutoff = now - 3600
                self._hits = {k: [t for t in v if t > cutoff] for k, v in self._hits.items() if any(t > cutoff for t in v)}
                self._last_prune = now
            bucket = [t for t in self._hits.get(key, []) if t > now - window]
            if len(bucket) >= limit:
                retry = max(1.0, window - (now - bucket[0]))
                self._hits[key] = bucket
                return False, retry, 0
            bucket.append(now)
            self._hits[key] = bucket
            return True, 0.0, max(0, limit - len(bucket))


_LIMITER = RateLimiter()
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_LOCK = threading.Lock()


def cached(key: str, ttl: float, producer):
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    value = producer()
    with _CACHE_LOCK:
        _CACHE[key] = (now + ttl, value)
    return value


def cache_clear():
    with _CACHE_LOCK:
        _CACHE.clear()


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------
def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _finite(v):
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _body_dict(raw: bytes, what: str = "request body") -> dict:
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ApiError(400, "invalid_json", f"The {what} must be valid UTF-8 JSON.")
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_json", f"The {what} must be a JSON object.")
    return data


def parse_cash(body: dict, field: str = "cash") -> float:
    v = body.get(field, 0)
    if v in (None, ""):
        return 0.0
    f = _finite(v)
    if f is None:
        raise ApiError(400, "validation_error", f"{field} must be a number.")
    if f < 0 or f > 1e15:
        raise ApiError(400, "validation_error", f"{field} must be between 0 and 1,000,000,000,000,000.")
    return f


def parse_holdings(body: dict) -> list:
    holdings = body.get("holdings", [])
    if holdings is None:
        return []
    if not isinstance(holdings, list):
        raise ApiError(400, "validation_error", "holdings must be a list of {ticker, quantity, avgPrice} objects.")
    if len(holdings) > MAX_HOLDINGS * 2:
        raise ApiError(400, "validation_error", f"Too many holding rows (limit {MAX_HOLDINGS * 2}).")
    return holdings


def validate_holdings_strict(raw) -> tuple[list[dict], list[str]]:
    """Strict validation for saving a user's server-side portfolio."""
    if not isinstance(raw, list):
        raise ApiError(400, "validation_error", "holdings must be a list.")
    if len(raw) > MAX_HOLDINGS:
        raise ApiError(400, "validation_error", f"A portfolio can hold at most {MAX_HOLDINGS} rows.")
    merged: dict[str, dict] = {}
    warnings: list[str] = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ApiError(400, "validation_error", f"Holding {i + 1} must be an object.")
        ticker = cse_data.resolve_ticker(item.get("ticker"))
        if not ticker:
            raise ApiError(400, "validation_error", f"Holding {i + 1}: unknown CSE ticker '{str(item.get('ticker'))[:24]}'.")
        qty = _finite(item.get("quantity", item.get("shares", item.get("qty"))))
        avg = _finite(item.get("avgPrice", item.get("avg_price", item.get("averagePrice", item.get("price")))))
        if qty is None or qty <= 0 or qty > 1e12:
            raise ApiError(400, "validation_error", f"Holding {i + 1} ({ticker}): quantity must be a positive number.")
        if avg is None or avg < 0 or avg > 1e9:
            raise ApiError(400, "validation_error", f"Holding {i + 1} ({ticker}): average purchase price must be zero or positive.")
        if ticker in merged:
            old = merged[ticker]
            total = old["quantity"] + qty
            old["avgPrice"] = (old["avgPrice"] * old["quantity"] + avg * qty) / total
            old["quantity"] = total
            warnings.append(f"{ticker}: duplicate rows were merged using weighted-average cost.")
        else:
            merged[ticker] = {"ticker": ticker, "quantity": qty, "avgPrice": avg}
    return list(merged.values()), warnings


def validate_assumptions(raw) -> dict:
    if raw in (None, {}):
        return {}
    if not isinstance(raw, dict):
        raise ApiError(400, "validation_error", "assumptions must be an object.")
    out: dict = {}
    for key, val in raw.items():
        if key == "forecast_years":
            f = _finite(val)
            if f is None or f != int(f) or not (3 <= int(f) <= 10):
                raise ApiError(400, "validation_error", "assumptions.forecast_years must be a whole number between 3 and 10.")
            out[key] = int(f)
            continue
        if key not in ASSUMPTION_BOUNDS:
            raise ApiError(400, "validation_error", f"Unknown assumption '{str(key)[:40]}'.")
        if val is None or val == "":
            if key in ("dcf_growth_override", "dcf_wacc_override", "benchmark_pe_override", "benchmark_pb_override"):
                out[key] = None
                continue
            raise ApiError(400, "validation_error", f"assumptions.{key} cannot be empty.")
        f = _finite(val)
        lo, hi = ASSUMPTION_BOUNDS[key]
        if f is None:
            raise ApiError(400, "validation_error", f"assumptions.{key} must be a number.")
        if not (lo <= f <= hi):
            raise ApiError(400, "validation_error", f"assumptions.{key} must be between {lo} and {hi}.")
        out[key] = f
    return out


def validate_sotp(raw) -> dict | None:
    if raw in (None, {}):
        return None
    if not isinstance(raw, dict):
        raise ApiError(400, "validation_error", "SOTP input must be an object.")
    segments = raw.get("segments")
    if segments is None or (isinstance(segments, list) and len(segments) == 0):
        return None
    if not isinstance(segments, list) or len(segments) > 12:
        raise ApiError(400, "validation_error", "SOTP supports between 1 and 12 segments.")
    clean = []
    for i, seg in enumerate(segments):
        if not isinstance(seg, dict):
            raise ApiError(400, "validation_error", f"SOTP segment {i + 1} must be an object.")
        val = _finite(seg.get("value_millions", seg.get("value")))
        mult = _finite(seg.get("multiple"))
        if val is None or val < 0 or val > 1e9:
            raise ApiError(400, "validation_error", f"SOTP segment {i + 1}: value (Rs millions) must be a non-negative number.")
        if mult is None or mult < 0 or mult > 40:
            raise ApiError(400, "validation_error", f"SOTP segment {i + 1}: multiple must be between 0 and 40.")
        clean.append({
            "name": str(seg.get("name") or f"Segment {i + 1}").strip()[:80],
            "metric": str(seg.get("metric") or "EBITDA").strip()[:40],
            "value_millions": val,
            "multiple": mult,
        })
    net_debt = raw.get("net_debt_millions", 0)
    nd = 0.0 if net_debt in (None, "") else _finite(net_debt)
    if nd is None or abs(nd) > 1e9:
        raise ApiError(400, "validation_error", "SOTP net debt (Rs millions) must be a number.")
    hd = raw.get("holding_discount")
    if hd not in (None, ""):
        hd = _finite(hd)
        if hd is None or not (0 <= hd <= 0.40):
            raise ApiError(400, "validation_error", "SOTP holding discount must be between 0 and 0.40 (40%).")
    else:
        hd = None
    out = {"segments": clean, "net_debt_millions": nd}
    if hd is not None:
        out["holding_discount"] = hd
    return out


def _clean_json(obj):
    """Recursively replace non-finite floats (NaN/Infinity) with None so the output is strict JSON."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {str(k): _clean_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_json(v) for v in obj]
    return obj


def get_client_ip(handler) -> str:
    if os.environ.get("CSE_ALPHA_TRUST_PROXY") == "1":
        fwd = handler.headers.get("X-Forwarded-For")
        if fwd:
            return fwd.split(",")[0].strip()[:64]
    return (handler.client_address[0] if handler.client_address else "unknown")[:64]


def ip_hash(ip: str) -> str:
    return hashlib.sha256(("cse-alpha|" + ip).encode("utf-8")).hexdigest()[:24]


# ---------------------------------------------------------------------------
# Accounts, passwords, sessions
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters))
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(conn, user_id: int, user_agent: str) -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    expires = now + timedelta(days=SESSION_DAYS)
    conn.execute(
        "INSERT INTO sessions (token_hash, user_id, created_at, expires_at, last_seen_at, user_agent) VALUES (?,?,?,?,?,?)",
        (token_hash(token), user_id, now.isoformat(), expires.isoformat(), now.isoformat(), (user_agent or "")[:255]),
    )
    return token, expires.isoformat()


def get_session_user(conn, token: str | None) -> dict | None:
    if not token or len(token) > 200:
        return None
    th = token_hash(token)
    row = conn.execute(
        "SELECT s.token_hash, s.expires_at, s.user_id, u.email, u.name, u.is_active, u.created_at "
        "FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash=?",
        (th,),
    ).fetchone()
    if not row:
        return None
    now = datetime.now(timezone.utc)
    try:
        exp = datetime.fromisoformat(row["expires_at"])
    except ValueError:
        exp = now - timedelta(seconds=1)
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp <= now or not row["is_active"]:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (th,))
        return None
    # touch last_seen at most once a minute to avoid needless writes
    try:
        conn.execute(
            "UPDATE sessions SET last_seen_at=? WHERE token_hash=? AND last_seen_at < ?",
            (now.isoformat(), th, (now - timedelta(seconds=60)).isoformat()),
        )
    except sqlite3.Error:
        pass
    return {"id": row["user_id"], "email": row["email"], "name": row["name"], "createdAt": row["created_at"]}


def session_cookie_header(token: str, max_age: int, secure: bool, same_site: str = "Lax") -> str:
    parts = [f"{SESSION_COOKIE}={token}", "Path=/", f"Max-Age={max_age}", "HttpOnly", f"SameSite={same_site}"]
    if secure:
        parts.append("Secure")
    return "; ".join(parts)


def parse_cookies(header: str | None) -> dict[str, str]:
    out: dict[str, str] = {}
    if not header:
        return out
    for chunk in header.split(";"):
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def ensure_default_portfolio(conn, user_id: int) -> int:
    row = conn.execute("SELECT id FROM portfolios WHERE user_id=? ORDER BY id LIMIT 1", (user_id,)).fetchone()
    if row:
        return int(row["id"])
    cur = conn.execute(
        "INSERT INTO portfolios (user_id, name, created_at, updated_at) VALUES (?,?,?,?)",
        (user_id, "My portfolio", utcnow(), utcnow()),
    )
    return int(cur.lastrowid)


def load_user_portfolio(conn, user_id: int) -> dict:
    pid = ensure_default_portfolio(conn, user_id)
    rows = conn.execute("SELECT ticker, quantity, avg_price, updated_at FROM holdings WHERE portfolio_id=? ORDER BY ticker", (pid,)).fetchall()
    st = conn.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (user_id,)).fetchone()
    cash = 0.0
    if st:
        try:
            cash = float((json.loads(st["settings_json"]) or {}).get("cash") or 0)
        except (ValueError, TypeError, json.JSONDecodeError):
            cash = 0.0
    updated = conn.execute("SELECT updated_at FROM portfolios WHERE id=?", (pid,)).fetchone()
    return {
        "holdings": [{"ticker": r["ticker"], "quantity": r["quantity"], "avgPrice": r["avg_price"]} for r in rows],
        "cash": cash,
        "updatedAt": updated["updated_at"] if updated else None,
    }


def save_user_portfolio(conn, user_id: int, holdings: list[dict], cash: float) -> dict:
    pid = ensure_default_portfolio(conn, user_id)
    now = utcnow()
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {r["ticker"] for r in conn.execute("SELECT ticker FROM holdings WHERE portfolio_id=?", (pid,)).fetchall()}
        keep = {h["ticker"] for h in holdings}
        for ticker in existing - keep:
            conn.execute("DELETE FROM holdings WHERE portfolio_id=? AND ticker=?", (pid, ticker))
        for h in holdings:
            conn.execute(
                "INSERT INTO holdings (portfolio_id, ticker, quantity, avg_price, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(portfolio_id, ticker) DO UPDATE SET quantity=excluded.quantity, avg_price=excluded.avg_price, updated_at=excluded.updated_at",
                (pid, h["ticker"], h["quantity"], h["avgPrice"], now),
            )
        conn.execute("UPDATE portfolios SET updated_at=? WHERE id=?", (now, pid))
        conn.execute(
            "INSERT INTO user_settings (user_id, settings_json, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET settings_json=excluded.settings_json, updated_at=excluded.updated_at",
            (user_id, json.dumps({"cash": cash}), now),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return {"holdings": holdings, "cash": cash, "updatedAt": now}


def record_history(conn, user_id: int | None, ip: str, entity_type: str, entity_id: str | None, title: str, summary: dict | None = None):
    conn.execute(
        "INSERT INTO research_history (user_id, ip_hash, entity_type, entity_id, title, summary_json, created_at) VALUES (?,?,?,?,?,?,?)",
        (user_id, ip_hash(ip), entity_type, entity_id, (title or "")[:200], json.dumps(summary or {}, ensure_ascii=False, default=str)[:4000], utcnow()),
    )


def cleanup_expired_sessions():
    try:
        with dbmod.db() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (utcnow(),))
    except sqlite3.Error:
        pass


# ---------------------------------------------------------------------------
# Boot helpers
# ---------------------------------------------------------------------------
def bootstrap_fundamentals() -> int:
    payload = None
    try:
        with open(config.FUNDAMENTALS_PATH, encoding="utf-8") as fh:
            payload = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[boot] fundamentals file not loaded: {exc}", file=sys.stderr)
        payload = None
    n = 0
    if payload:
        try:
            n = dbmod.sync_fundamentals(payload)
        except Exception as exc:  # pragma: no cover - defensive boot path
            print(f"[boot] fundamentals sync failed: {exc}", file=sys.stderr)
    try:
        F.load_fundamentals(force=True)
    except Exception as exc:
        print(f"[boot] fundamentals reload failed: {exc}", file=sys.stderr)
    with dbmod.db() as conn:
        conn.execute(
            "INSERT INTO sync_logs (run_at, kind, source, status, detail, records, error, duration_ms) VALUES (?,?,?,?,?,?,?,?)",
            (utcnow(), "fundamentals", "data/alpha/fundamentals.json", "ok" if payload else "error",
             json.dumps({"coveredCompanies": n}), n, None if payload else "fundamentals file unavailable", 0),
        )
    return n


def feed_scheduler_loop(interval_minutes: int):
    while True:
        time.sleep(max(60, interval_minutes * 60))
        try:
            cfg = cse_feed.feed_config()
            if not cfg["configured"]:
                continue
            res = cse_feed.run_sync(db_path=config.DB_PATH)
            cache_clear()
            with dbmod.db() as conn:
                dbmod.audit(conn, None, "feed.sync.scheduled", json.dumps({"product": res.get("product"), "asOf": res.get("asOf")}), "scheduler")
        except Exception as exc:  # keep the scheduler alive
            print(f"[feed-scheduler] sync failed: {exc}", file=sys.stderr)


def start_scheduler_if_configured():
    raw = os.environ.get("CSE_SYNC_INTERVAL_MINUTES", "0").strip()
    try:
        minutes = int(raw or "0")
    except ValueError:
        minutes = 0
    if minutes >= 5 and cse_feed.feed_config()["configured"]:
        t = threading.Thread(target=feed_scheduler_loop, args=(minutes,), name="cse-feed-scheduler", daemon=True)
        t.start()
        return minutes
    return 0


# ---------------------------------------------------------------------------
# API routing
# ---------------------------------------------------------------------------
class Api:
    """Per-request API context."""

    def __init__(self, handler, method: str, path: str, query: dict, raw_body: bytes, ip: str):
        self.h = handler
        self.method = method
        self.path = path
        self.query = query
        self.raw_body = raw_body
        self.ip = ip
        self.conn = None
        self.user: dict | None = None
        self.set_cookies: list[str] = []
        self.extra_headers: dict[str, str] = {}
        self.audit_actions: list[tuple] = []

    # -- context ------------------------------------------------------------
    def db(self):
        if self.conn is None:
            self.conn = dbmod.connect()
        return self.conn

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            finally:
                self.conn = None

    def resolve_user(self) -> dict | None:
        if self.user is not None:
            return self.user
        cookies = parse_cookies(self.h.headers.get("Cookie"))
        token = cookies.get(SESSION_COOKIE)
        if not token:
            return None
        self.user = get_session_user(self.db(), token)
        return self.user

    def require_user(self) -> dict:
        u = self.resolve_user()
        if not u:
            raise ApiError(401, "unauthorized", "Sign in to your Simply CSE account to use this feature.")
        return u

    def body(self, max_bytes: int = MAX_JSON_BYTES) -> dict:
        if len(self.raw_body) > max_bytes:
            raise ApiError(413, "payload_too_large", "Request body is too large.")
        return _body_dict(self.raw_body)

    def audit(self, action: str, detail="", user_id="__current__"):
        uid = (self.user or {}).get("id") if user_id == "__current__" else user_id
        try:
            dbmod.audit(self.db(), uid, action, detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False, default=str), self.ip)
        except Exception:
            pass

    def record_history(self, entity_type: str, entity_id: str | None, title: str, summary: dict | None = None):
        u = self.resolve_user()
        if not u:
            return
        try:
            record_history(self.db(), u["id"], self.ip, entity_type, entity_id, title, summary)
        except sqlite3.Error:
            pass

    # -- dispatch -----------------------------------------------------------
    def handle(self):
        m, p = self.method, self.path
        # Static-ish API endpoints
        if m == "GET" and p == "/api/health":
            return self.health()
        if m == "GET" and p == "/api/status":
            return self.status()
        if m == "GET" and p == "/api/market":
            return self.market()
        if m == "GET" and p == "/api/coverage":
            return self.coverage()
        if m == "GET" and p == "/api/rankings":
            return self.rankings()
        if m == "GET" and p == "/api/dividends":
            return self.dividends()
        if m == "GET" and p == "/api/screener":
            return self.screener()

        # Full company detail (lazy-loaded by the company page)
        mm = COMPANY_PATH_RE.match(p)
        if mm:
            if m != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET.")
            return self.company(cse_data.resolve_ticker(mm.group(1)) or mm.group(1))

        # Research
        mm = TICKER_PATH_RE.match(p)
        if mm:
            if m not in ("GET", "POST"):
                raise ApiError(405, "method_not_allowed", "Use GET or POST.")
            return self.research(cse_data.resolve_ticker(mm.group(1)) or mm.group(1))

        # Research report PDF
        mm = REPORT_PATH_RE.match(p)
        if mm:
            if m not in ("GET", "POST"):
                raise ApiError(405, "method_not_allowed", "Use GET or POST.")
            return self.research_pdf(cse_data.resolve_ticker(mm.group(1)) or mm.group(1))

        # Portfolio (stateless calculators)
        if p.startswith("/api/portfolio/"):
            if m != "POST":
                raise ApiError(405, "method_not_allowed", "Use POST.")
            action = p[len("/api/portfolio/"):]
            if action == "analyse":
                return self.portfolio_analyse()
            if action == "allocate":
                return self.portfolio_allocate()
            if action == "margin":
                return self.portfolio_margin()
            if action == "report":
                return self.portfolio_report()

        # Auth
        if p.startswith("/api/auth/"):
            action = p[len("/api/auth/"):]
            if action == "register" and m == "POST":
                return self.auth_register()
            if action == "login" and m == "POST":
                return self.auth_login()
            if action == "logout" and m == "POST":
                return self.auth_logout()
            if action == "me" and m == "GET":
                return self.auth_me()

        # Chat
        if p == "/api/chat":
            if m != "POST":
                raise ApiError(405, "method_not_allowed", "Use POST.")
            return self.chat_answer()
        if p == "/api/chat/sessions":
            if m != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET.")
            return self.chat_sessions()
        if p.startswith("/api/chat/sessions/"):
            sid = p[len("/api/chat/sessions/"):]
            if not UUID_RE.match(sid):
                raise ApiError(404, "not_found", "Chat session not found.")
            if m != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET.")
            return self.chat_session_detail(sid)

        # Documents
        if p == "/api/documents/analyse":
            if m != "POST":
                raise ApiError(405, "method_not_allowed", "Use POST.")
            return self.documents_analyse()
        if p == "/api/documents":
            if m != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET.")
            return self.documents_list()
        if p.startswith("/api/documents/"):
            did = p[len("/api/documents/"):]
            if not UUID_RE.match(did):
                raise ApiError(404, "not_found", "Document not found.")
            if m != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET.")
            return self.documents_get(did)

        # Me
        if p == "/api/me/portfolio":
            if m == "GET":
                return self.me_portfolio_get()
            if m == "PUT":
                return self.me_portfolio_put()
            raise ApiError(405, "method_not_allowed", "Use GET or PUT.")
        if p == "/api/me/history":
            if m != "GET":
                raise ApiError(405, "method_not_allowed", "Use GET.")
            return self.me_history()

        # Admin
        if p.startswith("/api/admin/"):
            return self.admin(p[len("/api/admin/"):])

        raise ApiError(404, "not_found", "API endpoint not found.")

    # -- public endpoints ---------------------------------------------------
    def health(self):
        cov = F.coverage_summary()
        feed = cse_feed.feed_status()
        return {
            "status": "ok", "app": APP_NAME, "apiVersion": API_VERSION, "time": utcnow(),
            "startedAt": SERVER_STARTED.isoformat(),
            "fundamentals": {"coveredStocks": cov.get("coveredStocks"), "totalStocks": cov.get("totalStocks")},
            "feed": {"state": feed.get("state"), "configured": feed.get("configured")},
            "llmEnabled": chatmod.llm_config()["enabled"],
        }

    def status(self):
        st = status.status_for_client()
        cov = F.coverage_summary()
        llm = chatmod.llm_config()
        return {
            **st,
            "serverTime": utcnow(),
            "coverage": cov,
            "llm": chatmod.llm_status(),
            "capabilities": {
                "accounts": True, "serverPortfolios": True, "documents": True,
                "documentsRequireAuth": True, "pdfReports": True,
                "llm": llm["enabled"], "licensedFeedConfigured": bool(st.get("licensedFeed", {}).get("configured")),
                "aiMode": "deterministic+optional_llm_wording" if llm["enabled"] else "deterministic",
            },
            "disclaimer": chatmod.ASSISTANT_DISCLAIMER,
        }

    def market(self):
        """Market overview used by the frontend: live indices/status plus the
        complete stock, sector, movers and heatmap payload from the server."""
        overview = cse_data.market_overview()
        live = live_refresh.public_status()
        stock_as_of = overview.get("stockDataAsOf") or overview.get("snapshotAsOf")
        live_as_of = live.get("asOf") or stock_as_of
        market_status = live.get("marketStatus") or overview.get("marketStatus")
        market_payload = dict(overview.get("market") or {})
        if market_status:
            market_payload["status"] = market_status
        market_payload["marketOpen"] = bool(live.get("marketOpen"))
        overview.update({
            "source": live["source"],
            "asOf": live_as_of,
            "indexAsOf": live_as_of,
            "lastUpdated": live["lastUpdated"],
            "marketStatus": market_status,
            "marketOpen": bool(live.get("marketOpen")),
            "stockDataAsOf": stock_as_of,
            "stockSource": "snapshot",
            "market": market_payload,
            "live": live,
        })
        return overview

    def coverage(self):
        data = cached("coverage", 30, lambda: {
            "summary": F.coverage_summary(),
            "companies": research.list_covered(),
        })
        return data

    def rankings(self):
        kind = (self.query.get("kind") or "alpha").lower()
        if kind not in ("alpha", "value", "quality", "lowpe", "dividend"):
            raise ApiError(400, "validation_error", "kind must be one of alpha, value, quality, lowpe, dividend.")
        sector = (self.query.get("sector") or "").strip()[:80] or None
        try:
            limit = int(self.query.get("limit") or 25)
        except ValueError:
            raise ApiError(400, "validation_error", "limit must be an integer between 1 and 100.")
        limit = max(1, min(100, limit))

        def produce():
            return research.rankings(kind, sector, limit)

        return cached(f"rankings:{kind}:{sector}:{limit}", 30, produce)

    def dividends(self):
        return cached("dividends", 30, research.dividends_table)

    def screener(self):
        return cached("screener", 30, research.screener_universe)

    def company(self, ticker: str):
        detail = cse_data.stock_detail(ticker)
        if not detail:
            raise ApiError(404, "not_found", "Unknown CSE ticker.")
        return detail

    # -- research -----------------------------------------------------------
    def research(self, ticker: str):
        resolved = cse_data.resolve_ticker(ticker)
        if not resolved:
            raise ApiError(404, "not_found", "Unknown CSE ticker.")
        if self.method == "GET":
            a = research.analyse(resolved)
        else:
            body = self.body()
            assumptions = validate_assumptions(body.get("assumptions"))
            sotp_raw = body.get("sotp", body.get("sotpInput"))
            sotp = validate_sotp(sotp_raw)
            a = research.analyse(resolved, assumptions=assumptions, sotp_input=sotp)
        if a is None:
            raise ApiError(404, "not_found", "Unknown CSE ticker.")
        self.record_history("stock", resolved, f"{a.get('name') or resolved} research", {"score": (a.get("score") or {}).get("score")})
        return a

    def research_pdf(self, ticker: str):
        resolved = cse_data.resolve_ticker(ticker)
        if not resolved:
            raise ApiError(404, "not_found", "Unknown CSE ticker.")
        assumptions, sotp = None, None
        if self.method == "POST":
            body = self.body()
            assumptions = validate_assumptions(body.get("assumptions"))
            sotp = validate_sotp(body.get("sotp", body.get("sotpInput")))
        pdf, filename = reports.research_report(resolved, assumptions=assumptions, sotp_input=sotp)
        self.record_history("report", resolved, f"{resolved.split('.')[0]} research report PDF", {"bytes": len(pdf)})
        if self.user:
            self.audit("report.generate", f"research:{resolved}")
        return RawResponse(pdf, "application/pdf", {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        })

    # -- portfolio calculators ---------------------------------------------
    def portfolio_analyse(self):
        body = self.body(MAX_HOLDINGS_BODY_BYTES)
        holdings = parse_holdings(body)
        cash = parse_cash(body)
        return P.analyse_portfolio(holdings, cash)

    def portfolio_allocate(self):
        body = self.body(MAX_HOLDINGS_BODY_BYTES)
        holdings = parse_holdings(body)
        profile = str(body.get("riskProfile") or "balanced").lower()
        mode = str(body.get("mode") or "fresh").lower()
        include = body.get("include") or []
        exclude = body.get("exclude") or []
        if not isinstance(include, list) or not isinstance(exclude, list) or len(include) > 50 or len(exclude) > 50:
            raise ApiError(400, "validation_error", "include/exclude must be lists of at most 50 tickers.")
        try:
            res = P.allocate(
                holdings=holdings, amount=body.get("amount"), risk_profile=profile, mode=mode,
                include=include, exclude=exclude, max_positions=body.get("maxPositions"),
            )
        except ValueError as exc:
            raise ApiError(400, "validation_error", str(exc))
        return res

    def portfolio_margin(self):
        body = self.body(MAX_HOLDINGS_BODY_BYTES)
        holdings = parse_holdings(body)
        cash = parse_cash(body)
        def num(name, default):
            v = body.get(name, default)
            if v in (None, ""):
                return default
            f = _finite(v)
            if f is None:
                raise ApiError(400, "validation_error", f"{name} must be a number.")
            return f
        loan = num("loanAmount", 0.0)
        rate = num("annualRate", 0.12)
        maint = num("maintenancePct", 0.25)
        stress = body.get("stress")
        if stress is not None:
            if not isinstance(stress, list) or len(stress) > 8:
                raise ApiError(400, "validation_error", "stress must be a list of at most 8 negative percentage shocks (e.g. -0.10).")
            clean = []
            for s in stress:
                f = _finite(s)
                if f is None or not (-0.9 <= f < 0):
                    raise ApiError(400, "validation_error", "Each stress shock must be a number between -0.90 and -0.001 (e.g. -0.10 for a 10% fall).")
                clean.append(f)
            stress = clean
        return P.margin_analysis(holdings, cash, loan, rate, maint, stress)

    def portfolio_report(self):
        body = self.body(MAX_HOLDINGS_BODY_BYTES)
        holdings = parse_holdings(body)
        cash = parse_cash(body)
        allocation = None
        margin = None
        if body.get("includeAllocation"):
            try:
                allocation = P.allocate(
                    holdings=holdings, amount=body.get("amount"), risk_profile=str(body.get("riskProfile") or "balanced").lower(),
                    mode=str(body.get("mode") or "fresh").lower(),
                )
            except ValueError as exc:
                raise ApiError(400, "validation_error", str(exc))
        if body.get("includeMargin"):
            def num(name, default):
                v = body.get(name, default)
                if v in (None, ""):
                    return default
                f = _finite(v)
                if f is None:
                    raise ApiError(400, "validation_error", f"{name} must be a number.")
                return f
            margin = P.margin_analysis(holdings, cash, num("loanAmount", 0.0), num("annualRate", 0.12), num("maintenancePct", 0.25))
        pdf, filename = reports.portfolio_report(holdings, cash, allocation=allocation, margin=margin)
        if self.user:
            self.audit("report.generate", "portfolio")
        return RawResponse(pdf, "application/pdf", {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        })

    # -- auth ---------------------------------------------------------------
    def _secure_cookies(self) -> bool:
        if os.environ.get("CSE_ALPHA_SECURE_COOKIES") == "1":
            return True
        proto = self.h.headers.get("X-Forwarded-Proto", "")
        return proto.lower() == "https"

    def _cookie_same_site(self) -> str:
        # Cross-site API calls (Workers frontend -> Render backend) need SameSite=None; Secure.
        return "None" if getattr(self.h, "_cors_origin", None) else "Lax"

    def _start_session(self, conn, user_id: int):
        token, _ = create_session(conn, user_id, self.h.headers.get("User-Agent", ""))
        self.set_cookies.append(session_cookie_header(token, SESSION_DAYS * 86400, self._secure_cookies(), self._cookie_same_site()))

    def auth_register(self):
        body = self.body()
        email = str(body.get("email") or "").strip().lower()
        name = re.sub(r"\s+", " ", str(body.get("name") or "").strip())
        password = body.get("password")
        if not EMAIL_RE.match(email) or len(email) > 200:
            raise ApiError(400, "validation_error", "Enter a valid email address.")
        if len(name) < 1 or len(name) > 80:
            name = email.split("@")[0][:80]
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
            raise ApiError(400, "validation_error", f"Password must be at least {MIN_PASSWORD_LEN} characters.")
        if len(password) > MAX_PASSWORD_LEN:
            raise ApiError(400, "validation_error", "Password is too long.")
        conn = self.db()
        pw_hash = hash_password(password)
        now = utcnow()
        try:
            cur = conn.execute(
                "INSERT INTO users (email, name, password_hash, created_at, last_login_at) VALUES (?,?,?,?,?)",
                (email, name, pw_hash, now, now),
            )
            user_id = int(cur.lastrowid)
        except sqlite3.IntegrityError:
            raise ApiError(409, "email_taken", "An account with this email already exists. Sign in instead.")
        ensure_default_portfolio(conn, user_id)
        self._start_session(conn, user_id)
        self.user = {"id": user_id, "email": email, "name": name, "createdAt": now}
        self.audit("auth.register", f"user:{user_id}")
        port = load_user_portfolio(conn, user_id)
        return {"user": self.user, "portfolio": port}

    def auth_login(self):
        body = self.body()
        email = str(body.get("email") or "").strip().lower()
        password = body.get("password")
        if not email or not isinstance(password, str) or not password or len(password) > MAX_PASSWORD_LEN:
            raise ApiError(400, "validation_error", "Enter your email and password.")
        conn = self.db()
        row = conn.execute("SELECT id, email, name, password_hash, is_active, created_at FROM users WHERE email=?", (email,)).fetchone()
        ok = bool(row and row["is_active"] and verify_password(password, row["password_hash"]))
        if not ok:
            # constant-ish response time for unknown accounts
            if not row:
                verify_password(password, "pbkdf2_sha256$1$00$00")
            self.audit("auth.login.failed", f"email:{email[:80]}", user_id=None)
            raise ApiError(401, "invalid_credentials", "Incorrect email or password.")
        user_id = int(row["id"])
        conn.execute("UPDATE users SET last_login_at=? WHERE id=?", (utcnow(), user_id))
        # rotate session on login
        self._start_session(conn, user_id)
        self.user = {"id": user_id, "email": row["email"], "name": row["name"], "createdAt": row["created_at"]}
        self.audit("auth.login", f"user:{user_id}")
        return {"user": self.user, "portfolio": load_user_portfolio(conn, user_id)}

    def auth_logout(self):
        cookies = parse_cookies(self.h.headers.get("Cookie"))
        token = cookies.get(SESSION_COOKIE)
        conn = self.db()
        if token:
            u = get_session_user(conn, token)
            conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash(token),))
            if u:
                dbmod.audit(conn, u["id"], "auth.logout", "", self.ip)
        self.set_cookies.append(session_cookie_header("", 0, self._secure_cookies(), self._cookie_same_site()))
        return {"loggedOut": True}

    def auth_me(self):
        u = self.resolve_user()
        if not u:
            return {"user": None, "portfolio": None}
        port = load_user_portfolio(self.db(), u["id"])
        return {"user": u, "portfolio": port}

    # -- chat ---------------------------------------------------------------
    def _chat_portfolio(self, body: dict) -> dict | None:
        if "portfolio" in body and body["portfolio"] is not None:
            p = body["portfolio"]
            if not isinstance(p, dict):
                raise ApiError(400, "validation_error", "portfolio must be an object with holdings and cash.")
            if len(json.dumps(p, default=str)) > 200_000:
                raise ApiError(413, "payload_too_large", "portfolio payload is too large.")
            cash = parse_cash(p)
            return {"holdings": parse_holdings(p), "cash": cash}
        u = self.resolve_user()
        if u:
            try:
                stored = load_user_portfolio(self.db(), u["id"])
                if stored["holdings"]:
                    return {"holdings": stored["holdings"], "cash": stored["cash"]}
            except sqlite3.Error:
                pass
        return None

    def chat_answer(self):
        body = self.body()
        message = body.get("message")
        if not isinstance(message, str) or not message.strip():
            raise ApiError(400, "validation_error", "Message cannot be empty.")
        message = message.strip()
        if len(message) > MAX_CHAT_CHARS:
            raise ApiError(400, "validation_error", f"Message is too long (maximum {MAX_CHAT_CHARS} characters).")
        portfolio = self._chat_portfolio(body)
        session_id = body.get("sessionId")
        user = self.resolve_user()
        sid = None
        if user:
            conn = self.db()
            if session_id is not None:
                if not isinstance(session_id, str) or not UUID_RE.match(session_id):
                    raise ApiError(404, "not_found", "Chat session not found.")
                row = conn.execute("SELECT id FROM chat_sessions WHERE id=? AND user_id=?", (session_id, user["id"])).fetchone()
                if not row:
                    raise ApiError(404, "not_found", "Chat session not found.")
                sid = session_id
            else:
                sid = uuid.uuid4().hex[:24]
                now = utcnow()
                conn.execute(
                    "INSERT INTO chat_sessions (id, user_id, title, created_at, updated_at) VALUES (?,?,?,?,?)",
                    (sid, user["id"], message[:80], now, now),
                )
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, blocks_json, created_at) VALUES (?,?,?,?,?)",
                (sid, "user", message[:MAX_CHAT_CHARS], None, utcnow()),
            )
        result = chatmod.answer(message, portfolio, use_llm=True)
        result["sessionId"] = sid
        result["portfolioUsed"] = bool(portfolio and portfolio.get("holdings"))
        if user and sid:
            stored = {k: v for k, v in result.items() if k not in ("text", "sessionId", "portfolioUsed")}
            conn = self.db()
            conn.execute(
                "INSERT INTO chat_messages (session_id, role, content, blocks_json, created_at) VALUES (?,?,?,?,?)",
                (sid, "assistant", result.get("text") or "", json.dumps(stored, ensure_ascii=False, default=str), utcnow()),
            )
            conn.execute("UPDATE chat_sessions SET updated_at=? WHERE id=?", (utcnow(), sid))
        return result

    def chat_sessions(self):
        user = self.require_user()
        rows = self.db().execute(
            "SELECT s.id, s.title, s.created_at, s.updated_at, "
            "(SELECT COUNT(*) FROM chat_messages m WHERE m.session_id = s.id) AS message_count "
            "FROM chat_sessions s WHERE s.user_id=? ORDER BY s.updated_at DESC LIMIT 50",
            (user["id"],),
        ).fetchall()
        return {"sessions": [dict(r) for r in rows]}

    def chat_session_detail(self, sid: str):
        user = self.require_user()
        conn = self.db()
        srow = conn.execute("SELECT id, title, created_at, updated_at FROM chat_sessions WHERE id=? AND user_id=?", (sid, user["id"])).fetchone()
        if not srow:
            raise ApiError(404, "not_found", "Chat session not found.")
        msgs = conn.execute("SELECT id, role, content, blocks_json, created_at FROM chat_messages WHERE session_id=? ORDER BY id", (sid,)).fetchall()
        out = []
        for m in msgs:
            item = {"id": m["id"], "role": m["role"], "content": m["content"], "createdAt": m["created_at"]}
            if m["blocks_json"]:
                try:
                    item["meta"] = json.loads(m["blocks_json"])
                except json.JSONDecodeError:
                    item["meta"] = None
            out.append(item)
        return {"session": dict(srow), "messages": out}

    # -- documents ----------------------------------------------------------
    def documents_analyse(self):
        user = self.require_user()
        ok, retry, _ = _LIMITER.check("documents:" + str(user["id"]), *RATE_LIMITS["documents"])
        if not ok:
            raise ApiError(429, "rate_limited", "Document analysis limit reached. Try again later.", headers={"Retry-After": str(int(retry) + 1)})
        if len(self.raw_body) > MAX_DOCUMENT_BODY_BYTES:
            raise ApiError(413, "payload_too_large", "The uploaded file is too large (maximum 30 MB).")
        body = self.body(MAX_DOCUMENT_BODY_BYTES)
        filename = str(body.get("filename") or "").strip()
        if not filename or len(filename) > 200:
            raise ApiError(400, "validation_error", "filename is required.")
        filename = Path(filename.replace("\\", "/")).name
        ext = Path(filename).suffix.lower()
        if ext not in documents.ALLOWED_EXT:
            raise ApiError(415, "unsupported_media", f"Unsupported file type '{ext or 'unknown'}'. Allowed: {', '.join(sorted(documents.ALLOWED_EXT))}.")
        b64 = body.get("contentBase64", body.get("content_base64"))
        if not isinstance(b64, str) or not b64.strip():
            raise ApiError(400, "validation_error", "contentBase64 is required.")
        b64 = b64.strip()
        if b64.startswith("data:") and "," in b64:
            b64 = b64.split(",", 1)[1]
        if len(b64) > MAX_DOCUMENT_BYTES * 4 // 3 + 16:
            raise ApiError(413, "payload_too_large", "The uploaded file is too large (maximum 30 MB).")
        try:
            data = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            raise ApiError(400, "invalid_base64", "contentBase64 is not valid base64 data.")
        if not data:
            raise ApiError(400, "validation_error", "The uploaded file is empty.")
        if len(data) > MAX_DOCUMENT_BYTES:
            raise ApiError(413, "payload_too_large", "The uploaded file is too large (maximum 30 MB).")
        ticker = body.get("ticker")
        if ticker is not None and not isinstance(ticker, str):
            raise ApiError(400, "validation_error", "ticker must be a string.")
        ticker = (ticker or "").strip()[:24] or None
        if ticker and not cse_data.resolve_ticker(ticker):
            raise ApiError(400, "validation_error", "Unknown CSE ticker for document linking.")
        try:
            result = documents.analyse_document(filename, data, ticker)
        except documents.DocumentError as exc:
            raise ApiError(422, "document_unreadable", str(exc))
        uid = uuid.uuid4().hex[:24]
        now = utcnow()
        user_dir = config.UPLOAD_DIR / f"user_{user['id']}"
        user_dir.mkdir(parents=True, exist_ok=True)
        stored_path = user_dir / f"{uid}{ext}"
        stored_path.write_bytes(data)
        summary = {
            "classification": result.get("classification"), "ticker": result.get("ticker"),
            "format": result.get("format"), "totalPages": result.get("totalPages"),
            "chars": result.get("chars"), "stats": result.get("stats"),
            "comparisonSummary": result.get("comparisonSummary"), "generatedAt": result.get("generatedAt"),
        }
        conn = self.db()
        conn.execute(
            "INSERT INTO uploads (id, user_id, filename, kind, ticker, size_bytes, pages, status, summary_json, extracted_json, path, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (uid, user["id"], filename, (result.get("classification") or {}).get("kind") or "other", result.get("ticker"),
             len(data), result.get("totalPages"), "analysed", json.dumps(summary, ensure_ascii=False, default=str),
             json.dumps(result, ensure_ascii=False, default=str), str(stored_path), now),
        )
        self.audit("documents.analyse", f"upload:{uid} file:{filename[:80]} ticker:{result.get('ticker') or '-'} bytes:{len(data)}")
        self.record_history("document", uid, f"Document analysis: {filename[:100]}", {"ticker": result.get("ticker"), "kind": (result.get("classification") or {}).get("kind")})
        return {**result, "uploadId": uid, "storedAt": now}

    def documents_list(self):
        user = self.require_user()
        rows = self.db().execute(
            "SELECT id, filename, kind, ticker, size_bytes, pages, status, summary_json, created_at FROM uploads WHERE user_id=? ORDER BY created_at DESC LIMIT 100",
            (user["id"],),
        ).fetchall()
        out = []
        for r in rows:
            item = {k: r[k] for k in ("id", "filename", "kind", "ticker", "size_bytes", "pages", "status", "created_at")}
            try:
                item["summary"] = json.loads(r["summary_json"]) if r["summary_json"] else None
            except json.JSONDecodeError:
                item["summary"] = None
            out.append(item)
        return {"documents": out}

    def documents_get(self, did: str):
        user = self.require_user()
        row = self.db().execute(
            "SELECT id, filename, kind, ticker, size_bytes, pages, status, extracted_json, created_at FROM uploads WHERE id=? AND user_id=?",
            (did, user["id"]),
        ).fetchone()
        if not row:
            raise ApiError(404, "not_found", "Document not found.")
        try:
            extracted = json.loads(row["extracted_json"]) if row["extracted_json"] else None
        except json.JSONDecodeError:
            extracted = None
        return {
            "id": row["id"], "filename": row["filename"], "kind": row["kind"], "ticker": row["ticker"],
            "sizeBytes": row["size_bytes"], "pages": row["pages"], "status": row["status"],
            "createdAt": row["created_at"], "analysis": extracted,
        }

    # -- me -----------------------------------------------------------------
    def me_portfolio_get(self):
        user = self.require_user()
        port = load_user_portfolio(self.db(), user["id"])
        return port

    def me_portfolio_put(self):
        user = self.require_user()
        body = self.body(MAX_HOLDINGS_BODY_BYTES)
        if "holdings" not in body:
            raise ApiError(400, "validation_error", "holdings is required (send an empty list to clear the portfolio).")
        holdings, warnings = validate_holdings_strict(body.get("holdings"))
        cash = parse_cash(body)
        saved = save_user_portfolio(self.db(), user["id"], holdings, cash)
        self.audit("portfolio.update", f"holdings:{len(holdings)} cash:{cash:.2f}")
        return {**saved, "warnings": warnings}

    def me_history(self):
        user = self.require_user()
        try:
            limit = int(self.query.get("limit") or 20)
        except ValueError:
            limit = 20
        limit = max(1, min(50, limit))
        rows = self.db().execute(
            "SELECT id, entity_type, entity_id, title, summary_json, created_at FROM research_history WHERE user_id=? ORDER BY id DESC LIMIT ?",
            (user["id"], limit),
        ).fetchall()
        out = []
        for r in rows:
            item = {k: r[k] for k in ("id", "entity_type", "entity_id", "title", "created_at")}
            try:
                item["summary"] = json.loads(r["summary_json"]) if r["summary_json"] else None
            except json.JSONDecodeError:
                item["summary"] = None
            out.append(item)
        return {"history": out}

    # -- admin --------------------------------------------------------------
    def _check_admin(self):
        token = os.environ.get("CSE_ALPHA_ADMIN_TOKEN", "").strip()
        if len(token) < 16:
            raise ApiError(503, "admin_disabled", "Admin endpoints are disabled. Set CSE_ALPHA_ADMIN_TOKEN (16+ characters) on the server to enable them.")
        supplied = self.h.headers.get("X-Admin-Token", "")
        if not supplied or not hmac.compare_digest(supplied.strip(), token):
            raise ApiError(401, "unauthorized", "Invalid admin token.")

    def admin(self, action: str):
        self._check_admin()
        if action == "feed/sync" and self.method == "POST":
            try:
                res = cse_feed.run_sync()
            except cse_feed.FeedNotConfigured as exc:
                raise ApiError(409, "feed_not_configured", "The authorised CSE feed is not configured. Set the feed credentials and acknowledgements first.", details={"missing": getattr(exc, "missing", None) or str(exc)})
            except cse_feed.FeedError as exc:
                self.audit("feed.sync.failed", str(exc)[:500], user_id=None)
                raise ApiError(502, "feed_error", f"Feed synchronisation failed; the previous snapshot was preserved. {str(exc)[:300]}")
            cache_clear()
            self.audit("feed.sync", json.dumps({k: res.get(k) for k in ("product", "mode", "asOf", "companiesUpdated", "historyPointsAdded")}), user_id=None)
            return res
        if action == "feed/logs" and self.method == "GET":
            with dbmod.db() as conn:
                return {"logs": cse_feed.recent_logs(conn, 25), "feed": cse_feed.feed_status(conn)}
        if action == "fundamentals/sync" and self.method == "POST":
            try:
                with open(config.FUNDAMENTALS_PATH, encoding="utf-8") as fh:
                    payload = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                raise ApiError(500, "fundamentals_unavailable", f"Fundamentals file could not be read: {exc}")
            n = dbmod.sync_fundamentals(payload)
            F.load_fundamentals(force=True)
            cache_clear()
            self.audit("fundamentals.sync", f"companies:{n}", user_id=None)
            return {"synced": n, "at": utcnow()}
        if action == "snapshot/refresh" and self.method == "POST":
            res = snapshot_refresh.refresh_once(manual=True, trigger="admin")
            if res.get("busy"):
                raise ApiError(409, "refresh_in_progress", "A snapshot refresh is already running. Try again shortly.")
            if not res.get("ok"):
                detail = str(res.get("error") or "snapshot refresh failed")
                self.audit("snapshot.refresh.failed", detail[:500], user_id=None)
                raise ApiError(
                    502, "snapshot_refresh_failed",
                    f"Snapshot refresh failed; the previous snapshot was preserved. {detail[:300]}",
                    details={"lastSnapshotAttempt": res.get("lastSnapshotAttempt"), "lastSnapshotError": res.get("lastSnapshotError") or detail},
                )
            cache_clear()
            self.audit("snapshot.refresh", json.dumps({
                k: res.get(k) for k in ("snapshotId", "asOf", "tradeDate", "turnover", "advancers", "decliners", "unchanged", "stocks", "sectors", "durationMs")
            }), user_id=None)
            return res
        raise ApiError(404, "not_found", "Admin endpoint not found.")


# ---------------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SimplyCSE"
    sys_version = ""
    timeout = 60

    # -- logging ------------------------------------------------------------
    def log_message(self, fmt, *args):  # noqa: A003 - stdlib signature
        try:
            msg = fmt % args
        except Exception:
            msg = str(fmt)
        sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] {self.client_address[0]} {msg}\n")

    def log_error(self, fmt, *args):
        self.log_message(fmt, *args)

    def log_request(self, code="-", size="-"):
        # Access logging is handled once in _log_request with timings; suppress the base-class line.
        pass

    # -- common headers -----------------------------------------------------
    def _security_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        cors_origin = getattr(self, "_cors_origin", None)
        if cors_origin:
            self.send_header("Access-Control-Allow-Origin", cors_origin)
            self.send_header("Access-Control-Allow-Credentials", "true")
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
            self.send_header("Vary", "Origin")

    def _send_bytes(self, status_code: int, data: bytes, content_type: str, extra: dict | None = None, head_only: bool = False):
        self.send_response(status_code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self._security_headers()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only and data:
            try:
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass

    def _send_json(self, status_code: int, payload: dict, extra: dict | None = None, head_only: bool = False):
        # Never let HttpOnly auth cookies be cached.
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        if extra:
            headers.update(extra)
        data = json.dumps(_clean_json(payload), ensure_ascii=False, default=str, allow_nan=False).encode("utf-8")
        self._send_bytes(status_code, data, "application/json; charset=utf-8", headers, head_only=head_only)

    def _send_error_json(self, status_code: int, code: str, message: str, details=None, extra: dict | None = None, head_only: bool = False):
        err = {"code": code, "message": message}
        if details is not None:
            err["details"] = details
        self._send_json(status_code, {"ok": False, "error": err}, extra=extra, head_only=head_only)

    # -- method entry points -------------------------------------------------
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_OPTIONS(self):
        self._dispatch("OPTIONS")

    def _dispatch(self, method: str):
        started = time.time()
        self._status_for_log = 500
        self._cors_origin = None
        try:
            parts = urllib.parse.urlsplit(self.path)
            try:
                path = urllib.parse.unquote(parts.path or "/", errors="strict")
            except UnicodeDecodeError:
                self._send_error_json(400, "bad_request", "Malformed URL encoding.")
                self._status_for_log = 400
                return
            query = {k: v[-1] for k, v in urllib.parse.parse_qs(parts.query, keep_blank_values=True).items()}

            if path.startswith("/api/") or path == "/api":
                self._handle_api(method, path, query)
            else:
                if method not in ("GET", "HEAD"):
                    self._send_error_json(405, "method_not_allowed", "Method not allowed.", extra={"Allow": "GET, HEAD"}, head_only=(method == "HEAD"))
                    self._status_for_log = 405
                    return
                self._serve_static(path, head_only=(method == "HEAD"))
        except ApiError as exc:
            self._send_error_json(exc.status, exc.code, exc.message, exc.details, extra=exc.headers)
            self._status_for_log = exc.status
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self._status_for_log = 499
        except Exception as exc:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._send_error_json(500, "internal_error", "An unexpected server error occurred. No changes were saved for this request.")
            except Exception:
                pass
            self._status_for_log = 500
        finally:
            self._log_request(method, started)

    def _log_request(self, method: str, started: float):
        try:
            ms = int((time.time() - started) * 1000)
            safe_path = re.sub(r"[^\x20-\x7e]", "?", urllib.parse.urlsplit(self.path).path)[:160]
            sys.stderr.write(f"[{datetime.now().strftime('%H:%M:%S')}] {self.client_address[0]} {method} {safe_path} -> {self._status_for_log} ({ms} ms)\n")
        except Exception:
            pass

    # -- request body ---------------------------------------------------------
    def _read_body(self, max_bytes: int) -> bytes:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            raise ApiError(411, "length_required", "Chunked request bodies are not supported; send Content-Length.")
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return b""
        try:
            length = int(raw_len)
        except ValueError:
            raise ApiError(400, "bad_request", "Invalid Content-Length header.")
        if length < 0:
            raise ApiError(400, "bad_request", "Invalid Content-Length header.")
        if length > max_bytes:
            # The body was not consumed; close the connection so leftover bytes are never parsed as a new request.
            self.close_connection = True
            raise ApiError(413, "payload_too_large", "Request body is too large.")
        data = self.rfile.read(length) if length else b""
        if len(data) != length:
            raise ApiError(400, "bad_request", "Incomplete request body.")
        return data

    # -- API requests ---------------------------------------------------------
    def _handle_api(self, method: str, path: str, query: dict):
        ip = get_client_ip(self)
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin in config.ALLOWED_ORIGINS:
            self._cors_origin = origin
        # Rate limit every API call in the general bucket first.
        ok, retry, _ = _LIMITER.check("api:" + ip, *RATE_LIMITS["api"])
        if not ok:
            raise ApiError(429, "rate_limited", "Too many requests. Please slow down and try again shortly.", headers={"Retry-After": str(int(retry) + 1)})

        if path.startswith("/api/admin/"):
            bucket = RATE_LIMITS["admin"]
            ok, retry, _ = _LIMITER.check("admin:" + ip, *bucket)
            if not ok:
                raise ApiError(429, "rate_limited", "Too many admin requests.", headers={"Retry-After": str(int(retry) + 1)})

        # CORS / CSRF protections for mutations.
        if method in ("POST", "PUT", "DELETE", "PATCH"):
            request_origin = self.headers.get("Origin")
            if request_origin is not None:
                host = (self.headers.get("Host") or "").lower()
                op = urllib.parse.urlsplit(request_origin)
                allowed_frontend = bool(self._cors_origin) and request_origin.strip().rstrip("/") == self._cors_origin
                if request_origin == "null" or op.scheme not in ("http", "https") or (op.netloc.lower() != host and not allowed_frontend):
                    raise ApiError(403, "bad_origin", "Cross-origin requests are not allowed.")
            if not path.startswith("/api/admin/"):
                if self.headers.get("X-CSE-Alpha") != "1":
                    raise ApiError(403, "csrf_failed", "Missing X-CSE-Alpha request header.")
            if path in ("/api/auth/login", "/api/auth/register"):
                ok, retry, _ = _LIMITER.check("auth:" + ip, *RATE_LIMITS["auth"])
                if not ok:
                    raise ApiError(429, "rate_limited", "Too many sign-in attempts. Please wait a few minutes and try again.", headers={"Retry-After": str(int(retry) + 1)})
            if path == "/api/chat":
                u = None
                try:
                    cookies = parse_cookies(self.headers.get("Cookie"))
                    token = cookies.get(SESSION_COOKIE)
                    if token:
                        with dbmod.db() as conn:
                            u = get_session_user(conn, token)
                except sqlite3.Error:
                    u = None
                key = f"chat:u{u['id']}" if u else "chat:ip:" + ip
                ok, retry, _ = _LIMITER.check(key, *RATE_LIMITS["chat"])
                if not ok:
                    raise ApiError(429, "rate_limited", "You are sending messages too quickly. Please wait a moment.", headers={"Retry-After": str(int(retry) + 1)})

        # Read the body once with a generous cap; individual routes enforce tighter limits.
        raw = b""
        if method in ("POST", "PUT", "DELETE", "PATCH"):
            cl = self.headers.get("Content-Length")
            try:
                declared = int(cl) if cl else 0
            except ValueError:
                raise ApiError(400, "bad_request", "Invalid Content-Length header.")
            if path == "/api/documents/analyse":
                max_body = MAX_DOCUMENT_BODY_BYTES
            elif path.startswith("/api/portfolio/") or path == "/api/me/portfolio":
                max_body = MAX_HOLDINGS_BODY_BYTES
            else:
                max_body = MAX_JSON_BYTES
            raw = self._read_body(max_body)

        if method == "OPTIONS":
            self._status_for_log = 204
            self.send_response(204)
            self.send_header("Allow", "GET, HEAD, POST, PUT, DELETE, OPTIONS")
            self.send_header("Content-Length", "0")
            self._security_headers()
            if self._cors_origin:
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-CSE-Alpha")
                self.send_header("Access-Control-Max-Age", "600")
            self.end_headers()
            return

        api = Api(self, method, path, query, raw, ip)
        try:
            data = api.handle()
        finally:
            # Make sure an unread request body never corrupts keep-alive connections.
            api.close()
        status_code = 200
        if isinstance(data, RawResponse):
            headers = dict(data.headers)
            if api.set_cookies:
                headers["Set-Cookie"] = api.set_cookies[0]
            method_head = (self.command == "HEAD")
            self._send_bytes(status_code, data.data, data.content_type, extra=headers, head_only=method_head)
        else:
            headers = {}
            if api.set_cookies:
                headers["Set-Cookie"] = api.set_cookies[0]
            self._send_json(status_code, {"ok": True, "data": data}, extra=headers)
        self._status_for_log = status_code

    # -- static files ---------------------------------------------------------
    def _serve_static(self, path: str, head_only: bool = False):
        if "\\" in path or "\x00" in path:
            raise ApiError(400, "bad_request", "Invalid path.")
        trailing = path.endswith("/")
        norm = posixpath.normpath(path)
        if trailing and norm != "/":
            norm += "/"
        if norm == "/":
            norm = "/index.html"
        if norm.startswith("/.") or "/." in norm or ".." in norm.split("/"):
            raise ApiError(404, "not_found", "Not found.")
        if norm == "/index.html":
            full = ROOT / "index.html"
        else:
            segs = [s for s in norm.split("/") if s]
            if len(segs) < 2 or segs[0] not in STATIC_DIRS:
                raise ApiError(404, "not_found", "Not found.")
            base = (ROOT / segs[0]).resolve()
            candidate = (ROOT / Path(*segs)).resolve()
            try:
                candidate.relative_to(base)
            except ValueError:
                raise ApiError(404, "not_found", "Not found.")
            if candidate.suffix.lower() not in STATIC_EXT:
                raise ApiError(404, "not_found", "Not found.")
            full = candidate
        if not full.is_file():
            raise ApiError(404, "not_found", "Not found.")
        stat = full.stat()
        etag = f'W/"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self._security_headers()
            self.end_headers()
            self._status_for_log = 304
            return
        ctype = mimetypes.guess_type(str(full))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json", "image/svg+xml"):
            ctype += "; charset=utf-8"
        data = full.read_bytes()
        cc = "no-cache" if full.suffix.lower() in (".html", ".css", ".js", ".mjs") else "public, max-age=86400"
        self._send_bytes(200, data, ctype, extra={"Cache-Control": cc, "ETag": etag}, head_only=head_only)
        self._status_for_log = 200


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


def _cli_args(argv):
    host, port = config.HOST, config.PORT
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--host", "-H") and i + 1 < len(argv):
            host = argv[i + 1]
            i += 1
        elif a in ("--port", "-p") and i + 1 < len(argv):
            try:
                port = int(argv[i + 1])
            except ValueError:
                print(f"Invalid port: {argv[i + 1]}", file=sys.stderr)
                sys.exit(2)
            i += 1
        elif a in ("--help", "-h"):
            print("Usage: python server.py [--host 127.0.0.1] [--port 8000]")
            print("Environment: CSE_ALPHA_HOST, CSE_ALPHA_PORT, CSE_ALPHA_DB, CSE_ALPHA_ADMIN_TOKEN,")
            print("  OPENAI_API_KEY / OPENAI_BASE_URL / OPENAI_MODEL (optional wording layer), CSE_ALPHA_LLM=auto|on|off,")
            print("  CSE_FEED_PRODUCT, CSE_FEED_URL, CSE_FEED_API_KEY + CSE_FEED_LICENSE_ACK/REDISTRIBUTION_ACK/AI_ACK=1,")
            print("  CSE_SYNC_INTERVAL_MINUTES (licensed feed scheduler, >=5), CSE_ALPHA_SECURE_COOKIES=1, CSE_ALPHA_TRUST_PROXY=1,")
            print("  CSE_SNAPSHOT_REFRESH=0|1 (DB-backed EOD snapshot refresh weekdays 14:35/15:05 Asia/Colombo + startup catch-up), CSE_SNAPSHOT_TIMEOUT")
            sys.exit(0)
        else:
            print(f"Unknown argument: {a}", file=sys.stderr)
            sys.exit(2)
        i += 1
    return host, port


def main(argv=None):
    global SERVER_STARTED
    host, port = _cli_args(argv if argv is not None else sys.argv[1:])
    SERVER_STARTED = datetime.now(timezone.utc)
    try:
        config.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        dbmod.init_db()
    except sqlite3.Error as exc:
        print(f"[boot] database initialisation failed: {exc}", file=sys.stderr)
        sys.exit(1)
    cleanup_expired_sessions()
    n = bootstrap_fundamentals()
    try:
        cse_data.load_universe(force=True)
    except Exception as exc:
        print(f"[boot] market snapshot load warning: {exc}", file=sys.stderr)
    cov = F.coverage_summary()
    feed = cse_feed.feed_status()
    sched = start_scheduler_if_configured()
    live_refresh.start()
    snapshot_refresh.start()
    llm = chatmod.llm_status()
    try:
        httpd = Server((host, port), Handler)
    except OSError as exc:
        print(f"[boot] Could not bind {host}:{port}: {exc}", file=sys.stderr)
        sys.exit(1)
    print(f"Simply CSE server listening on http://{host}:{port}/")
    print(f"  database: {config.DB_PATH}")
    print(f"  fundamentals: {cov.get('coveredStocks')} of {cov.get('totalStocks')} companies covered ({cov.get('coveragePct')}%), {n} synced on boot")
    print(f"  market data: {status.snapshot_status()['active']['mode']} / {status.snapshot_status()['active']['status']}")
    print(f"  licensed feed: {feed.get('state')}  |  feed scheduler: {('every ' + str(sched) + ' min') if sched else 'off'}")
    print(f"  live index refresh: {live_refresh.status_line()}")
    print(f"  snapshot refresh: {snapshot_refresh.status_line()}")
    print(f"  AI assistant: {llm.get('note')}")
    print("Press Ctrl+C to stop.")
    try:
        httpd.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
