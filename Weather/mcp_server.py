"""
Weather MCP Server
------------------
Exposes Napa County weather observations and NWS alerts as MCP tools.
Mirrors the watershed MCP server pattern exactly.

Tools:
  get_recent_observations(n)          Last N weather observations
  get_observations_since(hours_ago)   Observations in time window
  get_current_conditions()            Latest reading + 7-day stats
  get_active_alerts()                 Current NWS alerts for Napa County
  get_fire_risk_indicators()          Composite of conditions relevant to fire
  get_recent_observations(n)          Agent memory — past conclusions
  write_agent_observation(...)        Agent writes conclusion to DB
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from mcp.server.fastmcp import FastMCP

# Compact JSON for every tool payload. Pretty-printing spent about 30%
# of a payload on whitespace — 3,800 tokens per River run of pure
# indentation. Shared with the agents' runtime so all four serialise alike.
import sys as _sys
_sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_runtime import compact_json  # noqa: E402

# Resolve flag_rules from this file's directory rather than relying on
# sys.path[0], which is only the script's directory when this module is
# run as a script — it is also imported directly (tests, offline eval).
sys.path.insert(0, str(Path(__file__).resolve().parent))
import flag_rules  # noqa: E402
from alerts import alert_status, alerts_in_effect, local_time  # noqa: E402
import thresholds  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

DB_PATH = Path(__file__).parent / "data" / "weather.db"

mcp = FastMCP(
    "weather",
    instructions=(
        "You have access to Napa County weather observations from Napa County Airport (KAPC) "
        "and active NWS alerts. Use these tools to assess current meteorological conditions, "
        "fire weather risk, and precipitation patterns. Always call get_current_conditions "
        "first, then check get_active_alerts. For fire risk, call get_fire_risk_indicators."
    ),
)


# ---------------------------------------------------------------------------
# DB helper
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Model provenance
# ---------------------------------------------------------------------------

def _agent_model() -> str | None:
    """Model id the agent is running, from AGENT_MODEL in the environment.

    Deliberately taken from the environment rather than a tool argument. This
    value ends up in the published record's `agentModel` field, which exists
    so consumers can weight an observation by the capability of whatever
    produced it — a claim the model must not be able to make about itself.
    agent.py sets it before spawning this server; the LLM never sees it.

    None when unset, so the row records "we don't know" instead of a guess.
    """
    return os.environ.get("AGENT_MODEL", "").strip() or None


def _token_usage() -> tuple[int | None, int | None]:
    """Token counts for the call that produced this observation.

    Set by agent.py from response.usage before this server is spawned. Absent
    on a dry run or an older agent, in which case the row records NULL rather
    than a zero that would read as a real measurement.
    """
    def _n(name: str) -> int | None:
        raw = os.environ.get(name, "").strip()
        return int(raw) if raw.isdigit() else None
    return _n("AGENT_INPUT_TOKENS"), _n("AGENT_OUTPUT_TOKENS")


def _ensure_shadow_columns(conn: sqlite3.Connection) -> None:
    """Add columns to databases created before they existed."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_observations)")}
    for name, decl in (("model", "TEXT"),
                       ("rules_flagged", "INTEGER"),
                       ("rules_fired", "TEXT"),
                       ("input_tokens", "INTEGER"),
                       ("output_tokens", "INTEGER")):
        if name not in cols:
            conn.execute(f"ALTER TABLE agent_observations ADD COLUMN {name} {decl}")


def _rule_verdict(conn: sqlite3.Connection) -> tuple[int | None, str | None]:
    """Deterministic flag verdict, recorded alongside the model's own.

    Shadow only — nothing reads this to decide whether to flag. It exists so
    the disagreement between the rules and the model is measurable before
    anyone makes the rules authoritative. Never raises: a broken rule must not
    be able to fail an agent run that would otherwise have written its
    observation.
    """
    try:
        verdict = flag_rules.evaluate(conn)
        return int(verdict.must_flag), verdict.as_json()
    except Exception:
        return None, None


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _rows_to_dicts(rows) -> list[dict]:
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def get_recent_observations(n: int = 10) -> str:
    """
    Return the most recent N weather observations from Napa County Airport.
    Includes temperature, humidity, wind speed/direction, gusts, precipitation.

    Args:
        n: Number of observations to return (default 10, max 100)
    """
    n = min(n, 100)
    with _db() as conn:
        rows = conn.execute(
            """
            SELECT collected_at, obs_time, temperature_f, humidity_pct,
                   wind_speed_mph, wind_direction_deg, wind_gust_mph,
                   precip_1h_mm, text_description
            FROM observations
            ORDER BY collected_at DESC
            LIMIT ?
            """,
            (n,),
        ).fetchall()
    if not rows:
        return "No observations in database yet. Run the collector first."
    return json.dumps(_rows_to_dicts(rows))


