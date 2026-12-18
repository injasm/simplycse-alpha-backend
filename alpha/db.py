"""SQLite research database: users, sessions, portfolios, chat, uploads, audit, fundamentals."""
from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from . import config

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  email TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  last_login_at TEXT,
  is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  user_agent TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS user_settings (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  settings_json TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS portfolios (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  name TEXT NOT NULL DEFAULT 'My portfolio',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS holdings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  portfolio_id INTEGER NOT NULL REFERENCES portfolios(id) ON DELETE CASCADE,
  ticker TEXT NOT NULL,
  quantity REAL NOT NULL CHECK(quantity > 0),
  avg_price REAL NOT NULL CHECK(avg_price >= 0),
  updated_at TEXT NOT NULL,
  UNIQUE(portfolio_id, ticker)
);
CREATE TABLE IF NOT EXISTS chat_sessions (
  id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT NOT NULL REFERENCES chat_sessions(id) ON DELETE CASCADE,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  blocks_json TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS uploads (
  id TEXT PRIMARY KEY,
  user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
  filename TEXT NOT NULL,
  kind TEXT NOT NULL,
  ticker TEXT,
  size_bytes INTEGER NOT NULL,
  pages INTEGER,
  status TEXT NOT NULL,
  summary_json TEXT,
  extracted_json TEXT,
  path TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_uploads_user ON uploads(user_id, created_at);
CREATE TABLE IF NOT EXISTS research_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
  ip_hash TEXT,
  entity_type TEXT NOT NULL,
  entity_id TEXT,
  title TEXT NOT NULL,
  summary_json TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  user_id INTEGER,
  action TEXT NOT NULL,
  detail TEXT,
  ip TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS fundamentals (
  ticker TEXT PRIMARY KEY,
  name TEXT,
  sector TEXT,
  report_url TEXT,
  report_title TEXT,
  report_date TEXT,
  unit TEXT,
  pages INTEGER,
  validation_status TEXT,
  validation_json TEXT,
  extracted_at TEXT,
  payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (
  ticker TEXT NOT NULL,
  fact_key TEXT NOT NULL,
  value REAL,
  prior REAL,
  page INTEGER,
  statement TEXT,
  label TEXT,
  source_line TEXT,
  source_url TEXT,
  confidence TEXT,
  PRIMARY KEY (ticker, fact_key)
);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS llm_cache (
  cache_key TEXT PRIMARY KEY,
  response TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_at TEXT NOT NULL,
  kind TEXT NOT NULL,
  source TEXT,
  status TEXT NOT NULL,
  detail TEXT,
  records INTEGER,
  error TEXT,
  duration_ms INTEGER
);
CREATE TABLE IF NOT EXISTS feed_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  received_at TEXT NOT NULL,
  as_of TEXT,
  product TEXT,
  mode TEXT,
  checksum TEXT,
  status TEXT,
  payload_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS price_history (
  ticker TEXT NOT NULL,
  trade_date TEXT NOT NULL,
  close REAL NOT NULL,
  volume REAL,
  turnover REAL,
  market_cap REAL,
  source TEXT,
  fetched_at TEXT,
  PRIMARY KEY (ticker, trade_date)
);
CREATE TABLE IF NOT EXISTS corporate_actions_sync (
  dedupe TEXT PRIMARY KEY,
  ticker TEXT,
  category TEXT,
  action_date TEXT,
  title TEXT,
  url TEXT,
  detail TEXT,
  source TEXT,
  fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS market_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trade_date TEXT NOT NULL,
  as_of TEXT,
  fetched_at TEXT NOT NULL,
  source TEXT,
  payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_market_snapshots_trade ON market_snapshots(trade_date, id);

CREATE TABLE IF NOT EXISTS fundamentals_archive (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ticker TEXT NOT NULL,
  report_url TEXT,
  payload_json TEXT NOT NULL,
  archived_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_fund_archive_ticker ON fundamentals_archive(ticker);
CREATE INDEX IF NOT EXISTS idx_sync_logs_kind ON sync_logs(kind, id);
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.DatabaseError:
        pass
    return conn


@contextlib.contextmanager
def db(db_path: Path | str | None = None):
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


def init_db(db_path: Path | str | None = None) -> None:
    with db(db_path) as conn:
        conn.executescript(SCHEMA)


def audit(conn: sqlite3.Connection, user_id, action: str, detail="", ip: str = "") -> None:
    try:
        conn.execute(
            "INSERT INTO audit_log (user_id, action, detail, ip, created_at) VALUES (?,?,?,?,?)",
            (user_id, action, (detail or "")[:1200], ip or "", utcnow()),
        )
    except sqlite3.Error:
        pass


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def sync_fundamentals(payload: dict, db_path: Path | str | None = None) -> int:
    """Mirror data/alpha/fundamentals.json into the SQLite research database."""
    init_db(db_path)
    companies = payload.get("companies") or {}
    now = utcnow()
    with db(db_path) as conn:
        conn.execute("BEGIN")
        seen = []
        for ticker, c in companies.items():
            facts = c.get("facts") or {}
            if c.get("error") or not facts:
                # keep any previously verified record instead of deleting it silently
                continue
            seen.append(ticker)
            rep = c.get("report") or {}
            new_json = json.dumps(c, ensure_ascii=False, sort_keys=True)
            old = conn.execute("SELECT payload_json FROM fundamentals WHERE ticker=?", (ticker,)).fetchone()
            if old and old["payload_json"] and old["payload_json"] != new_json:
                conn.execute(
                    "INSERT INTO fundamentals_archive (ticker, report_url, payload_json, archived_at) VALUES (?,?,?,?)",
                    (ticker, (json.loads(old["payload_json"]).get("report") or {}).get("url"), old["payload_json"], now),
                )
            conn.execute(
                """INSERT INTO fundamentals (ticker,name,sector,report_url,report_title,report_date,unit,pages,validation_status,validation_json,extracted_at,payload_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(ticker) DO UPDATE SET name=excluded.name, sector=excluded.sector, report_url=excluded.report_url,
                     report_title=excluded.report_title, report_date=excluded.report_date, unit=excluded.unit, pages=excluded.pages,
                     validation_status=excluded.validation_status, validation_json=excluded.validation_json, extracted_at=excluded.extracted_at, payload_json=excluded.payload_json""",
                (
                    ticker, c.get("name"), c.get("sector"), rep.get("url"), rep.get("title"), rep.get("date"),
                    json.dumps(c.get("unit") or {}), c.get("pages"), (c.get("validation") or {}).get("status"),
                    json.dumps(c.get("validation") or {}), c.get("extracted_at"), json.dumps(c, ensure_ascii=False),
                ),
            )
            for key, f in facts.items():
                conn.execute(
                    """INSERT INTO facts (ticker,fact_key,value,prior,page,statement,label,source_line,source_url,confidence)
                       VALUES (?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(ticker,fact_key) DO UPDATE SET value=excluded.value, prior=excluded.prior, page=excluded.page,
                         statement=excluded.statement, label=excluded.label, source_line=excluded.source_line,
                         source_url=excluded.source_url, confidence=excluded.confidence""",
                    (ticker, key, f.get("value"), f.get("prior"), f.get("page"), f.get("statement"), f.get("label"),
                     f.get("source_line"), f.get("source_url") or rep.get("url"), f.get("confidence")),
                )
        # Never delete previously verified fundamentals on a later failed/partial run:
        # old rows and fundamentals_archive remain available until superseded by a
        # newer validated extraction.
        set_meta(conn, "fundamentals_synced_at", now)
        set_meta(conn, "fundamentals_generated_at", payload.get("generatedAt") or "")
        conn.execute("COMMIT")
    return len(seen)


MARKET_SNAPSHOT_KEEP = 14


def save_market_snapshot(payload: dict, trade_date: str | None = None,
                         db_path: Path | str | None = None,
                         keep: int = MARKET_SNAPSHOT_KEEP) -> int:
    """Persist a complete market snapshot row (source of truth across restarts).

    The full universe payload is stored so a Railway redeploy can restore the
    freshest snapshot from the database instead of the baked seed file. Only
    the most recent ``keep`` snapshots are retained to bound database growth.
    """
    if not isinstance(payload, dict) or not payload.get("stocks"):
        raise ValueError("market snapshot payload must contain stocks")
    day = (trade_date or payload.get("snapshotTradeDate") or payload.get("tradeDate") or "")
    day = str(day or (payload.get("asOf") or "")[:10]).strip()[:10]
    if not day:
        raise ValueError("market snapshot requires a trade date")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with db(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO market_snapshots (trade_date, as_of, fetched_at, source, payload_json) VALUES (?,?,?,?,?)",
            (day, payload.get("asOf"), payload.get("fetchedAt") or utcnow(), payload.get("source"), encoded),
        )
        snapshot_id = int(cur.lastrowid)
        if keep and keep > 0:
            conn.execute(
                "DELETE FROM market_snapshots WHERE id NOT IN (SELECT id FROM market_snapshots ORDER BY id DESC LIMIT ?)",
                (int(keep),),
            )
    return snapshot_id


def latest_market_snapshot(db_path: Path | str | None = None) -> dict | None:
    """Return the most recently persisted snapshot row (including payload_json)."""
    with db(db_path) as conn:
        row = conn.execute(
            "SELECT id, trade_date, as_of, fetched_at, source, payload_json FROM market_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row else None


def market_snapshot_count(conn: sqlite3.Connection) -> int:
    try:
        return int(conn.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0])
    except sqlite3.Error:
        return 0
