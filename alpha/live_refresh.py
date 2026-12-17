"""Live public-CSE refresh for ASPI, S&P SL20 and market open/closed state.

A single daemon thread refreshes the three small public endpoints used by
cse.lk itself. It never runs in the HTTP request path: /api/status only reads
the last good in-memory values, so clients cannot trigger a CSE request storm.

Schedule (Sri Lanka time):
  - every CSE_LIVE_MARKET_INTERVAL seconds (default 120) on weekdays 09:00-15:00
    or whenever CSE reports an open trading state;
  - every CSE_LIVE_CLOSED_INTERVAL seconds (default 900) otherwise.

Each request has a timeout and is retried once. A failed cycle leaves the last
good universe untouched and makes public_status() report source="snapshot" —
the service never labels stale or failed data as live.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from . import cse_data

SL_TZ = timezone(timedelta(hours=5, minutes=30))
API_BASE = (os.environ.get("CSE_PUBLIC_API_BASE") or "https://www.cse.lk/api/").strip()
ENABLED = (os.environ.get("CSE_LIVE_REFRESH") or "1").strip().lower() not in {
    "0", "off", "false", "no",
}


def _env_float(name: str, default: float, minimum: float) -> float:
    try:
        return max(minimum, float(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


MARKET_INTERVAL = _env_float("CSE_LIVE_MARKET_INTERVAL", 120.0, 30.0)
CLOSED_INTERVAL = _env_float("CSE_LIVE_CLOSED_INTERVAL", 900.0, 120.0)
TIMEOUT = _env_float("CSE_LIVE_TIMEOUT", 12.0, 2.0)
MAX_RESPONSE_BYTES = 1024 * 1024

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://www.cse.lk",
    "Referer": "https://www.cse.lk/",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
}

OPEN_RAW_STATUSES = {"regular trading", "market open", "open", "continuous trading"}

_lock = threading.Lock()
_state = {
    "lastAttemptAt": None,
    "lastAttemptSucceeded": False,
    "lastSuccessAt": None,
    "lastError": None,
    "consecutiveFailures": 0,
    "lastDurationMs": None,
    "rawMarketStatus": None,
    "intervalSeconds": CLOSED_INTERVAL,
    "successfulRefreshes": 0,
}
_thread: threading.Thread | None = None
_stop = threading.Event()


class LiveRefreshError(RuntimeError):
    pass


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso_from_ms(value) -> str | None:
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def _number(value):
    try:
        number = float(value)
        return number if number == number and abs(number) != float("inf") else None
    except (TypeError, ValueError):
        return None


def _parse_iso(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _is_open(raw_status: str) -> bool:
    return str(raw_status or "").strip().lower() in OPEN_RAW_STATUSES


def _display_status(raw_status: str) -> str:
    # The rest of the site recognises /open/i; normalise CSE's "Regular Trading"
    # to an explicit Market Open label instead of accidentally showing closed.
    return "Market Open" if _is_open(raw_status) else str(raw_status or "Market status unavailable")


def _in_market_window(now: datetime | None = None) -> bool:
    sl_now = (now or _utcnow()).astimezone(SL_TZ)
    minutes = sl_now.hour * 60 + sl_now.minute
    return sl_now.weekday() < 5 and 9 * 60 <= minutes <= 15 * 60


def _choose_interval(raw_status: str = "", now: datetime | None = None) -> float:
    return MARKET_INTERVAL if _is_open(raw_status) or _in_market_window(now) else CLOSED_INTERVAL


def _post_form(endpoint: str) -> dict:
    """One public CSE form POST, identical in shape to the build-time fetcher."""
    req = urllib.request.Request(
        API_BASE + endpoint,
        data=b"",
        headers=dict(HEADERS),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            if resp.status != 200:
                raise LiveRefreshError(f"{endpoint}: HTTP {resp.status}")
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise LiveRefreshError(f"{endpoint}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise LiveRefreshError(f"{endpoint}: connection failed ({exc})") from exc
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LiveRefreshError(f"{endpoint}: response too large")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise LiveRefreshError(f"{endpoint}: invalid JSON") from exc
    if not isinstance(payload, dict):
        raise LiveRefreshError(f"{endpoint}: expected a JSON object")
    return payload


def _fetch(endpoint: str) -> dict:
    """Fetch with exactly one retry; no other caller can trigger this function."""
    last_error: Exception | None = None
    for attempt in (1, 2):
        try:
            return _post_form(endpoint)
        except Exception as exc:  # network, HTTP and payload failures all retry once
            last_error = exc
            if attempt == 1:
                time.sleep(0.8)
    raise LiveRefreshError(f"{endpoint} failed after one retry: {last_error}") from last_error


def _record_failure(started: float, error: Exception) -> dict:
    message = str(error)[:400] or error.__class__.__name__
    with _lock:
        _state["lastAttemptSucceeded"] = False
        _state["lastError"] = message
        _state["consecutiveFailures"] += 1
        _state["lastDurationMs"] = round((time.monotonic() - started) * 1000)
        _state["intervalSeconds"] = _choose_interval(_state.get("rawMarketStatus") or "")
    return {"ok": False, "error": message}


def refresh_once() -> dict:
    """Run one atomic refresh cycle. Values change only if all three calls pass."""
    started = time.monotonic()
    with _lock:
        _state["lastAttemptAt"] = _utcnow().isoformat()
    raw_status = ""
    try:
        market = _fetch("marketStatus")
        aspi = _fetch("aspiData")
        sp20 = _fetch("snpData")
        raw_status = str(market.get("status") or "").strip()
        if not raw_status:
            raise LiveRefreshError("marketStatus: missing status")
        if _number(aspi.get("value")) is None:
            raise LiveRefreshError("aspiData: missing numeric value")
        if _number(sp20.get("value")) is None:
            raise LiveRefreshError("snpData: missing numeric value")

        now = _utcnow()
        as_of = _iso_from_ms(aspi.get("timestamp")) or now.isoformat()
        sp_as_of = _iso_from_ms(sp20.get("timestamp")) or as_of
        cse_data.apply_live_market(
            aspi={
                "value": _number(aspi.get("value")),
                "change": _number(aspi.get("change")),
                "changePct": _number(aspi.get("percentage")),
                "high": _number(aspi.get("highValue")),
                "low": _number(aspi.get("lowValue")),
                "timestamp": as_of,
            },
            sp20={
                "value": _number(sp20.get("value")),
                "change": _number(sp20.get("change")),
                "changePct": _number(sp20.get("percentage")),
                "high": _number(sp20.get("highValue")),
                "low": _number(sp20.get("lowValue")),
                "timestamp": sp_as_of,
            },
            market_status=_display_status(raw_status),
            raw_market_status=raw_status,
            as_of=as_of,
            fetched_at=now.isoformat(),
        )
    except Exception as exc:
        return _record_failure(started, exc)

    with _lock:
        _state["lastAttemptSucceeded"] = True
        _state["lastSuccessAt"] = now.isoformat()
        _state["lastError"] = None
        _state["consecutiveFailures"] = 0
        _state["lastDurationMs"] = round((time.monotonic() - started) * 1000)
        _state["rawMarketStatus"] = raw_status
        _state["intervalSeconds"] = _choose_interval(raw_status, now)
        _state["successfulRefreshes"] += 1
        interval = _state["intervalSeconds"]
    return {"ok": True, "asOf": as_of, "marketStatus": _display_status(raw_status), "intervalSeconds": interval}


def is_market_open(status: str | None) -> bool:
    """True only for an explicit CSE open-trading state."""
    return _is_open(str(status or ""))


def public_status() -> dict:
    """Return live/snapshot provenance without making any network request."""
    try:
        universe = cse_data.load_universe()
    except Exception:
        universe = {}
    with _lock:
        saved = dict(_state)
    now = _utcnow()
    last_success = _parse_iso(saved.get("lastSuccessAt"))
    age = max(0.0, (now - last_success).total_seconds()) if last_success else None
    interval = float(saved.get("intervalSeconds") or CLOSED_INTERVAL)
    stale_after = max(300.0, interval * 2.5)
    is_live = bool(
        ENABLED
        and saved.get("lastAttemptSucceeded")
        and last_success is not None
        and age is not None
        and age <= stale_after
    )
    source = "live" if is_live else "snapshot"
    indices = {}
    for item in universe.get("indices", []):
        key = item.get("key")
        if key in ("aspi", "sp20"):
            indices[key] = {
                field: item.get(field)
                for field in ("value", "change", "changePct", "high", "low", "timestamp")
            }
    stock_as_of = universe.get("snapshotAsOf") or universe.get("asOf")
    as_of = universe.get("liveAsOf") or stock_as_of
    market_status = universe.get("marketStatus")
    market_open = is_market_open(market_status)
    if is_live and market_open:
        note = (
            f"Live public CSE API values; last successful refresh {saved.get('lastSuccessAt')}. "
            f"Refresh interval {int(interval)} seconds while the market is open. "
            f"Company prices and sectors are snapshot data as of {stock_as_of}."
        )
    elif is_live:
        note = (
            f"Market closed. ASPI, S&P SL20 and market status were refreshed from the public CSE API at "
            f"{saved.get('lastSuccessAt')}; values reflect the last session. No LIVE badge is shown while "
            f"the market is closed. Company prices and sectors are snapshot data as of {stock_as_of}."
        )
    elif saved.get("lastError"):
        note = (
            f"Snapshot fallback: the latest CSE refresh failed ({saved['lastError']}). "
            f"Showing the last good values as of {as_of}; live status is not being claimed."
        )
    else:
        note = f"Snapshot fallback: no recent successful CSE refresh. Values are as of {as_of}."
    return {
        "enabled": ENABLED,
        "source": source,
        "asOf": as_of,
        "stockDataAsOf": stock_as_of,
        "lastUpdated": saved.get("lastSuccessAt"),
        "lastAttemptAt": saved.get("lastAttemptAt"),
        "lastAttemptSucceeded": bool(saved.get("lastAttemptSucceeded")),
        "lastError": saved.get("lastError"),
        "consecutiveFailures": saved.get("consecutiveFailures"),
        "successfulRefreshes": saved.get("successfulRefreshes"),
        "lastDurationMs": saved.get("lastDurationMs"),
        "intervalSeconds": int(interval),
        "marketIntervalSeconds": int(MARKET_INTERVAL),
        "closedIntervalSeconds": int(CLOSED_INTERVAL),
        "ageSeconds": round(age, 1) if age is not None else None,
        "staleAfterSeconds": int(stale_after),
        "marketStatus": market_status,
        "marketOpen": market_open,
        "rawMarketStatus": saved.get("rawMarketStatus"),
        "indices": indices,
        "apiBasePublicHost": "www.cse.lk" if "cse.lk" in API_BASE else "configured-test-endpoint",
        "note": note,
    }


def _run() -> None:
    while not _stop.is_set():
        try:
            refresh_once()
        except Exception as exc:  # defensive: a refresher bug must never kill the server
            _record_failure(time.monotonic(), exc)
        with _lock:
            interval = float(_state["intervalSeconds"] or CLOSED_INTERVAL)
        _stop.wait(interval)


def start() -> threading.Thread | None:
    global _thread
    if not ENABLED:
        return None
    if _thread and _thread.is_alive():
        return _thread
    _stop.clear()
    _thread = threading.Thread(target=_run, name="cse-public-live-refresh", daemon=True)
    _thread.start()
    return _thread


def status_line() -> str:
    if not ENABLED:
        return "disabled by CSE_LIVE_REFRESH=0"
    return (
        f"public cse.lk API, {int(MARKET_INTERVAL)}s market / {int(CLOSED_INTERVAL)}s closed, "
        f"timeout {int(TIMEOUT)}s + one retry"
    )
