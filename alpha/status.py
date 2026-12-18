"""Market-data status, source attribution and freshness reporting."""
from __future__ import annotations

from datetime import datetime, timezone

from . import cse_data, cse_feed, live_refresh, snapshot_refresh

STALE_AFTER_HOURS = 36


def _parse(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except Exception:
        return None


def _age_hours(value, now=None):
    dt = _parse(value)
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 3600.0)


def snapshot_status(now=None) -> dict:
    """Status of the snapshot currently powering the site + licensed-feed state."""
    universe = cse_data.load_universe()
    feed = cse_feed.feed_status()
    as_of = universe.get("asOf")
    fetched = universe.get("fetchedAt")
    age = _age_hours(fetched or as_of, now)
    stale = bool(age is not None and age > STALE_AFTER_HOURS)
    is_feed = bool(universe.get("feedProduct"))
    mode = universe.get("dataMode") or ("END-OF-DAY" if is_feed else "END-OF-DAY")
    connected = feed["state"] == "CONNECTED"
    if is_feed and connected:
        active_mode = mode
        active_note = f"Market data was last synchronised from the authorised licensed feed ({universe.get('feedProduct')}, {mode})."
        status_code = "STALE" if stale else "OK"
    else:
        active_mode = "END-OF-DAY"
        active_note = (
            "This is the last verified end-of-day snapshot captured from official public CSE pages. "
            "No authorised licensed feed is connected, so this data is not presented as real-time or as a licensed redistribution feed."
        )
        status_code = "STALE — last verified snapshot" if stale else "LAST VERIFIED SNAPSHOT"
    has_history = True
    result = {
        "active": {
            "mode": active_mode,
            "badge": active_mode,
            "status": status_code,
            "isStale": stale,
            "source": universe.get("source") or "Colombo Stock Exchange (cse.lk)",
            "sourceUrl": universe.get("sourceUrl") or "https://www.cse.lk/",
            "asOf": as_of,
            "publishedAt": universe.get("publishedAt") or as_of,
            "fetchedAt": fetched,
            "ageHours": round(age, 2) if age is not None else None,
            "marketStatus": universe.get("marketStatus"),
            "note": active_note,
            "licenceNote": (
                "Licensed feed active." if is_feed and connected else
                "Public snapshot for research; display/redistribution and AI-use permissions for licensed CSE feeds must be agreed with the CSE before enabling feed sync."
            ),
        },
        "licensedFeed": feed,
        "history": {
            "badge": "HISTORICAL",
            "status": "AVAILABLE",
            "note": "Daily closing-price history is stored per security for charts, returns, volatility and portfolio valuation. New licensed-feed points are appended by trade date and never silently overwritten.",
            "hasHistory": has_history,
        },
        "fundamentals": {
            "badge": "REPORTED + CALCULATED",
            "note": "Fundamental facts are extracted from annual-report PDFs linked on the CSE with page citations and validation checks. Estimates and inferences are labelled separately.",
        },
        "retrievedAt": (now or datetime.now(timezone.utc)).isoformat(),
    }

    # Runtime public-CSE refresh is reported separately from the licensed feed.
    # source="live" only after a fresh successful cycle; any failed cycle falls
    # back to "snapshot" while preserving the last good values. A closed market
    # never gets a LIVE badge even though the index values were refreshed.
    live = live_refresh.public_status()
    result["live"] = live
    result["source"] = live["source"]
    result["lastUpdated"] = live["lastUpdated"]
    result["active"]["origin"] = live["source"]
    result["active"]["marketOpen"] = bool(live.get("marketOpen"))
    result["stockDataAsOf"] = live.get("stockDataAsOf") or as_of
    result["stockSource"] = "snapshot"
    if live["source"] == "live":
        market_open = bool(live.get("marketOpen"))
        if market_open:
            badge = "LIVE"
            mode = "LIVE"
            status_code_live = "LIVE — PUBLIC CSE API"
            note = (
                f"ASPI, S&P SL20 and market open/closed state refresh from the public CSE API "
                f"every {live['intervalSeconds']} seconds while the market is open. Last successful "
                f"update: {live['lastUpdated']}. Company prices, sectors and fundamentals remain "
                f"snapshot-based as of {live.get('stockDataAsOf') or as_of}."
            )
        else:
            badge = "CLOSED"
            mode = "MARKET CLOSED"
            status_code_live = "MARKET CLOSED — PUBLIC CSE API VALUES"
            note = (
                f"The market is closed. ASPI, S&P SL20 and market status were last refreshed from "
                f"the public CSE API at {live['lastUpdated']} and reflect the last session. "
                f"No LIVE badge is shown while the market is closed. Company prices, sectors and "
                f"fundamentals remain snapshot-based as of {live.get('stockDataAsOf') or as_of}."
            )
        result["active"].update({
            "mode": mode,
            "badge": badge,
            "status": status_code_live,
            "isStale": not market_open,
            "source": "Colombo Stock Exchange public API (cse.lk/api)",
            "sourceUrl": "https://www.cse.lk/",
            "asOf": live["asOf"],
            "publishedAt": live["asOf"],
            "fetchedAt": live["lastUpdated"],
            "ageHours": round((live.get("ageSeconds") or 0) / 3600.0, 2),
            "marketStatus": live["marketStatus"],
            "note": note,
            "licenceNote": (
                "Public CSE website/API values refreshed at runtime; this is not presented as a "
                "licensed real-time redistribution feed."
            ),
        })
    elif live.get("lastError"):
        result["active"]["note"] += (
            f" Live refresh is currently unavailable ({live['lastError']}); showing the last "
            f"good values as of {result['active'].get('asOf')} with snapshot provenance."
        )
        result["active"]["isStale"] = True

    # DB-backed snapshot refresh diagnostics (separate from the 2-minute live
    # index/status refresh). Failures keep the previous snapshot and surface here.
    snapshot = snapshot_refresh.public_status()
    result["lastSnapshotAttempt"] = snapshot.get("lastAttemptAt")
    result["lastSnapshotError"] = snapshot.get("lastError")
    result["lastSnapshotAttemptSucceeded"] = snapshot.get("lastAttemptSucceeded")
    result["lastSnapshotSuccessAt"] = snapshot.get("lastSuccessAt")
    result["snapshotRefresh"] = snapshot
    result["stockDataAsOf"] = result.get("stockDataAsOf") or snapshot.get("lastAsOf") or as_of
    return result


def status_for_client(now=None) -> dict:
    st = snapshot_status(now)
    st["feedConfig"] = cse_feed.public_config()
    st["products"] = cse_feed.products_catalog()
    return st
