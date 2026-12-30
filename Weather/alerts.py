"""
NWS alerts in effect — Weather
------------------------------
The one definition of "this alert is active" for the Weather node. The agent's
tool (mcp_server.get_active_alerts) and the flood/fire alert rules
(flag_rules) both read it, so the model and the arithmetic see the same list.

They used to disagree, and with the publisher too. On 2026-12-28 the weather
record's activeAlerts listed a Flood Watch, its flood_alert rule fired on that
Flood Watch and on a Coastal Flood Warning that had already expired, and its
summary said no Flood Watch was listed. Synthesis reported all three and could
not reconcile them. There were three causes:

  - The tool compared `expires` to the current time as strings. NWS writes
    `expires` with a local offset ("2026-12-28T15:00:00-08:00") and the clock
    was UTC ("2026-12-28T17:20:11+00:00"), so a watch good until 23:00 UTC
    sorted as already expired and was dropped from what the model saw.
  - The rules counted every alert collected in the 48h trend window, expired
    or not.
  - The rules matched by substring, so "Coastal Flood Watch" matched
    "Flood Watch". Coastal products cover the bay shoreline, not the river.

The publisher's _fetch_active_alerts (ATProto/publisher.py) already parsed the
times. This module follows it: seen within ALERT_MAX_AGE_HOURS of the anchor,
not seen after it, and not expired at it. An expiry that won't parse is kept.

Every alert in the table came from /alerts/active?zone=<the node's Napa County
zones>, so an alert being here means NWS issued it for Napa County.
"""

import sqlite3
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    _PACIFIC = ZoneInfo("America/Los_Angeles")
except Exception:          # no tz database: give UTC rather than guess
    _PACIFIC = None

# Matches READING_MAX_AGE_HOURS in ATProto/publisher.py, which decides what
# goes into activeAlerts. A separate deployment, so a separate copy.
ALERT_MAX_AGE_HOURS = 6.0


def parse_iso(value) -> datetime | None:
    """ISO8601 as an aware datetime; naive is read as UTC. None if unparseable."""
    if value is None or value == "":
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(r[1] == column for r in conn.execute(f"PRAGMA table_info({table})"))


def alerts_in_effect(conn: sqlite3.Connection,
                     at: datetime | None = None,
                     max_age_hours: float = ALERT_MAX_AGE_HOURS) -> list[dict]:
    """Alerts in effect at *at* (default now), newest poll of each alert_id.

    Returned newest first, as dicts with event, severity, urgency, headline,
    onset, ends, expires and zones. `ends` is when NWS expects the hazard to
    end; `expires` is when this issuance of the product lapses and is usually
    much sooner. It is None on rows collected before the column existed.
    """
    at = at or datetime.now(timezone.utc)
    cutoff = (at - timedelta(hours=max_age_hours)).isoformat()
    ends_col = "ends" if _has_column(conn, "alerts", "ends") else "NULL AS ends"
    rows = conn.execute(
        f"""
        SELECT alert_id, collected_at, event, severity, urgency, headline,
               onset, {ends_col}, expires, zones
        FROM alerts
        WHERE collected_at >= ? AND event IS NOT NULL AND event != ''
        ORDER BY collected_at DESC
        """,
        (cutoff,),
    ).fetchall()

    out: list[dict] = []
    seen_ids: set[str] = set()
    for r in rows:
        r = dict(zip(("alert_id", "collected_at", "event", "severity", "urgency",
                      "headline", "onset", "ends", "expires", "zones"), tuple(r)))
        if r["alert_id"] in seen_ids:
            continue
        seen_ids.add(r["alert_id"])
        collected = parse_iso(r["collected_at"])
        if collected is not None and collected > at:
            continue
        expires = parse_iso(r["expires"])
        if expires is not None and expires < at:
            continue
        r["event"] = r["event"].strip()
        out.append(r)
    return out


def matches(event: str, names) -> bool:
    """Exact, case-insensitive match of an NWS event name against *names*.

    Exact on purpose: "Coastal Flood Watch" is not a "Flood Watch".
    """
    low = (event or "").strip().lower()
    return any(low == n.lower() for n in names)


def local_time(dt: datetime | None) -> str | None:
    """'10:45 PM PST Dec 29', or UTC when there is no tz database."""
    if dt is None:
        return None
    if _PACIFIC is None:
        return dt.astimezone(timezone.utc).strftime("%H:%M UTC %b %d")
    return dt.astimezone(_PACIFIC).strftime("%I:%M %p %Z %b %d").lstrip("0")


def _span(minutes: float) -> str:
    minutes = int(round(minutes))
    h, m = divmod(abs(minutes), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def alert_status(alert: dict, at: datetime) -> dict:
    """Whether *alert* is in effect at *at*, decided here rather than by a model.

    On 2026-12-30 the weather agent ran at 05:20 UTC (21:20 PST), was handed a
    Flash Flood Warning with expires "2026-12-29T22:45:00-08:00", and wrote
    "Flash Flood Warning (expired 12/29 22:45 PST)". It had 85 minutes left.
    Synthesis repeated the claim an hour later, still before 22:45. Comparing a
    UTC clock with a Pacific offset is the arithmetic that went wrong in
    alerts_in_effect before; a model does it no better.

    Returns status ("in effect" or "expired"), expires_local and ends_local in
    Pacific time, and the minutes left until each, negative once passed.
    """
    expires = parse_iso(alert.get("expires"))
    ends = parse_iso(alert.get("ends"))
    out: dict = {"status": "expired" if expires is not None and expires < at
                 else "in effect"}
    if expires is not None:
        left = (expires - at).total_seconds() / 60.0
        out["expires_local"] = local_time(expires)
        out["expires_in"] = (_span(left) if left >= 0
                             else f"passed {_span(left)} ago")
    if ends is not None:
        left = (ends - at).total_seconds() / 60.0
        out["ends_local"] = local_time(ends)
        out["ends_in"] = (_span(left) if left >= 0
                          else f"passed {_span(left)} ago")
    return out