@mcp.tool()
def get_observations_since(hours_ago: float = 24.0) -> str:
    """
    Return all weather observations from the last N hours.
    Useful for spotting trends: temperature rise, humidity drop, wind shift.

    Args:
        hours_ago: How many hours back to look (default 24)
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
    with _db() as conn:
        rows = conn.execute(
            """
            SELECT collected_at, obs_time, temperature_f, humidity_pct,
                   wind_speed_mph, wind_direction_deg, wind_gust_mph,
                   precip_1h_mm, precip_6h_mm, precip_24h_mm, text_description
            FROM observations
            WHERE collected_at >= ?
            ORDER BY collected_at ASC
            """,
            (cutoff,),
        ).fetchall()
    if not rows:
        return f"No observations found in the last {hours_ago} hours."
    return compact_json(_rows_to_dicts(rows))


@mcp.tool()
def get_current_conditions() -> str:
    """
    Return the latest weather observation plus 7-day statistical context.
    This is the primary orientation tool — call it first each run.
    """
    cutoff_7d = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()

    with _db() as conn:
        latest = conn.execute(
            """
            SELECT * FROM observations
            ORDER BY collected_at DESC
            LIMIT 1
            """
        ).fetchone()

        stats = conn.execute(
            """
            SELECT
                COUNT(*) as n_readings,
                MIN(temperature_f) as min_temp_f,
                AVG(temperature_f) as avg_temp_f,
                MAX(temperature_f) as max_temp_f,
                MIN(humidity_pct) as min_humidity,
                AVG(humidity_pct) as avg_humidity,
                MAX(wind_speed_mph) as max_wind_mph,
                MAX(wind_gust_mph) as max_gust_mph,
                SUM(precip_1h_mm) as total_precip_mm
            FROM observations
            WHERE collected_at >= ?
            """,
            (cutoff_7d,),
        ).fetchone()

    if not latest:
        return "No observations in database yet."

    result = {
        "current": dict(latest),
        "seven_day_stats": dict(stats) if stats else {},
    }
    return compact_json(result)


@mcp.tool()
def get_active_alerts() -> str:
    """
    Return currently active NWS weather alerts for Napa County.
    Includes Red Flag Warnings, Fire Weather Watches, Flood Watches, etc.
    An empty result means no active alerts — explicitly note this in your reasoning.
    """
    # Same list the flood_alert / fire_weather_alert rules evaluate and the
    # publisher puts in activeAlerts. This used to compare `expires` as a
    # string against UTC now, which dropped a Flood Watch on 2026-12-28 that
    # was in effect for another six hours; see alerts.py.
    #
    # There used to be a fallback here that returned the ten most recent
    # alerts "regardless of expiry" when none were in effect, under the same
    # heading as active ones. An expired alert is not an active one.
    #
    # Each alert also carries a status and Pacific times computed here. The
    # raw `expires` has an offset ("-08:00") and the run clock is UTC, and on
    # 2026-12-30 the agent called a Flash Flood Warning with 85 minutes left
    # "expired"; see alerts.alert_status.
    now = datetime.now(timezone.utc)
    with _db() as conn:
        rows = alerts_in_effect(conn, at=now)

    if not rows:
        return "No NWS alerts in effect for Napa County."
    keep = ("event", "severity", "urgency", "headline", "onset", "ends",
            "expires", "zones")
    return compact_json({
        "checked_at_local": local_time(now),
        "note": ("Every alert here was issued by NWS for Napa County: the "
                 "collector requests only the node's Napa County zones. "
                 "Every alert listed is IN EFFECT at checked_at_local: status, "
                 "expires_local, expires_in, ends_local and ends_in are "
                 "computed in code. Quote them; never describe a listed alert "
                 "as expired, and do not work out expiry from the raw "
                 "timestamps. `ends` is when the hazard is expected to end; "
                 "`expires` is when this issuance lapses and is replaced, "
                 "usually sooner. Coastal Flood products cover the bay "
                 "shoreline, not the river."),
        "alerts": [{**{k: a.get(k) for k in keep}, **alert_status(a, now)}
                   for a in rows],
    })


def _dry_spell(conn: sqlite3.Connection) -> dict:
    """Days since the last measurable rain, searching the whole record.

    Deliberately bounded by the observation record rather than presented as a
    drought length. When no rain appears anywhere in the table the answer is
    "none in the N days we hold, and the record starts on <date>", never
    "an N-day drought" — the collector cannot see past its own first row, and
    a number that outruns its evidence is what produced the "147+ consecutive
    precipitation-free days" that synthesis had been carrying in prose while
    nothing measured it.

    A dry summer in Napa is also the seasonal norm, not an anomaly, so the
    reply says which it is rather than leaving the reader to infer.
    """
    now = datetime.now(timezone.utc)
    first = conn.execute(
        "SELECT MIN(collected_at) AS t FROM observations"
    ).fetchone()
    if not first or not first["t"]:
        return {"status": "no observations recorded"}

    record_start = first["t"]
    record_days = max(0, (now - datetime.fromisoformat(record_start)).days)

    last_rain = conn.execute(
        """
        SELECT collected_at, precip_1h_mm FROM observations
        WHERE precip_1h_mm > ?
        ORDER BY collected_at DESC LIMIT 1
        """,
        (thresholds.MEANINGFUL_RAIN_1H_MM,),
    ).fetchone()

    result = {
        "measurable_rain_threshold_mm_1h": thresholds.MEANINGFUL_RAIN_1H_MM,
        "observation_record_starts": record_start,
        "observation_record_days": record_days,
        "seasonal_note": (
            "Napa's dry season runs roughly May-October; consecutive rainless "
            "days in that span are the seasonal norm, not evidence of drought."
        ),
    }
    if last_rain:
        result["last_measurable_rain"] = last_rain["collected_at"]
        result["days_since_measurable_rain"] = max(
            0, (now - datetime.fromisoformat(last_rain["collected_at"])).days)
    else:
        result["last_measurable_rain"] = None
        result["days_since_measurable_rain"] = None
        result["note"] = (
            f"No measurable rain anywhere in the {record_days}-day observation "
            f"record. The true dry spell is at least this long and may be "
            f"longer; this collector cannot see before {record_start[:10]}, so "
            f"do not state a specific number of drought days beyond it."
        )
    return result


@mcp.tool()
def get_fire_risk_indicators() -> str:
    """
    Return a composite view of fire weather indicators from recent observations.
    Surfaces the specific metrics most relevant to fire risk:
    temperature, humidity, wind speed, wind gusts, and recent precipitation.

    High fire risk indicators: temp > 90°F, humidity < 20%, wind > 20mph, no recent rain.
    """
    cutoff_48h = (datetime.now(timezone.utc)
                  - timedelta(hours=thresholds.TREND_WINDOW_HOURS)).isoformat()
    cutoff_7d = (datetime.now(timezone.utc)
                 - timedelta(days=thresholds.DRY_SPELL_LOOKBACK_DAYS)).isoformat()

    with _db() as conn:
        latest = conn.execute(
            "SELECT temperature_f, humidity_pct, wind_speed_mph, wind_gust_mph, "
            "wind_direction_deg, precip_1h_mm, precip_24h_mm, obs_time "
            "FROM observations ORDER BY collected_at DESC LIMIT 1"
        ).fetchone()

        # Trend over last 48h
        trend = conn.execute(
            """
            SELECT
                MIN(humidity_pct) as min_humidity_48h,
                AVG(humidity_pct) as avg_humidity_48h,
                MAX(temperature_f) as max_temp_48h,
                MAX(wind_speed_mph) as max_wind_48h,
                MAX(wind_gust_mph) as max_gust_48h,
                SUM(precip_1h_mm) as total_precip_48h_mm,
                COUNT(precip_1h_mm) as precip_readings_48h,
                COUNT(*) as readings_48h
            FROM observations
            WHERE collected_at >= ?
            """,
            (cutoff_48h,),
        ).fetchone()

        # Days since meaningful precipitation (>1mm)
        last_rain = conn.execute(
            """
            SELECT collected_at, precip_1h_mm
            FROM observations
            WHERE precip_1h_mm > ? AND collected_at >= ?
            ORDER BY collected_at DESC
            LIMIT 1
            """,
            (thresholds.MEANINGFUL_RAIN_1H_MM, cutoff_7d),
        ).fetchone()

        dry_spell = _dry_spell(conn)

    if not latest:
        return "No observations available."

    result = {
        "current": dict(latest),
        f"trend_{int(thresholds.TREND_WINDOW_HOURS)}h": dict(trend) if trend else {},
        # The total used to COALESCE blanks to 0, so a window in which the
        # station reported no amounts at all read as "48h precip 0 mm" while
        # its text said light rain (2026-12-29). Now the total is null when
        # nothing was reported, and the counts say how much of the window
        # carried an amount.
        "precip_note": (
            "total_precip_48h_mm sums only the hours with a reported amount "
            "(precip_readings_48h of readings_48h). Null means no amount was "
            "reported, not 0 mm."),
        "last_significant_rain": (
            dict(last_rain) if last_rain
            else f"None in last {thresholds.DRY_SPELL_LOOKBACK_DAYS} days"
        ),
        # Generated from thresholds.py, the same module agent.py builds its
        # prompt criteria from. This block used to be typed by hand and had
        # drifted to 20% humidity / 20 mph wind / 35 mph "critical wind"
        # against a prompt that said 25% / 15 mph / 45 mph gusts, so the model
        # was reading two different rulebooks — one as instruction and one,
        # because it arrived inside the measurements, as fact.
        "dry_spell": dry_spell,
        "fire_risk_criteria": thresholds.as_dict(),
    }
    return compact_json(result)


@mcp.tool()
def get_recent_agent_observations(n: int = 5) -> str:
    """
    Return the weather agent's most recent written observations (memory).
    Call this at the start of each run for continuity with previous conclusions.

    Deliberately excludes the full `reasoning` column — summary is what a
    prior run wrote specifically to be read back as memory; reasoning is
    the audit trail and is large enough that echoing it back every run
    materially inflates token cost for no continuity benefit summary
    doesn't already provide (see River/Fire mcp_server.py for the same fix).

    Args:
        n: Number of past observations to retrieve (default 5)
    """
    with _db() as conn:
        rows = conn.execute(
            """
            SELECT observed_at, summary, flagged
            FROM agent_observations
            ORDER BY observed_at DESC
            LIMIT ?
            """,
            (n,),
        ).fetchall()
    if not rows:
        return "No previous observations recorded. This is a fresh run."
    return compact_json(_rows_to_dicts(rows))


@mcp.tool()
def write_agent_observation(
    summary: str,
    flagged: bool = False,
    reasoning: str = "",
) -> str:
    """
    Write the weather agent's observation and reasoning to the database.
    Call this at the end of each run.

    Args:
        summary:   Concise current conditions summary for the next run to read.
                   Include temp, humidity, wind, and any notable patterns.
        flagged:   True if conditions warrant attention (fire risk, flood risk,
                   significant weather event).
        reasoning: Full reasoning including which thresholds were considered.
    """
    now = datetime.now(timezone.utc).isoformat()
    with _db() as conn:
        _ensure_shadow_columns(conn)
        rules_flagged, rules_fired = _rule_verdict(conn)
        in_tok, out_tok = _token_usage()
        conn.execute(
            """
            INSERT INTO agent_observations (observed_at, summary, flagged, reasoning, model,
                 rules_flagged, rules_fired, input_tokens, output_tokens)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (now, summary, int(flagged), reasoning, _agent_model(),
             rules_flagged, rules_fired, in_tok, out_tok),
        )
        conn.commit()
    return json.dumps({"status": "ok", "observed_at": now})


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Weather MCP Server")
    parser.add_argument("--http", action="store_true", help="Run over HTTP")
    parser.add_argument("--port", type=int, default=8001)
    args = parser.parse_args()

    if args.http:
        mcp.run(transport="streamable-http", port=args.port)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
