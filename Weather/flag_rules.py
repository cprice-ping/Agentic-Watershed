"""
Deterministic flag rules — Weather
----------------------------------
Evaluates agent.py's fire-weather and flood flag criteria in code. Every one
of them is a numeric comparison over columns the collector already stores, or
the presence of a named NWS alert.

Weather is the domain where the local-SLM trial failed worst (CONTEXT.md,
2026-07-16): qwen3.5:4b flagged true against conditions meeting none of the
criteria — 60.8°F, 72.2% humidity, no active alerts — justifying it with
"compound risk factors" that appear nowhere in the prompt. The finding
recorded at the time was that the failure did not correlate with task
difficulty, on the domain whose rules are the simplest. Rules this mechanical
are a poor use of a language model's judgment.

Currently SHADOW ONLY — recorded alongside the model's own flagged value,
never overriding it.

The prompt is explicit that these apply "at ANY point in the current reading
OR the 48-hour trend data" — a lull in an ongoing wind event still warrants a
flag. The queries below therefore scan the window rather than the latest row.
"""

import json
import sqlite3
from datetime import datetime, timedelta, timezone

# Every threshold comes from thresholds.py, which agent.py's prompt and
# mcp_server.py's tool output are also generated from. Changing a number
# there changes what the model is told and what these rules enforce in the
# same edit — they used to be separate copies, and they drifted.
from thresholds import (  # noqa: E402
    TREND_WINDOW_HOURS,
    TEMP_F_MIN, HUMIDITY_MAX_PCT, WIND_MPH_MIN, HUMIDITY_ALONE, GUST_MPH_MIN,
    PRECIP_1H_MM_MAX, PRECIP_24H_MM_MAX,
    FIRE_ALERT_EVENTS, FLOOD_ALERT_EVENTS,
)

# Which alerts are in effect, and whether an event name matches, both come
# from alerts.py so these rules and the agent's tool see the same list.
from alerts import alerts_in_effect, matches  # noqa: E402


class Verdict:
    def __init__(self) -> None:
        self.fired: list[str] = []

    @property
    def must_flag(self) -> bool:
        return bool(self.fired)

    def fire(self, rule: str, detail: str) -> None:
        self.fired.append(f"{rule}: {detail}")

    def as_json(self) -> str:
        return json.dumps(self.fired)


def evaluate(conn: sqlite3.Connection) -> Verdict:
    """Evaluate every Weather flag rule over the 48h trend window."""
    v = Verdict()
    conn.row_factory = sqlite3.Row
    cutoff = (datetime.now(timezone.utc)
              - timedelta(hours=TREND_WINDOW_HOURS)).isoformat()

    # --- Active alerts -----------------------------------------------------
    # Matched on the event name rather than severity: the prompt names these
    # specific products, and severity is set per-alert by the issuing office.
    #
    # In effect now, not "collected in the 48h window", and matched exactly.
    # The window and a substring match together fired flood_alert on
    # 2026-12-28 for a Coastal Flood Warning that had expired; see alerts.py.
    # An alert is a state, not a trend: one that has ended is not grounds
    # for a flag the way a wind event's lull still is.
    fired_events: set[str] = set()
    for a in alerts_in_effect(conn):
        event = a["event"]
        if event in fired_events:
            continue
        fired_events.add(event)
        if matches(event, FIRE_ALERT_EVENTS):
            v.fire("fire_weather_alert", event)
        if matches(event, FLOOD_ALERT_EVENTS):
            v.fire("flood_alert", event)

    # --- Fire weather thresholds ------------------------------------------
    # The three-part condition has to be evaluated per row: temp, humidity and
    # wind must be met by the *same* observation, not by three different ones
    # that each happened to cross once during the window.
    row = conn.execute(
        """
        SELECT collected_at, temperature_f, humidity_pct, wind_speed_mph
        FROM observations
        WHERE collected_at >= ?
          AND temperature_f  >= ? AND humidity_pct   <= ?
          AND wind_speed_mph >= ?
        ORDER BY collected_at DESC LIMIT 1
        """,
        (cutoff, TEMP_F_MIN, HUMIDITY_MAX_PCT, WIND_MPH_MIN),
    ).fetchone()
    if row:
        v.fire("hot_dry_windy",
               f"{row['temperature_f']:.0f}F / {row['humidity_pct']:.0f}% / "
               f"{row['wind_speed_mph']:.0f}mph at {row['collected_at']}")

    row = conn.execute(
        """
        SELECT collected_at, humidity_pct FROM observations
        WHERE collected_at >= ? AND humidity_pct IS NOT NULL AND humidity_pct <= ?
        ORDER BY humidity_pct ASC LIMIT 1
        """,
        (cutoff, HUMIDITY_ALONE),
    ).fetchone()
    if row:
        v.fire("humidity_critical", f"{row['humidity_pct']:.0f}% at {row['collected_at']}")

    row = conn.execute(
        """
        SELECT collected_at, wind_gust_mph FROM observations
        WHERE collected_at >= ? AND wind_gust_mph IS NOT NULL AND wind_gust_mph >= ?
        ORDER BY wind_gust_mph DESC LIMIT 1
        """,
        (cutoff, GUST_MPH_MIN),
    ).fetchone()
    if row:
        v.fire("wind_gust", f"{row['wind_gust_mph']:.0f}mph at {row['collected_at']}")

    # --- Flood thresholds --------------------------------------------------
    for column, limit, rule in (("precip_1h_mm",  PRECIP_1H_MM_MAX,  "precip_1h"),
                                ("precip_24h_mm", PRECIP_24H_MM_MAX, "precip_24h")):
        row = conn.execute(
            f"""
            SELECT collected_at, {column} AS v FROM observations
            WHERE collected_at >= ? AND {column} IS NOT NULL AND {column} > ?
            ORDER BY {column} DESC LIMIT 1
            """,
            (cutoff, limit),
        ).fetchone()
        if row:
            v.fire(rule, f"{row['v']:.1f}mm at {row['collected_at']}")

    return v
