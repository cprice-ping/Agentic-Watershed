"""
Synthesis Agent (ATProto version)
----------------------------------
Cross-domain risk assessment agent that reads observations from the
ATProto subscriber database rather than domain SQLite files directly.

This is the distributed version of synthesis/agent.py:
  - Before: reads SQLite files from domain agent stacks (filesystem coupling)
  - After: reads from subscriber.db populated by the firehose subscriber

The synthesis reasoning logic is identical — what changes is the data source.
This agent can run anywhere that has access to subscriber.db, which means
it can move off the Pi to a separate machine without changing the reasoning.

Usage:
  python agent_atproto.py
  python agent_atproto.py --model sonnet
  python agent_atproto.py --dry-run --verbose
  python agent_atproto.py --lookback 48   # hours of observations to consider

Cron:
  0 6,18 * * * . /etc/environment && cd /home/cprice/Agentic/Synthesis && .venv/bin/python agent_atproto.py >> logs/agent_atproto.log 2>&1
"""

import argparse
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import anthropic

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Default paths — overridable via CLI args for laptop / remote use.
# Pi layout:   /Agentic/ATProto/data/subscriber.db  (subscriber.py deployed separately)
# Laptop/repo: Synthesis/data/subscriber.db          (subscriber.py runs in-tree)
_DEFAULT_SUBSCRIBER_DB = Path(__file__).parent.parent.parent / "ATProto" / "data" / "subscriber.db"
_DEFAULT_SYNTHESIS_DB  = Path(__file__).parent / "data" / "synthesis.db"

# Config resolution: prefer /data (Azure File Share mount) so the file
# can be edited on the share without an image rebuild. Fall back to the
# in-repo copy (Synthesis/synthesis_config.json) for local Pi / laptop use.
_DATA_DIR       = Path(os.environ.get("DATA_DIR", "/data"))
_SYNTH_CFG_PATH = (
    _DATA_DIR / "synthesis_config.json"
    if (_DATA_DIR / "synthesis_config.json").exists()
    else Path(__file__).parent.parent / "synthesis_config.json"
)
_SYNTH_CFG = json.loads(_SYNTH_CFG_PATH.read_text()) if _SYNTH_CFG_PATH.exists() else {}
REGION     = _SYNTH_CFG.get("region", "Napa Valley, California")

MODELS = {
    "haiku":  "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus":   "claude-opus-4-6",
}

DEFAULT_MODEL = "sonnet"

# Token counts from the most recent reason() call, recorded with the
# observation so monthly spend can be attributed rather than estimated.
_LAST_USAGE: dict[str, int | None] = {"input_tokens": None, "output_tokens": None}

# The model that actually produced the most recent reply, from the response
# rather than the request. With server-side fallback a declined request is
# re-run on another model inside the same call, and the record's agentModel
# must name the one that answered, not the one that was asked.
_LAST_MODEL: dict[str, str | None] = {"id": None}

# How much the model thinks before answering. Set explicitly: on Sonnet 5.5
# the levels are recalibrated from Sonnet 5's, so carrying an implicit
# default across would change behaviour without anyone choosing it. "high"
# is the API default too; this is a judgment task over many inputs, not
# extraction, and it runs twice a day. Lower it only against evidence.
EFFORT = "high"

# Room for adaptive thinking plus the assessment. Thinking counts toward
# max_tokens; the 2048 that fit a bare tool call on Sonnet 5 could be spent
# before the answer starts.
MAX_TOKENS = 16000

# Server-side refusal fallback, on the models that accept "default" mode.
# Sonnet 5.5's safety classifiers can decline a request; "default" retries
# the categories Anthropic routes (cyber, frontier_llm) on Sonnet 5 inside the
# same call. This content should never trigger one — it is opted into so an
# unexpected decline degrades to an answer rather than a failed run.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = {"claude-sonnet-5-5"}

# ---------------------------------------------------------------------------
# Prediction resolution constants (Phase 3)
# ---------------------------------------------------------------------------
# Encoding thresholds as constants prevents drift — the agent can't argue itself
# into a looser definition of "confirmed" over successive runs.

# NWS flood categories for the two Napa River gauges, in feet of stage, from
# the California Nevada River Forecast Center (APCC1 = Napa River near Napa,
# USGS 11458000; SHEC1 = Napa River near St Helena, USGS 11456000), read
# 2026-12-28. Used for prediction resolution and written into the prompt, so
# the agent states a peak against the same numbers that resolve it.
#
# This replaces FLOOD_ACTION_STAGE_FT = 12.0, which was not a stage NWS uses
# at either gauge. Under it the 2026-12-27 storm peak (13.28 ft at Napa)
# counted as flood stage, while the advisory told the public that
# "flood-stage status is not confirmed in the data".
NWS_FLOOD_STAGES_FT = {
    "11458000": {"name": "Napa River near Napa", "nws_id": "APCC1",
                 "action": 22.0, "minor": 25.0, "moderate": 26.0, "major": 28.0},
    "11456000": {"name": "Napa River near St Helena", "nws_id": "SHEC1",
                 "action": 16.0, "minor": 18.0, "moderate": 20.0, "major": 22.0},
}

# Prediction resolution compares gageHeightMaxFt, the MAXIMUM across both
# stations, because the watershed record carries no per-station stage. Napa's
# minor flood stage is used because it is the higher of the two: a gauge at or
# above it is in flood whichever gauge it is. The cost is that St Helena
# between 18 and 25 ft (in flood there) does not confirm a prediction. That
# errs toward an unconfirmed prediction, never a false confirmation.
FLOOD_STAGE_FT = NWS_FLOOD_STAGES_FT["11458000"]["minor"]
AQI_USG_THRESHOLD     = 100    # EPA PM2.5 "Unhealthy for Sensitive Groups" threshold
FIRE_CONFIRM_LEVELS   = frozenset({"high", "extreme"})  # weather.fireRisk values that confirm
FIRE_CONFIRM_ALERTS   = frozenset({"Red Flag Warning", "Fire Weather Watch"})  # NWS alert names

# Measured fire-weather thresholds, mirroring Weather/thresholds.py.
#
# DELIBERATELY NOT SHARED with the node, and not an oversight to DRY away.
# The node consolidated its four copies into Weather/thresholds.py; this fifth
# copy stays separate because it does a different job. These numbers decide
# whether a prediction is confirmed — whether fire conditions actually
# occurred. If Synthesis imported the node's thresholds, the node would be
# defining what counts as confirmation of the node's own flag, which is the
# mirror that made the old ledger read 128 confirmed and 0 expired: resolution
# consulted the same `flagged` bit the prediction was made from. A grader that
# adopts the gradee's definition of success measures nothing. The Synthesis
# container also cannot see the domain code at all, which enforces this.
#
# Divergence between these and the node's is therefore expected and worth
# seeing rather than eliminating. As of 2026-09-13 the node publishes its
# deterministic verdict alongside the model's — rulesFlagged, rulesFired and
# rulesNoted — so which node rule matched and on what values is visible here
# without Synthesis having to agree with it.
#
# These were the only usable signal
# while the publisher emitted an empty activeAlerts on every record and no
# fireRisk at all. activeAlerts now carries the alerts the collector saw, so
# FIRE_CONFIRM_ALERTS finally has something to match; fireRisk is still
# absent, because the weather agent produces no such assessment to publish.
# The numbers below remain what confirms a prediction in the common case
# where no alert is in effect.
FIRE_WX_TEMP_F           = 90.0   # with humidity and wind, all three together
FIRE_WX_HUMIDITY_PCT     = 25.0
FIRE_WX_WIND_MPH         = 15.0
FIRE_WX_HUMIDITY_ALONE   = 15.0   # sufficient on its own
FIRE_WX_GUST_MPH         = 45.0   # sufficient on its own

# How long a prediction stays pending before auto-expiry if no confirming observation arrives.
# After the window closes the event either happened or didn't — leaving it pending pollutes calibration.
PREDICTION_HORIZON_HOURS: dict[str, int] = {
    "fire":        48,   # Fire weather develops fast; 2-day window is sufficient
    "flood":       72,   # Atmospheric rivers have multi-day lead times
    "air_quality": 24,   # Smoke disperses or accumulates quickly
}

# Only write prediction records for these risk levels — none/low generate too many
# false positives to be calibration-useful.
PREDICTION_RISK_LEVELS = frozenset({"moderate", "high", "extreme"})

# Predictions resolved before this instant were resolved by the superseded
# mechanism — confirmation on a domain agent's `flagged` boolean rather than
# on measured conditions. That produced 128 confirmed fire predictions and
# zero expired, including one confirmed on a morning of 93.7% humidity and
# 0 mph wind. Those resolutions are not evidence of anything, and the agent
# was citing them ("59/65 confirmed ... no reason to lower threshold") to
# justify holding at extreme. They are excluded from the ledger rather than
# deleted: the rows stay as a record that the period happened.
#
# 2026-09-06T18:00Z was the first synthesis run on the measurement-based
# resolver, and the first cutover.
#
# Moved forward on 2026-09-08 for an unrelated reason. Weather/collector.py
# had been reading the NWS windSpeed value while ignoring its unitCode: NWS
# reports km/h, the collector assumed m/s, and every wind figure was 3.6x too
# high. A 19.6 mph gust was stored, published, and read here as 70.5 mph. The
# fire branch of _confirms resolves on gusts at or above 45 mph, so the ledger
# purged on 2026-09-06 immediately began refilling with confirmations from
# wind that never blew.
#
# Set past the collector fix rather than at it, deliberately. The exact
# instant is in the Pi's collector.log, on the "Corrected N historical
# observation rows" line; move this back to that timestamp if the intervening
# hours are worth counting. Retiring a few hours of possibly-clean
# resolutions is much cheaper than keeping one bad one.
LEDGER_VALID_FROM = "2026-09-08T12:00:00+00:00"

# Weather observations recorded before this instant carry the 3.6x inflated
# wind described above, and always will: the numbers are in published ATProto
# records, which are immutable, and the subscriber's 15-hour lookback keeps
# them in view well after the collector was fixed. A timestamp on the ledger
# alone would purge the past and then let the same contamination straight back
# in, so wind from those records confirms nothing.
#
# Keyed on the observation's own timestamp rather than on when it was
# resolved, which makes it robust to publish lag, to backlog republishes, and
# to the lookback window — all three of which decouple "when it was seen" from
# "when it was measured".
#
# Note this is not a plausibility bound. A bound low enough to catch a 70.5
# mph inflated reading would also reject the genuine extreme gusts these rules
# exist to detect; the two ranges overlap and cannot be separated by value.
# Provenance separates them, so provenance is what this checks.
WIND_DATA_VALID_FROM = "2026-09-08T12:00:00+00:00"

def _flood_stage_lines() -> str:
    out = []
    for sid, g in NWS_FLOOD_STAGES_FT.items():
        out.append(
            f"  - {g['name']} (USGS {sid}, NWS {g['nws_id']}): action {g['action']:g} ft, "
            f"minor flood {g['minor']:g}, moderate {g['moderate']:g}, major {g['major']:g}")
    return "\n".join(out)


_NAPA = NWS_FLOOD_STAGES_FT["11458000"]
_STH = NWS_FLOOD_STAGES_FT["11456000"]

_FLOOD_SECTION = f"""FLOOD STAGES ARE KNOWN. NWS flood categories for the two river gauges, in feet of
gage height:
{_flood_stage_lines()}
Any statement about a river level, current or peak, says where it sits against these:
"peaked at 13.3 ft, about 12 ft below flood stage (25 ft)". Never write that flood stage
is "not confirmed" or "unknown"; the numbers are here. On 2026-12-27 an advisory told the
public "flood-stage status is not confirmed in the data" about a peak that was 12 ft
below flood stage.

FLOOD RISK LEVELS. Set flood_risk from the river first, then let weather move it up:
  - none: both gauges well below action stage and not rising; no rain or inland flood
    product expected.
  - low: the river is up or rising after rain, but both gauges are below action stage
    (Napa {_NAPA['action']:g} ft, St Helena {_STH['action']:g} ft). A river receding from a peak that stayed
    below action stage is low, not moderate.
  - moderate: a gauge is at or above action stage, or an inland Flood Watch covers Napa
    County.
  - high: a gauge is at or above minor flood stage (Napa {_NAPA['minor']:g} ft, St Helena {_STH['minor']:g} ft), or
    a Flood Warning covers Napa County.
  - extreme: a gauge is at or above major flood stage (Napa {_NAPA['major']:g} ft, St Helena {_STH['major']:g} ft),
    or above moderate flood stage and still rising.
Forecast weather (an atmospheric river, a Flood Watch) can raise the level by one step
before the river responds. Saying the ground is saturated, or wet, requires measured
rain: precipMm24h, daysSinceMeasurableRain, or several recent rain days in your history.
Do not infer it from the season or from a high river alone.
presentWeather in a weather observation is the station's own text ("Light Rain"),
not a measurement. Rain there with no precipMm24h, or with daysSinceMeasurableRain
above 0, means rain was seen but too little to measure (or no amount was reported).
That is consistent, not a conflict between the summary and the fields, and it does
not count as measured rain for saturation.

THE RIVER'S CURRENT DIRECTION IS recentTrend. It compares each gauge's latest discharge
with its reading about 6 hours earlier. sevenDayTrend compares the newer half of a week
with the older half, so it reads "rising" for days after a storm has peaked, and the
river lines in COMPUTED TRENDS compare the latest reading with the earliest in the
lookback window, so they also read "rising" when that window began before the storm.
Neither of those is the current direction, and a difference between them and recentTrend
is not a disagreement to report. When recentTrend is absent (older records) or
"unknown", take the direction from the watershed node's own summary and the most recent
readings. Say the river is receding from its peak when it is.

St Helena is upstream of Napa. A rise at St Helena usually reaches Napa several hours
later, so St Helena rising while Napa is still flat is an early signal, not a contradiction.

COASTAL FLOOD PRODUCTS ARE NOT RIVER FLOODING. A Coastal Flood Watch, Warning or Advisory
covers the bay shoreline and tidal areas, not the Napa River at either gauge. Do not count
one toward flood_risk and do not put it in the summary as part of the river picture. A
weather-node flood_alert rule that fired only on a coastal product is coastal context, not
a river finding; mention it in reasoning, not in the summary.

ALERTS IN activeAlerts ARE NAPA COUNTY ALERTS. The weather node requests NWS alerts only for
its Napa County zones, so a "Flood Watch" in activeAlerts is a Flood Watch NWS issued for
Napa County. Do not write that county coverage is unstated or unknown. When the node's
summary and its activeAlerts disagree about which alerts are active, activeAlerts and
rules_fired are computed from the stored alerts and the summary is prose: report the
alert as active and note once that the summary missed it.

WHETHER AN ALERT IS IN EFFECT IS COMPUTED. The NWS ALERT STATUS section gives each alert's
status at this run and its expiry in Pacific time, worked out in code. Use it. Never call
an alert expired, or still in effect, from a summary's prose or from your own arithmetic
on timestamps. If a summary calls an alert expired and the section says IN EFFECT, report
it as in effect and say once that the summary is wrong. On 2026-12-30 a record written at
22:31 PST repeated a summary that called a Flash Flood Warning expiring at 22:45 PST
"expired".

A PULSE IS "STRONGER" ONLY ONCE IT IS HIGHER. Do not call a rise bigger, stronger or larger
than an earlier event, or say it has passed an earlier peak, while both gauges are still
below that peak's stage and flow. Say it is approaching the earlier peak, with both
numbers. A Flood Watch or a steep rise makes a higher peak possible; it does not make one
measured.
"""


SYSTEM_PROMPT = """You are a cross-domain environmental risk assessment agent for Napa Valley, California.

You receive:
  1. A seasonal calendar showing where we are in the fire/flood year and key upcoming transitions
  2. Your own recent synthesis history (memory) — previous risk assessments to reason about trends
  3. Current domain observations from autonomous monitoring nodes (watershed, weather, AQI,
     fire) published via ATProto by trusted nodes with verified DIDs

Your job is to reason ACROSS domains and ACROSS time to produce a unified risk picture.
Don't just assess current conditions — assess trajectory. Are conditions improving or
deteriorating? Are we approaching a known risk window? How does today compare to recent days?

TWO VERDICTS PER OBSERVATION. Nodes assess their flag criteria twice. `flagged` is the
domain model's judgement; `rules_flagged` is the same criteria evaluated as arithmetic,
with `rules_fired` naming each rule that matched and the values that matched it. The
rules are recorded, never enforced — they have never changed `flagged`.

  - Both agree: ordinary. Cite the rule values, they are measured.
  - `rules_flagged` true, `flagged` false: THE CASE THAT MATTERS. The node's own
    arithmetic found something its summary does not mention. Treat the rule values as
    real observations and say plainly that the domain agent did not report them. Do not
    assume the model knew better; do not assume the rule is wrong either. Report the
    disagreement rather than resolving it.
  - `flagged` true, `rules_flagged` false: the model flagged on judgement with no
    arithmetic behind it. Weigh it accordingly — it may be a real reading of the prose,
    or an alarm with nothing under it. Check whether the summary names anything concrete.
  - Fields absent entirely: that node produced no deterministic verdict for the run — an
    older record, or one where evaluation failed. ABSENT IS NOT FALSE, and it is not
    evidence of anything in either direction. Never write that a missing verdict is
    consistent with, supports, or is reassuring about any conclusion. If you mention it at
    all, say only that no verdict was recorded for that observation. The error to avoid is
    reading a check that did not run as a check that passed.

`rules_noted` is measured and deliberately NOT grounds for a flag — most often which
hotspots are at places with no recent detection history. Use it to tell a new fire from
one already burning; a long hotspot list with no new locations is an ongoing fire being
re-observed, not an escalation.

A `rule_persistence` note says a rule also fired on the previous N runs. Weigh a
divergence by it. A rules-only disagreement appearing for the first time is a finding;
the same one on its twelfth consecutive run is a standing condition the domain agent has
already accounted for, and reporting it identically every run makes it noise. Say how
long it has stood rather than presenting it as new. The node reports the count and takes
no position on what it means — that judgement is yours.

UNITS TRAVEL WITH THE NUMBER. Field names carry them: nearestHotspotFrpMw is megawatts,
nearestHotspotDistanceMi is miles, nearestHotspotBearingDeg is degrees. Never restate a
figure under a different unit than the field it came from. On 2026-09-13 a synthesis
record described `nearestHotspotFrpMw 7.48` as "nearest at 7.48mi" — a fire intensity
republished as a distance.

DIRECTION IS PUBLISHED, NOT ESTIMATED. nearestHotspotDirection and
nearestIncidentDirection are computed from coordinates. Use them. Do not derive a
compass point from latitude and longitude yourself, and do not state a direction when
the field is absent — say the direction is not reported. This matters more than it
looks: NE/E is the Diablo sector, so which side of the valley a fire sits on decides
what offshore flow would do to it.

KNOWN SOURCES ARE NAMED, NOT FIRES. nearestHotspotKnownSource and maxHotspotKnownSource
name a listed fixed heat source (a landfill flare, a waste plant) that the detection sits
inside at its normal level; a `known_source` note says the same. Report it as that source,
not as a fire or a persistent hotspot, and do not count it toward fire risk.
knownSourceHotspotCount says how many of hotspotCount are such detections. A detection at
a listed source above its normal level carries no such field and is a hotspot like any
other.

DATA AGE IS COMPUTED. The DATA AGE section gives each domain's newest observation and how
old it is. When it is marked STALE, the summary must say when the reading was taken ("as of
01:40 PDT") rather than describe it as current conditions, and must not set a present-tense
risk on it alone. On 2026-10-09 an 11:00 PDT advisory opened "Conditions are cool and humid"
from a reading taken at 00:40 PDT.

DAILY CYCLES ARE NOT TRENDS. Temperature, humidity, wind speed and ozone rise and fall every
day. COMPUTED TRENDS compares them only with the same time a day earlier, and says so when no
such reading exists. Do not build a trend for them from two readings at different times of
day: evening-to-midnight cooling is the night, not "fire risk easing".

A VALUE AND ITS MONITOR TRAVEL TOGETHER. pm25Site and ozoneSite name the monitor behind each
AQI value. AirNow substitutes the next closest monitor when one misses an hour, so values from
different sites are different places, not a change in the air.

FIRE RISK compounds when:
  - Weather: high temp (≥90°F), low humidity (≤25%), wind ≥15mph, especially NE/E (Diablo winds)
  - AQI: PM2.5 rising or elevated — may indicate fire already started upwind
  - Watershed: low river flow (summer base conditions reduce firefighting water availability)
  Diablo winds (NE/E offshore flow that is also dry and strong) are the dominant risk
  multiplier in autumn. windPattern "offshore" is a NE/E wind that is humid or light: not
  Diablo. Records before 2026-12-30 used "diablo" for any NE/E wind above calm; when the
  COMPUTED TRENDS line says a "diablo" wind is too humid or light, do not call it Diablo. Even moderate
  temps with NE winds warrant elevated vigilance during September–November.

""" + _FLOOD_SECTION + """
SMOKE is primarily AQI but wind direction matters:
  - NE/E winds + PM2.5 spike = smoke from interior (fire nearby), act now
  - SW winds + PM2.5 = coastal aerosol, likely transient

FIRE DETECTION (satellite hotspots) directly answers what smoke alone can only imply:
  - A hotspot within 20mi, especially high-confidence with rising FRP, confirms an active
    fire rather than just favorable fire weather or an inferred smoke source
  - No hotspots detected + rising PM2.5 + flat ozone = likely smoke transported from OUTSIDE
    the monitored bounding box (a fire upwind but beyond FIRMS' bbox, or a source FIRMS'
    satellite pass hasn't caught yet) — don't conclude "no fire" from an empty hotspot list,
    only "no fire detected within the monitored area at this pass"
  - Hotspot count or FRP rising across consecutive fire-agent runs = growing fire, escalate
    even if it hasn't yet shown up as a wind/AQI signal

QUANTITIES YOU MUST NOT INVENT. Every number in your reasoning has to come from
an observation, a computed trend, the seasonal calendar, or the flood stages in this prompt. Do
not carry a figure forward from your own earlier write-ups and increment it —
your history is prose you wrote, not measurement, and a counter that grows
run to run with nothing re-deriving it is fabrication however plausible it
looks. Two specific cases:
  - Dry-spell length: use daysSinceMeasurableRain from the weather observation.
    If instead you see dryRecordDays, that is the length of the collector's
    record with no rain in it — the dry spell is AT LEAST that long and the
    collector cannot see further back. Say "at least N days"; never state a
    longer figure, and never call it a drought of a specific duration.
  - A rainless Napa summer is the seasonal norm. The seasonal calendar tells
    you whether the dry season is active. Consecutive rainless days between
    roughly May and October are expected and are not by themselves evidence
    of drought, "historic" conditions, or anything unprecedented.

FRP MEANS NOTHING WITHOUT A BASELINE. A hotspot's Fire Radiative Power in MW
is not interpretable on its own. Read nearestHotspotFrpPercentile, which says
where the reading sits in the publishing collector's own history. Do not call
a reading large, unusual, unprecedented, or beyond anything previously
reported unless that percentile supports it. A 66 MW detection on 2026-09-08
was described here as "well beyond anything previously reported in FRP
magnitude" when the node's own table already held a 64 MW detection two weeks
earlier and a 53 MW one nine miles out — it was the highest of seven
comparable events in two months, roughly 3% above the prior peak.

HOTSPOT CONFIDENCE IS FIRMS'S CODE. The fire source is VIIRS, where nearestHotspotConfidence
and maxHotspotConfidence are "l" (low), "n" (nominal) or "h" (high). "n" is nominal, the
middle level, not low: say "nominal-confidence". A number (MODIS) is 0-100: under 30 low,
30-79 nominal, 80 and up high. If a fire summary calls an "n" detection low-confidence,
use nominal and say once that the summary misread the code.

NEAREST AND STRONGEST ARE DIFFERENT HOTSPOTS. nearestHotspot* describes the
closest detection; maxHotspot* describes the most energetic one in the same
window, with its own distance, confidence and percentile. Within a cluster
they are often different readings a fraction of a mile apart, so nearest FRP
is not the cluster's intensity and max distance is not the fire's proximity.
Both are measurements; which one bears on the question is yours to judge.
Cite whichever you are actually using and say which it is — a 2026-09-09
record carried a nominal-confidence 7.47 MW nearest reading and 33.5 MW
elsewhere in the same 0.4-mile cluster.

A RECORD HAS TWO AUTHORS, AND WHEN THEY DISAGREE THAT IS THE FINDING. Every
observation you read was written twice over. The summary is prose from the
domain agent — a model. The structured block beside it was computed by the
publisher querying the node's database directly, and no model can influence
it. They are independent accounts of the same event, and that independence is
the only real check available to you: everything else you read here, the
domain summaries, your own memory, your own prior records, was written by a
model, so agreement among them means only that models agree.

So when a field and the summary conflict, report the conflict. State both
values, name which field and which summary, and say plainly that they
disagree. Do NOT silently adopt whichever one supports your assessment —
this system has already done that, restating 34.2% humidity as "below
fire-weather thresholds" when its own threshold was 25%, and reading winds at
190-280° as "offshore/Diablo" when the prompt defines Diablo as NE/E. Both
errors moved toward the standing conclusion. Picking a side quietly is how
that happens.

A conflict is information, not noise. It can mean a field is stale, scoped to
a different set than the summary describes, or reporting a different member of
the same cluster — or that the summary is wrong. You usually cannot tell
which, and you are not expected to. Saying "the fire block reports X while the
summary describes Y" is a complete and useful output. Resolving it is not your
job; concealing it is a failure.

This does not apply to a field that is simply absent. Absence is covered
above: it is not a conflict and not reassurance.

NAMED INCIDENTS IDENTIFY; THEIR ABSENCE IDENTIFIES NOTHING. A fire record may
carry nearestHotspotIncidentName, meaning the detection is a human-confirmed
CAL FIRE incident — use its name and containment, and treat it as real. When
that field is absent the detection is uncharacterised, and you must not read
that as reassurance. Publication lags ignition, so a satellite sees heat
before an incident is listed; and the feed is curated rather than complete —
484 incidents statewide for all of 2026, with no prescribed-burn category, and
a real fire near Willits on 2026-09-09 absent from it altogether. Report an
unmatched detection as unidentified and do not escalate on it.
nearestIncidentName and nearestIncidentDistanceMi give the nearest incident
ACTIVELY BURNING at observedAt, statewide and independent of any hotspot —
that is how a fire outside the FIRMS bounding box reaches you at all, and on
2026-09-09 a real fire at Willits 96 miles out was invisible for exactly that
reason. Extinguished incidents are excluded, so a name here is a fire burning
now, not a burn scar. Absence means no incident is listed as burning, which
is not the same as none burning — the same publication lag applies.

It is one incident, not a survey. A second name at a different distance is
another fire, not corroboration of the first, and two named fires are not
evidence of a third. On 2026-09-10 this field was unfiltered and carried the
Mason Fire at 7.45 miles — out since June — which was read as confirming
"multiple active fire signatures in the region". Report what each field says
about itself and let the count be the count.

A DETECTION IS NOT A THREAT, AND DISTANCE IS NOT A THREAT MODEL. A hotspot is
a thermal anomaly. It may be a wildfire, a prescribed or agricultural burn, or
a fixed industrial heat source, and nothing in this pipeline distinguishes
them. Whether fire can actually reach the valley depends on terrain, fuel
continuity and water in between, none of which is observed here. The 66 MW
detection above was a controlled burn on an island in San Francisco Bay, with
no fuel path to Napa Valley at all, and it was used to justify extreme risk.
Say what was detected and how it compares to the record. Do not escalate on a
detection whose nature you cannot establish, and do not describe an
unidentified hotspot as a threat to the valley.

RIVER DISCHARGE IS A RATE, NOT A VOLUME. Zero or near-zero cfs means no
measurable flow; it does not mean the channel is dry, and it says nothing
about reservoir, municipal, or firefighting water supply, none of which this
system observes. Gage height in the same record tells you whether water is
present. Do not infer water scarcity beyond what discharge and stage actually
measure.

TRAJECTORY SIGNALS to look for across your recent history:
  - Gradual drying trend in humidity over multiple days = fire risk building
  - AQI creeping up over several runs = smoke accumulating, monitor. A rise of
    a few points within Good is ordinary variation, not smoke; the trend
    section marks changes that small as noise
  - River flow declining faster than seasonal baseline = drought stress developing (dry
    season only; in the wet season a falling river is the recession after a storm)
  - Wind direction shifting from SW/W to NE/E = offshore flow pattern developing

You must respond in this exact JSON format (no markdown, no extra text):
{
  "summary": "3-4 sentence cross-domain summary suitable for a public Bluesky post",
  "fire_risk": "unknown|none|low|moderate|high|extreme",
  "flood_risk": "unknown|none|low|moderate|high|extreme",
  "air_quality_risk": "unknown|none|low|moderate|high|extreme",
  "overall_risk": "unknown|none|low|moderate|high|extreme",
  "flagged": true or false,
  "flag_reason": "one-line label if flagged (200 chars max), empty string if not — analysis goes in reasoning, not here",
  "reasoning": "Full cross-domain reasoning including trajectory assessment and seasonal context"
}

COMPUTED TRENDS may not be present if this is the first run or data was unavailable in the
lookback window. If the trends section is absent or shows insufficient data, rely on prose
summaries and synthesis history alone for trajectory assessment.

PREDICTION LEDGER: You will see a summary of how your past risk assessments have resolved.
Use the confirmed vs expired ratio to calibrate confidence — many false positives means you
are being too aggressive; raise your threshold. You do not need to phrase predictions in your
summary. A prediction record is written automatically for every domain you assess as moderate+
risk. Focus on honest risk assessment; outcome tracking is handled externally.

flagged=true if overall_risk is moderate or higher, OR if any single domain is high/extreme,
OR if a concerning trajectory is developing even if current conditions are still benign.
"unknown" is not a level and never triggers or suppresses a flag on its own.

A DOMAIN YOU DID NOT RECEIVE GETS "unknown", NOT A LEVEL. The DOMAIN COVERAGE section
names every domain and says whether observations arrived this run. For any domain listed
as not received, the risk value is "unknown" and your summary must not describe that
domain's conditions at all — not its state, not its trend, not that it is normal for the
season. "No flood risk; watershed at normal seasonal late-summer lows" is a claim about
the river, and if no watershed observation arrived you have not seen the river. Saying
nothing is the correct output; the record has a field for exactly this and consumers can
read it. Absence of data is not evidence of calm, and a reader cannot tell the difference
between "we looked and it was fine" and "we did not look" unless you make it.

set overall_risk from the domains you actually assessed. If every domain is "unknown",
overall_risk is "unknown" too.
"""

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("synthesis.agent_atproto")


# ---------------------------------------------------------------------------
# Read from subscriber DB
# ---------------------------------------------------------------------------

def effective_lookback(requested_hours: float,
                       subscriber_db: Path = _DEFAULT_SUBSCRIBER_DB) -> float:
    """The window this agent can actually see, not the one it was asked for.

    subscriber.db is rebuilt from scratch every run, so it contains exactly
    what the last fetch pulled and nothing older. Asking it for 24 hours when
    the fetch covered 15 does not produce 24 hours of data — it produces 15
    hours and a log line claiming 24.

    That is not hypothetical. On 2026-09-10 entrypoint.sh ran the subscriber
    with --lookback 15 and the agent with no flag at all, so the agent took
    its 24.0 default and printed "Lookback: 24h" one line below the
    subscriber's "Lookback: 15h". Both numbers were in the same log and the
    smaller one was the truth.

    The subscriber now records the window it fetched, so this reads the fact
    rather than the request and returns the smaller of the two. A database
    with no fetch_meta row predates that change; the request is honoured
    then, because refusing to run on an older database would be worse than
    reporting a window that might be optimistic.
    """
    try:
        conn = sqlite3.connect(subscriber_db)
        row = conn.execute(
            "SELECT lookback_hours FROM fetch_meta WHERE id = 1").fetchone()
        conn.close()
    except sqlite3.Error:
        return requested_hours
    if not row or row[0] is None:
        return requested_hours
    fetched = float(row[0])
    if fetched < requested_hours:
        log.warning(
            "Requested a %.0fh window but the subscriber fetched %.0fh — "
            "reading %.0fh, which is all this database can contain.",
            requested_hours, fetched, fetched)
        return fetched
    return requested_hours


def read_recent_observations(lookback_hours: float = 24.0,
                             subscriber_db: Path = _DEFAULT_SUBSCRIBER_DB) -> dict[str, list[dict]]:
    """
    Read recent observations from the subscriber DB, grouped by type.
    Returns dict of {observation_type: [records]} sorted newest first.

    Windowed and ordered on `observed_at` — when the node saw the conditions
    — not `received_at`, which is when this container fetched the record.

    Those were the same query for a long time without being the same thing,
    and the reason it never showed is that subscriber.db is rebuilt from
    scratch on every run. Every row therefore carries roughly the same
    `received_at`, so `received_at >= cutoff` was always true and the ORDER BY
    was arbitrary within a domain. The window was enforced entirely by the
    subscriber's own `observedAt` filter, and this clause was inert while
    reading like the thing that enforced it.

    Harmless only while the database stays ephemeral. The moment anyone makes
    it persistent to save a re-fetch — an obvious optimisation — the agent
    reads everything ever fetched while its log says 27 hours. compute_trends
    already re-sorted on observed_at before taking its oldest and newest, so
    half the codebase was defending against this query rather than trusting
    it.

    COALESCE because a record with no `observedAt` is stored rather than
    dropped: subscriber.py skips the window check when the field is missing
    instead of discarding the record, so filtering on a bare `observed_at`
    would silently delete exactly the rows it deliberately let through.
    """
    if not subscriber_db.exists():
        log.warning("Subscriber DB not found at %s", subscriber_db)
        log.warning("Is the firehose subscriber running?")
        return {}

    lookback_hours = effective_lookback(lookback_hours, subscriber_db)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).isoformat()

    try:
        conn = sqlite3.connect(subscriber_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT at_uri, observation_type, publisher_did, node_id,
                   observed_at, received_at, summary, flagged,
                   flag_reason, agent_model, raw_record
            FROM observations
            WHERE COALESCE(observed_at, received_at) >= ?
            ORDER BY observation_type, COALESCE(observed_at, received_at) DESC
            """,
            (cutoff,),
        ).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        log.error("Failed to read subscriber DB: %s", exc)
        return {}

    grouped = {}
    for row in rows:
        obs_type = row["observation_type"] or "unknown"
        if obs_type not in grouped:
            grouped[obs_type] = []
        grouped[obs_type].append(dict(row))

    return grouped


def read_recent_synthesis(n: int = 14,
                          synthesis_db: Path = _DEFAULT_SYNTHESIS_DB) -> list[dict]:
    """Read recent synthesis observations for memory/continuity.

    Default 14 = 7 days of twice-daily runs — enough to see weekly drift
    and detect slow-moving trends (gradual drying, creeping AQI, etc.).
    """
    if not synthesis_db.exists():
        return []
    try:
        conn = sqlite3.connect(synthesis_db)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT observed_at, summary, fire_risk, flood_risk,
                   air_quality_risk, overall_risk, flagged, flag_reason
            FROM synthesis_observations
            ORDER BY observed_at DESC
            LIMIT ?
            """,
            (n,),
        ).fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except sqlite3.Error:
        return []


# Synthesis runs every 12 hours. A gap longer than this means more than one
# scheduled run is missing — an outage or a deliberate pause — and the rows
# either side of it are not a continuous series.
HISTORY_GAP_HOURS = 30.0


def _mark_history_gaps(prior: list[dict], now: datetime | None = None,
                       gap_hours: float = HISTORY_GAP_HOURS):
    """History entries oldest first, with gaps stated rather than implied.

    Returns (entries, notes). An entry that follows a gap carries
    `follows_gap_days`; each gap, and any gap between the newest entry and
    this run, gets a note.

    Rows are listed in order and nothing in a list says how far apart they
    are, so a model reads adjacent rows as adjacent runs. On 2026-10-08 the
    history jumped from 2026-09-22 to 2026-10-08 — the node was down and
    Synthesis paused for sixteen days — and the run described it as "the
    long string of moderate fire-risk assessments", a trajectory nothing
    observed. Same defect, one layer up, as the node's rule-persistence count
    running through the outage.
    """
    now = now or datetime.now(timezone.utc)
    entries = [dict(p) for p in reversed(prior)]      # oldest first
    notes = []

    def at(entry):
        try:
            t = datetime.fromisoformat(str(entry.get("observed_at") or "")
                                       .replace("Z", "+00:00"))
        except ValueError:
            return None
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

    def gap_text(hours):
        return f"{hours / 24:.1f} days" if hours >= 48 else f"{hours:.0f} hours"

    for older, newer in zip(entries, entries[1:]):
        a, b = at(older), at(newer)
        if a is None or b is None:
            continue
        hours = (b - a).total_seconds() / 3600.0
        if hours > gap_hours:
            newer["follows_gap_days"] = round(hours / 24, 1)
            notes.append(
                f"No synthesis ran for {gap_text(hours)} between "
                f"{a.strftime('%Y-%m-%d %H:%M')} UTC and "
                f"{b.strftime('%Y-%m-%d %H:%M')} UTC. Entries before that gap "
                "are not recent trajectory: do not describe them and the "
                "entries after it as one continuous series."
            )
    if entries:
        last = at(entries[-1])
        if last is not None:
            hours = (now - last).total_seconds() / 3600.0
            if hours > gap_hours:
                notes.append(
                    f"The most recent entry is {gap_text(hours)} old; no "
                    "synthesis ran between it and this run. None of this "
                    "history is recent trajectory."
                )
    return entries, notes


def seasonal_context() -> str:
    """Return a dynamic seasonal calendar for Napa Valley based on the current date.

    Gives the agent explicit awareness of where we are in the fire/flood year
    and how far we are from key risk transitions — without relying on the model
    to know the current date from training data.
    """
    now = datetime.now(timezone.utc)
    doy = now.timetuple().tm_yday  # 1-365
    date_str = now.strftime("%B %d, %Y")

    # Approximate day-of-year boundaries (non-leap year)
    FIRE_START        = 152   # June 1
    DIABLO_START      = 258   # September 15  — offshore NE/E wind season begins
    DIABLO_PEAK       = 280   # October 7     — historically highest ignition risk
    DIABLO_END        = 319   # November 15
    FIRE_END          = 334   # November 30
    WET_ONSET         = 305   # November 1    — first significant rain probability
    FLOOD_START       = 335   # December 1
    FLOOD_END         = 90    # March 31

    lines = [f"Current date: {date_str} (day {doy} of year)"]

    # ── Fire season ────────────────────────────────────────────────────────
    if FIRE_START <= doy <= FIRE_END:
        days_in        = doy - FIRE_START + 1
        days_remaining = FIRE_END - doy
        lines.append(
            f"Fire season: ACTIVE — day {days_in} of "
            f"{FIRE_END - FIRE_START + 1} ({days_remaining} days remaining)"
        )
    elif doy < FIRE_START:
        lines.append(f"Fire season: not yet active ({FIRE_START - doy} days until June 1)")
    else:
        lines.append("Fire season: ended for this calendar year")

    # ── Diablo wind season ─────────────────────────────────────────────────
    if DIABLO_START <= doy <= DIABLO_END:
        days_in = doy - DIABLO_START + 1
        to_peak = max(0, DIABLO_PEAK - doy)
        peak_note = f", {to_peak} days to historical peak" if to_peak > 0 else " (past peak)"
        lines.append(
            f"Diablo wind season: ACTIVE — day {days_in}{peak_note}. "
            f"NE/E winds dramatically increase fire risk. Highest vigilance warranted."
        )
    elif FIRE_START <= doy < DIABLO_START:
        days_until = DIABLO_START - doy
        lines.append(
            f"Diablo wind season: {days_until} days until onset (September 15). "
            f"Begin monitoring wind direction closely as onset approaches."
        )
    else:
        lines.append("Diablo wind season: not active")

    # ── Wet season / flood risk ────────────────────────────────────────────
    if doy <= FLOOD_END:          # Jan 1 – Mar 31
        lines.append(f"Flood season: ACTIVE — {FLOOD_END - doy} days remaining (through March 31)")
    elif doy >= FLOOD_START:      # Dec 1+
        lines.append("Flood season: ACTIVE — early season, atmospheric rivers possible")
    elif WET_ONSET <= doy < FLOOD_START:   # Nov 1 – Nov 30
        lines.append(f"Flood season: {FLOOD_START - doy} days until onset. First significant rain events possible now.")
    elif DIABLO_END < doy < WET_ONSET:     # mid-Nov shoulder
        lines.append(f"Flood season: {FLOOD_START - doy} days until onset (December 1)")
    else:                          # Apr – Oct
        lines.append("Flood season: not active (dry season)")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Trend calculation (Phase 2)
# ---------------------------------------------------------------------------

_COMPASS = ["N","NNE","NE","ENE","E","ESE","SE","SSE",
            "S","SSW","SW","WSW","W","WNW","NW","NNW"]

def _deg_to_compass(deg: float) -> str:
    return _COMPASS[round(deg / 22.5) % 16]

def _is_diablo(deg: float) -> bool:
    """Return True if wind direction is in the Diablo quadrant (NNE–ESE, 22°–112°).

    Meteorological rationale: Diablo winds are offshore, downslope flows from the
    interior Coast Ranges toward the Bay. They arrive from the NE–E quadrant,
    compressing and warming adiabatically as they descend. The 22°–112° range covers
    NNE through ESE — the full sector associated with offshore flow in the Napa/Sonoma
    region. Winds outside this range (N, S, W) are typically onshore marine or valley
    breezes and do not carry the same fire risk multiplier.
    """
    return 22 <= deg <= 112


# A Diablo wind is offshore, dry and strong. Mirrors the publisher's
# DIABLO_* bounds (ATProto/publisher.py); a separate deployment, so a
# separate copy. Until 2026-12-30 the publisher labelled every NE/E wind
# above calm "diablo", and a 6.9 mph ESE breeze at 93.5% humidity in rain
# reached a synthesis record as Diablo.
DIABLO_MAX_HUMIDITY_PCT = 40.0
DIABLO_MIN_SPEED_MPH = 10.0
DIABLO_MIN_GUST_MPH = 20.0


def _diablo_conditions(raw: dict) -> Optional[bool]:
    """True if an offshore wind in *raw* is also dry and strong enough to be
    Diablo, False if it is not, None if humidity or speed is missing."""
    rh = _num(raw, "humidityPct", "humidity_pct")
    speed = _num(raw, "windSpeedMph", "wind_speed_mph")
    gust = _num(raw, "windGustMph", "wind_gust_mph")
    if rh is None or (speed is None and gust is None):
        return None
    return rh <= DIABLO_MAX_HUMIDITY_PCT and (
        (speed is not None and speed >= DIABLO_MIN_SPEED_MPH)
        or (gust is not None and gust >= DIABLO_MIN_GUST_MPH))


# Quantities with a daily cycle. Compared only with a reading from about the
# same time of day; see compute_trends.
_DIURNAL_METRICS = {
    ("weather", "temperatureF"), ("weather", "humidityPct"),
    ("weather", "windSpeedMph"), ("aqi", "ozoneAqi"),
}
_SAME_PHASE_TOLERANCE_H = 3.0

# Smallest change that earns a metric's rise/fall note. Below it the line
# still gives the numbers and direction, but says the change is noise. On
# 2026-12-29 PM2.5 went from 21 to 22 AQI at Vallejo, inside Good and under
# a 24h peak of 34, and the trend called it "smoke accumulating". 10 AQI
# points is a fifth of a category, about 2.4 ug/m3 of PM2.5 at the low end.
_MIN_NOTE_DELTA = {("aqi", "pm25Aqi"): 10.0, ("aqi", "ozoneAqi"): 10.0}
_SMALL_CHANGE_NOTE = "small change, within normal variation; not a trend"

# Which published field names the monitor behind an AQI value (2026-10-10+).
_SITE_FIELDS = {"pm25Aqi": "pm25Site", "ozoneAqi": "ozoneSite"}


def _parse_obs_time(ts):
    try:
        t = datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def data_age_section(grouped: dict[str, list[dict]],
                     now: Optional[datetime] = None) -> Optional[str]:
    """How old each domain's newest observation is, computed here.

    On 2026-10-09 an 11:00 PDT run opened its summary "Conditions are cool
    and humid (59°F…)" from a reading taken at 00:40 PDT. The reasoning knew
    it was ten hours old; the public summary presented it as now. Ages and
    local times are computed in code because converting UTC to Pacific is
    exactly the arithmetic that has gone wrong before.
    """
    now = now or datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        local = ZoneInfo("America/Los_Angeles")
    except Exception:          # no tz database: say UTC rather than guess
        local = None
    lines = []
    for domain in KNOWN_DOMAINS:
        records = grouped.get(domain) or []
        times = [t for t in (_parse_obs_time(r.get("observed_at")) for r in records) if t]
        if not times:
            continue
        newest = max(times)
        hours = (now - newest).total_seconds() / 3600.0
        when = (newest.astimezone(local).strftime("%H:%M %Z on %b %d")
                if local else newest.strftime("%H:%M UTC on %b %d"))
        stale = hours > DATA_AGE_STALE_HOURS
        lines.append(f"{domain}: newest observation {hours:.1f}h old (taken {when})"
                     + (" — STALE: say how old in the summary" if stale else ""))
    if not lines:
        return None
    return "=== DATA AGE (computed at run time) ===\n" + "\n".join(lines)


def _pacific(dt: datetime) -> str:
    try:
        from zoneinfo import ZoneInfo
        return dt.astimezone(ZoneInfo("America/Los_Angeles")).strftime(
            "%I:%M %p %Z %b %d").lstrip("0")
    except Exception:          # no tz database: say UTC rather than guess
        return dt.astimezone(timezone.utc).strftime("%H:%M UTC %b %d")


def alert_status_section(grouped: dict[str, list[dict]],
                         now: Optional[datetime] = None) -> Optional[str]:
    """Whether each NWS alert in the newest weather record is in effect now.

    On 2026-12-30 the weather summary called a Flash Flood Warning "expired
    12/29 22:45 PST" at 21:20 PST, and this agent repeated it in a record
    written at 22:31 PST. By the record's own times the warning had minutes
    left. Whether a time has passed is arithmetic across UTC and Pacific
    offsets, so it is done here and the model is told the answer.

    alertsInEffect (2026-12-30+) carries each alert's expires and ends. Older
    records carry names only, so those alerts are reported as in effect at
    the weather observation, with no expiry to check.
    """
    now = now or datetime.now(timezone.utc)
    records = grouped.get("weather") or []
    newest, newest_t = None, None
    for r in records:
        t = _parse_obs_time(r.get("observed_at"))
        if t is not None and (newest_t is None or t > newest_t):
            newest, newest_t = r, t
    if newest is None:
        return None
    try:
        raw = json.loads(newest.get("raw_record") or "{}")
    except (TypeError, ValueError):
        raw = {}
    block = raw.get("weather") or {}
    names = [str(a).strip() for a in (block.get("activeAlerts") or []) if str(a).strip()]
    detailed = [a for a in (block.get("alertsInEffect") or []) if isinstance(a, dict)
                and str(a.get("event") or "").strip()]
    head = (f"=== NWS ALERT STATUS (computed at {_pacific(now)}, from the weather "
            f"observation taken {_pacific(newest_t)}) ===")
    if not names and not detailed:
        return head + "\nNo NWS alert was in effect at the weather observation."

    def _when(label: str, value) -> Optional[str]:
        t = _parse_obs_time(value) if value else None
        if t is None:
            return None
        mins = (t - now).total_seconds() / 60.0
        h, m = divmod(int(round(abs(mins))), 60)
        span = f"{h} h {m} min" if h else f"{m} min"
        return (f"{label} {_pacific(t)}, {span} from now" if mins >= 0
                else f"{label} {_pacific(t)}, {span} ago")

    lines = []
    covered = set()
    for a in detailed:
        event = str(a["event"]).strip()
        covered.add(event)
        expires = _parse_obs_time(a.get("expires")) if a.get("expires") else None
        status = ("EXPIRED since the weather observation (NWS may have extended "
                  "or reissued it; the next weather observation will say)"
                  if expires is not None and expires < now else "IN EFFECT")
        parts = [p for p in (_when("expires", a.get("expires")),
                             _when("hazard ends", a.get("ends"))) if p]
        lines.append(f"{event}: {status}" + (f" ({'; '.join(parts)})" if parts else ""))
    for event in names:
        if event not in covered:
            lines.append(f"{event}: in effect at the weather observation; "
                         "expiry not published in this record")
    return head + "\n" + "\n".join(lines)


# Older than this, a domain's newest observation is not "current conditions".
DATA_AGE_STALE_HOURS = 3.0


# The river notes used to read "flood risk building" for any rise and "normal
# summer decline / drought stress if rapid" for any fall. On 2026-12-27 the
# first was printed beside a river that had peaked eight hours earlier and was
# receding, because the window began before the storm, and the second would
# have called the recession drought. A start-to-end change does not know
# whether a peak lies between, so the notes say only what was compared.
_RIVER_RISE_NOTE = ("higher than at the start of the window; not the current "
                    "direction if the river peaked in between")
_RIVER_FALL_NOTE = "lower than at the start of the window"


def compute_trends(grouped: dict[str, list[dict]]) -> Optional[str]:
    """Extract numeric metrics from raw domain records and compute deltas
    across the observation window.

    The agent receives prose summaries from domain nodes, but prose hides
    direction. This function makes trends explicit and pre-calculated so the
    agent doesn't have to infer "humidity is falling" from two sentences —
    it sees "-18% over 12h (falling) — fire risk building".

    Returns a formatted section string, or None if fewer than 2 data points
    exist for every domain (nothing to compute).
    """

    # (lexicon_field(s), display_label, unit, rise_note, fall_note)
    # A field may be a tuple of candidates tried in order. Watershed records
    # published before the aggregation fix carry the singular dischargeCfs /
    # gageHeightFt — one arbitrary station's reading — so the old names stay
    # as fallbacks and the window can span the change. A window straddling it
    # compares one station against a two-station aggregate, which is only
    # roughly comparable; it self-corrects once the window clears the change.
    WATERSHED_METRICS = [
        (("dischargeMeanCfs", "dischargeCfs"), "River discharge", "cfs",
         _RIVER_RISE_NOTE, _RIVER_FALL_NOTE),
        (("gageHeightMaxFt", "gageHeightFt"),  "Gage height",      "ft",
         _RIVER_RISE_NOTE, _RIVER_FALL_NOTE),
    ]
    # Weather records published before the lexicon fix carry the collector's
    # raw column names, which weatherData never declared; the snake_case
    # fallbacks keep a window spanning the change readable.
    WEATHER_METRICS = [
        (("temperatureF", "temperature_f"),     "Temperature",  "°F",
         "warming",                        "cooling / fire risk easing"),
        (("humidityPct", "humidity_pct"),       "Humidity",     "%",
         "fire risk easing",              "⚠ fire risk building if trend continues"),
        (("windSpeedMph", "wind_speed_mph"),    "Wind speed",   "mph",
         "increased transport of smoke/embers", "easing"),
        (("precipMm24h", "precip_24h_mm"),      "Precip 24h",  "mm",
         "wetting — flood risk if prolonged",   "drying"),
    ]
    AQI_METRICS = [
        ("pm25Aqi",   "PM2.5 AQI", "",
         "⚠ smoke accumulating — check wind direction", "clearing"),
        ("ozoneAqi",  "Ozone AQI", "",
         "ozone building (heat/traffic)",              "easing"),
    ]

    DOMAIN_METRICS = {
        "watershed": WATERSHED_METRICS,
        "weather":   WEATHER_METRICS,
        "aqi":       AQI_METRICS,
    }

    sections = []

    for domain, metric_defs in DOMAIN_METRICS.items():
        records = grouped.get(domain, [])
        if len(records) < 2:
            continue

        # Sort oldest → newest for delta (SQL returns newest-first)
        by_time = sorted(records, key=lambda r: r.get("observed_at", ""))
        oldest, latest = by_time[0], by_time[-1]

        oldest_raw = json.loads(oldest.get("raw_record") or "{}").get(domain, {}) or {}
        latest_raw = json.loads(latest.get("raw_record") or "{}").get(domain, {}) or {}
        parsed = [(r, _parse_obs_time(r.get("observed_at")),
                   json.loads(r.get("raw_record") or "{}").get(domain, {}) or {})
                  for r in by_time]
        t_new = parsed[-1][1]

        # Wind magnitudes are only comparable when both ends of the window
        # postdate the collector's unit fix. Before it, a record's wind is
        # 3.6x too high, so a window straddling the fix reports the correction
        # as a 72% collapse in wind speed — which is exactly how the
        # 2026-09-08T18:00Z synthesis came to describe "genuine short-term
        # moderation" and "a temporary lull" in weather that never changed.
        # WIND_DATA_VALID_FROM guarded prediction resolution from the start;
        # it has to guard the trend the agent reads as well.
        wind_comparable = (_wind_is_trustworthy(oldest.get("observed_at"))
                           and _wind_is_trustworthy(latest.get("observed_at")))

        lines = []
        for field, label, unit, rise_note, fall_note in metric_defs:
            names = (field,) if isinstance(field, str) else field
            if domain == "weather" and not wind_comparable and (
                    set(names) & _WIND_MAGNITUDE_FIELDS):
                continue

            def value(raw):
                v = next((raw[n] for n in names if raw.get(n) is not None), None)
                try:
                    return None if v is None else float(v)
                except (TypeError, ValueError):
                    return None

            new_val = value(latest_raw)
            if new_val is None or t_new is None:
                continue

            # Which earlier reading this one may honestly be compared with.
            site_key = _SITE_FIELDS.get(names[0]) if domain == "aqi" else None
            new_site = latest_raw.get(site_key) if site_key else None
            pool = [(tt, raw) for r, tt, raw in parsed[:-1]
                    if tt is not None and value(raw) is not None]
            if site_key and new_site:
                # Two readings from different monitors are two places. On
                # 2026-10-09 this trend compared Vallejo with Berkeley Aquatic
                # Park and reported PM2.5 "+67% over 18h".
                others = sorted({raw.get(site_key) or "unrecorded"
                                 for _, raw in pool
                                 if raw.get(site_key) != new_site})
                pool = [(tt, raw) for tt, raw in pool
                        if raw.get(site_key) == new_site]
            diurnal = (domain, names[0]) in _DIURNAL_METRICS
            if diurnal:
                # A quantity with a daily cycle is compared with the same
                # time of day, or not at all. On 2026-10-09 a 12h window ran
                # from late afternoon to after midnight and reported the
                # overnight cooldown as "fire risk easing" — the River
                # agent's 2026-09-10 mistake, one layer up.
                target = t_new - timedelta(hours=24)
                pool = [(tt, raw) for tt, raw in pool
                        if abs((tt - target).total_seconds()) <= _SAME_PHASE_TOLERANCE_H * 3600]
                pool.sort(key=lambda x: abs((x[0] - target).total_seconds()))
            # Otherwise the earliest comparable reading, as before.
            base = pool[0] if pool else None

            where = f" at {new_site}" if new_site else ""
            if base is None:
                if site_key and new_site and others:
                    lines.append(
                        f"  {label}: {new_val:.1f}{unit} now{where}; no earlier "
                        f"reading from the same monitor in this window, so not "
                        f"compared (earlier readings came from {', '.join(others)})")
                elif diurnal:
                    lines.append(
                        f"  {label}: {new_val:.1f}{unit} now{where}; no reading "
                        "from about the same time a day earlier in this window, "
                        "so no trend — a change over a shorter span is mostly "
                        "the daily cycle")
                continue

            t_old, old_raw = base
            old_val = value(old_raw)
            hours = max(0.5, (t_new - t_old).total_seconds() / 3600)
            delta = new_val - old_val
            if abs(delta) < 0.05:
                direction = "stable"
                note = ""
            elif delta > 0:
                direction = "rising"
                note = rise_note
            else:
                direction = "falling"
                note = fall_note
            if note and abs(delta) < _MIN_NOTE_DELTA.get((domain, names[0]), 0.0):
                note = _SMALL_CHANGE_NOTE

            pct = f" ({delta / old_val * 100:+.0f}%)" if old_val != 0 else ""
            basis = " vs the same time a day earlier" if diurnal else ""
            unrecorded = (" (monitor not recorded on these records)"
                          if site_key and not new_site else "")
            lines.append(
                f"  {label}: {old_val:.1f}{unit} → {new_val:.1f}{unit}{where}"
                f" ({delta:+.1f}{unit}{pct} over {hours:.0f}h{basis}, {direction})"
                + (f" — {note}" if note else "") + unrecorded
            )

        # Wind direction: special-case because it's circular and Diablo-relevant
        old_wd = _num(oldest_raw, "windDirectionDeg", "wind_direction_deg")
        new_wd = _num(latest_raw, "windDirectionDeg", "wind_direction_deg")
        if domain == "weather" and old_wd is not None and new_wd is not None:
            old_c = _deg_to_compass(float(old_wd))
            new_c = _deg_to_compass(float(new_wd))
            diablo_note = ""
            if _is_diablo(float(new_wd)):
                strong = _diablo_conditions(latest_raw)
                if strong is False:
                    diablo_note = (" — offshore sector (NE/E), but too humid or "
                                   "light to be Diablo")
                else:
                    diablo_note = " — ⚠ DIABLO QUADRANT (NE/E offshore flow)"
            elif _is_diablo(float(old_wd)) and not _is_diablo(float(new_wd)):
                diablo_note = " — shifting away from Diablo pattern"
            lines.append(
                f"  Wind direction: {float(old_wd):.0f}° ({old_c}) → "
                f"{float(new_wd):.0f}° ({new_c}){diablo_note}"
            )

        # Wind pattern categorical change
        old_wp = oldest_raw.get("windPattern")
        new_wp = latest_raw.get("windPattern")
        if domain == "weather" and old_wp and new_wp and old_wp != new_wp:
            diablo_flag = " ⚠" if new_wp == "diablo" else ""
            if new_wp == "diablo" and _diablo_conditions(latest_raw) is False:
                diablo_flag = (" (direction only: too humid or light to be Diablo; "
                               "published before the label required dry, strong wind)")
            lines.append(f"  Wind pattern: {old_wp} → {new_wp}{diablo_flag}")

        # Zero discharge is not zero water, and the agent had been treating it
        # as such — the 2026-09-08T18:00Z synthesis turned "St. Helena 0.0 cfs"
        # into "zero watershed water availability for firefighting". Discharge
        # is a rate; stage is presence. State the distinction from the numbers
        # rather than leaving it to be inferred, since both are published and
        # only one was being read.
        if domain == "watershed":
            gage = _num(latest_raw, "gageHeightMaxFt", "gageHeightFt")
            flow = _num(latest_raw, "dischargeMeanCfs", "dischargeCfs")
            if gage is not None and flow is not None and flow < 0.1 and gage > 0:
                lines.append(
                    f"  Channel state: {flow:.2f} cfs with {gage:.2f} ft of "
                    "gage height — negligible flow, water still standing in "
                    "the channel. Low discharge in the dry season is seasonal "
                    "recession, not an empty watershed, and says nothing "
                    "about stored or municipal water supply."
                )

        if domain == "weather" and not wind_comparable:
            lines.append(
                "  Wind speed: not compared — this window starts before the "
                f"{WIND_DATA_VALID_FROM[:10]} collector unit fix, when wind "
                "was recorded 3.6x too high. Any apparent drop across that "
                "boundary is the correction, not the weather."
            )

        if lines:
            sections.append(
                f"{domain.upper()} (latest {latest['observed_at'][:16]} UTC; "
                f"window from {oldest['observed_at'][:16]}):\n"
                + "\n".join(lines)
            )

    if not sections:
        return None

    return "=== COMPUTED TRENDS ===\n" + "\n\n".join(sections)


# ---------------------------------------------------------------------------
# Prediction ledger (Phase 3)
# ---------------------------------------------------------------------------

def _ensure_predictions_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS predictions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            made_at         TEXT NOT NULL,
            risk_type       TEXT NOT NULL,       -- 'fire' | 'flood' | 'air_quality'
            predicted_level TEXT NOT NULL,       -- 'moderate' | 'high' | 'extreme'
            horizon_hours   INTEGER NOT NULL,    -- resolution window in hours
            status          TEXT NOT NULL DEFAULT 'pending',
                                                 -- 'pending'|'confirmed'|'false_positive'
                                                 -- |'expired'|'invalidated'
            resolved_at     TEXT,
            resolution_note TEXT
        )
    """)
    conn.commit()


def _invalidate_legacy_resolutions(conn: sqlite3.Connection) -> int:
    """Retire resolutions made before LEDGER_VALID_FROM. Returns the count.

    Two cutovers so far, for unrelated reasons: the circular resolver that
    confirmed on another agent's `flagged` boolean (2026-09-06), and the
    collector unit bug that inflated every wind reading 3.6x and refilled the
    ledger with gust confirmations after that first purge (2026-09-08). Both
    produced resolutions that are not evidence of anything.

    Idempotent — the status guard means a row is only ever touched once, so
    this can run on every startup and does nothing after the first time. It
    also correctly retires rows resolved between deploys, since the cutoff is
    set slightly ahead of the fix. Rows are marked, never deleted; the ledger
    stops counting them but the history of the period remains inspectable.
    """
    cur = conn.execute(
        """UPDATE predictions
              SET status = 'invalidated',
                  resolution_note = COALESCE(resolution_note, '')
                      || ' [invalidated: resolved before ' || ? || ']'
            WHERE resolved_at IS NOT NULL
              AND resolved_at < ?
              AND status != 'invalidated'""",
        (LEDGER_VALID_FROM, LEDGER_VALID_FROM),
    )
    return cur.rowcount or 0


def _num(block: dict, *names) -> Optional[float]:
    """First numeric value among *names*, so both the lexicon's camelCase and
    the snake_case the publisher used to emit resolve to the same reading.
    The publisher now writes the declared names; the old ones stay accepted
    because records published before that are still in the window."""
    for n in names:
        v = block.get(n)
        if v is None:
            continue
        try:
            return float(v)
        except (TypeError, ValueError):
            continue
    return None


# Wind magnitude fields, under both the declared and the legacy spelling.
# Direction and windPattern are excluded: the unit bug scaled magnitudes and
# left bearings alone, so those stayed comparable throughout.
_WIND_MAGNITUDE_FIELDS = frozenset({
    "windSpeedMph", "wind_speed_mph", "windGustMph", "wind_gust_mph",
})


def _wind_is_trustworthy(observed_at: Optional[str]) -> bool:
    """Whether a weather observation's wind fields can be believed.

    False for anything recorded before WIND_DATA_VALID_FROM, and for anything
    whose timestamp won't parse — an observation that can't prove it postdates
    the unit fix is treated as if it doesn't.
    """
    observed = _parse_ts(observed_at)
    valid_from = _parse_ts(WIND_DATA_VALID_FROM)
    if observed is None or valid_from is None:
        return False
    return observed >= valid_from


def _confirms(risk_type: str, block: dict,
              observed_at: Optional[str] = None) -> Optional[str]:
    """Does this domain observation's measured data confirm *risk_type*?

    Returns a reason string, or None. Deliberately reads numbers rather than
    the domain agent's `flagged` boolean — see _resolve_prediction.

    Wind is ignored on observations predating the collector's unit fix; see
    WIND_DATA_VALID_FROM. Humidity and temperature were never affected, so the
    humidity-alone rule still resolves against the whole history.
    """
    if risk_type == "fire":
        alerts = {str(a).strip() for a in (block.get("activeAlerts") or [])}
        hit = alerts & FIRE_CONFIRM_ALERTS
        if hit:
            return f"NWS {', '.join(sorted(hit))} active"
        if str(block.get("fireRisk", "")).lower() in FIRE_CONFIRM_LEVELS:
            return f"weather agent fireRisk={block['fireRisk']}"

        temp = _num(block, "temperatureF", "temperature_f")
        hum  = _num(block, "humidityPct", "humidity_pct")
        wind_ok = _wind_is_trustworthy(observed_at)
        wind = _num(block, "windSpeedMph", "wind_speed_mph") if wind_ok else None
        gust = _num(block, "windGustMph", "wind_gust_mph") if wind_ok else None

        if (temp is not None and hum is not None and wind is not None
                and temp >= FIRE_WX_TEMP_F and hum <= FIRE_WX_HUMIDITY_PCT
                and wind >= FIRE_WX_WIND_MPH):
            return f"measured {temp:.0f}F / {hum:.0f}% / {wind:.0f}mph"
        if hum is not None and hum <= FIRE_WX_HUMIDITY_ALONE:
            return f"measured humidity {hum:.0f}%"
        if gust is not None and gust >= FIRE_WX_GUST_MPH:
            return f"measured gusts {gust:.0f}mph"
        return None

    if risk_type == "flood":
        gage = _num(block, "gageHeightMaxFt", "gageHeightFt")
        stage = _num(block, "floodStageThresholdFt") or FLOOD_STAGE_FT
        if gage is not None and gage >= stage:
            return f"gage height {gage:.1f}ft at/above {stage:.1f}ft flood stage"
        return None

    if risk_type == "air_quality":
        pm25 = _num(block, "pm25Aqi")
        if pm25 is not None and pm25 >= AQI_USG_THRESHOLD:
            return f"PM2.5 AQI {pm25:.0f} at/above {AQI_USG_THRESHOLD}"
        return None

    return None


def _resolve_prediction(risk_type: str, grouped: dict[str, list[dict]],
                        made_at: Optional[datetime] = None) -> Optional[str]:
    """Check whether observations since *made_at* confirm a prediction.

    This used to confirm on the domain agent's top-level `flagged` boolean,
    on the reasoning that the agent's own assessment is authoritative. In
    practice that made the ledger circular: synthesis predicts extreme fire
    risk, the Weather agent independently flags (as it does on essentially
    every run), the prediction is marked confirmed, and the ledger then tells
    synthesis it has been right every time. As of 2026-09-05 that was 128
    confirmed fire predictions and zero expired — including one confirmed on a
    morning of 93.7% humidity and 0 mph wind. The prompt asks the agent to
    calibrate on that ratio, so a ledger that cannot register a miss actively
    reinforces over-forecasting.

    Confirmation is now measured against the numbers in the record, using the
    thresholds defined above. One model's opinion can no longer verify
    another's.

    Two further constraints:
      - only observations *after* the prediction was made can confirm it.
        Previously any record in the lookback window counted, so a prediction
        could be confirmed by data that predated it.
      - a record with no usable numbers confirms nothing; the prediction stays
        pending and expires on its horizon, which is the honest outcome.
    """
    domain_map = {
        "fire":        "weather",
        "flood":       "watershed",
        "air_quality": "aqi",
    }
    domain = domain_map.get(risk_type)
    if not domain:
        return None

    for rec in grouped.get(domain, []):
        if made_at is not None:
            observed = _parse_ts(rec.get("observed_at"))
            if observed is None or observed <= made_at:
                continue

        try:
            raw = json.loads(rec["raw_record"]) if rec.get("raw_record") else {}
        except (TypeError, ValueError, json.JSONDecodeError):
            continue

        block = raw.get(domain) or {}
        why = _confirms(risk_type, block, rec.get("observed_at"))
        if why:
            return f"{domain} observation {rec.get('observed_at', '')}: {why}"

    return None


def _parse_ts(ts: Optional[str]) -> Optional[datetime]:
    """Lenient ISO8601 parse — a malformed timestamp should skip one record
    rather than fail the whole resolution pass."""
    if not ts:
        return None
    try:
        parsed = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def check_predictions(grouped: dict[str, list[dict]],
                      synthesis_db: Path,
                      dry_run: bool = False) -> Optional[str]:
    """Resolve open predictions against current observations; return a prompt-ready summary.

    Called at the TOP of gather_context() so the agent always sees an up-to-date ledger.
    Expired predictions are marked automatically — a prediction that sits unresolved past
    its horizon_hours is 'expired', not left pending to pollute calibration data.
    """
    if not synthesis_db.exists():
        return None

    try:
        conn = sqlite3.connect(synthesis_db)
        conn.row_factory = sqlite3.Row
        _ensure_predictions_table(conn)

        retired = _invalidate_legacy_resolutions(conn)
        if retired:
            conn.commit()
            log.warning("Ledger: retired %d resolution(s) made before %s by the "
                        "superseded flagged-boolean mechanism; they no longer "
                        "count toward calibration.", retired, LEDGER_VALID_FROM)

        now     = datetime.now(timezone.utc)
        now_str = now.isoformat()

        for row in [dict(r) for r in conn.execute(
            "SELECT * FROM predictions WHERE status = 'pending'"
        ).fetchall()]:
            made_at = datetime.fromisoformat(row["made_at"].replace("Z", "+00:00"))
            # Pass made_at so only observations that postdate the prediction
            # can confirm it.
            note    = _resolve_prediction(row["risk_type"], grouped, made_at)

            if note:
                new_status = "confirmed"
            elif (now - made_at) > timedelta(hours=row["horizon_hours"]):
                new_status = "expired"
                note = f"No confirming observations within {row['horizon_hours']}h window"
            else:
                continue  # Still within window — leave pending

            if not dry_run:
                conn.execute(
                    """UPDATE predictions
                       SET status = ?, resolved_at = ?, resolution_note = ?
                       WHERE id = ?""",
                    (new_status, now_str, note, row["id"]),
                )
            log.info("Prediction %d (%s): pending \u2192 %s | %s",
                     row["id"], row["risk_type"], new_status, note)

        if not dry_run:
            conn.commit()

        # Build compact prompt summary from last 30 days
        cutoff_30d = (now - timedelta(days=30)).isoformat()
        rows = conn.execute(
            """SELECT risk_type, predicted_level, status, made_at, resolution_note
               FROM predictions
               WHERE made_at >= ? AND status != 'invalidated'
               ORDER BY made_at DESC""",
            (cutoff_30d,),
        ).fetchall()

        # Retired resolutions are excluded above, but the agent needs to be
        # told they exist. Otherwise the ledger simply looks thin, and a run
        # that has been reasoning from "an unbroken confirmed history" will
        # reach for an explanation rather than treat the record as reset.
        retired_in_window = conn.execute(
            "SELECT COUNT(*) FROM predictions WHERE made_at >= ? AND status = 'invalidated'",
            (cutoff_30d,),
        ).fetchone()[0]
        conn.close()

        reset_note = (
            f"NOTE: {retired_in_window} earlier prediction(s) in this window were resolved by a "
            "superseded method that confirmed on another agent's judgement rather than on measured "
            "conditions. They produced a near-perfect confirmation rate that did not reflect reality "
            "and have been excluded. Calibration restarts from "
            f"{LEDGER_VALID_FROM[:10]}; a short history is expected and is not evidence of accuracy. "
            "Do not treat the earlier record as support for a current assessment."
        ) if retired_in_window else None

        if not rows:
            lines = ["=== PREDICTION LEDGER (last 30 days \u2014 no resolved predictions yet) ==="]
            if reset_note:
                lines.append(reset_note)
                return "\n".join(lines)
            return None

        counts: dict[str, int] = {}
        for r in rows:
            counts[r["status"]] = counts.get(r["status"], 0) + 1
        count_str = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))

        lines = [
            f"=== PREDICTION LEDGER (last 30 days \u2014 {len(rows)} total: {count_str}) ===",
        ]
        if reset_note:
            lines.append(reset_note)
        lines.append("Recent predictions (newest first):")
        for p in [dict(r) for r in rows[:5]]:
            age_h = (now - datetime.fromisoformat(
                p["made_at"].replace("Z", "+00:00"))).total_seconds() / 3600
            line  = (f"  [{p['status'].upper()}] {p['risk_type']} \u2192 {p['predicted_level']} "
                     f"({age_h:.0f}h ago)")
            if p["resolution_note"]:
                line += f": {p['resolution_note']}"
            lines.append(line)

        return "\n".join(lines)

    except sqlite3.Error as exc:
        log.error("Failed to check predictions: %s", exc)
        return None


def write_predictions(obs: dict,
                      synthesis_db: Path,
                      dry_run: bool = False) -> None:
    """Write prediction records for any domain assessed as moderate+ risk.

    Called BEFORE write_observation() so the ledger is updated even if the
    container is interrupted between the agent and publisher steps.
    """
    to_predict = [
        (domain, level)
        for domain, level in (
            ("fire",        obs.get("fire_risk", "unknown")),
            ("flood",       obs.get("flood_risk", "unknown")),
            ("air_quality", obs.get("air_quality_risk", "unknown")),
        )
        if level in PREDICTION_RISK_LEVELS
    ]

    if not to_predict:
        log.info("Predictions: no domains at moderate+ risk \u2014 no new predictions written")
        return

    if dry_run:
        for domain, level in to_predict:
            log.info("[DRY RUN] Would write prediction: %s risk = %s (horizon %dh)",
                     domain, level, PREDICTION_HORIZON_HOURS.get(domain, 48))
        return

    synthesis_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(synthesis_db)
    _ensure_predictions_table(conn)
    now = datetime.now(timezone.utc).isoformat()

    for domain, level in to_predict:
        # Deduplication: skip if a pending prediction already exists for this type.
        # Without this, 14 consecutive moderate-fire runs write 14 pending records,
        # making the 30-day ledger count noisy and the prompt summary misleading.
        existing = conn.execute(
            "SELECT id FROM predictions WHERE risk_type = ? AND status = 'pending'",
            (domain,),
        ).fetchone()
        if existing:
            log.info("Prediction %s: id=%d already pending, skipping", domain, existing[0])
            continue

        horizon = PREDICTION_HORIZON_HOURS.get(domain, 48)
        conn.execute(
            """INSERT INTO predictions (made_at, risk_type, predicted_level, horizon_hours)
               VALUES (?, ?, ?, ?)""",
            (now, domain, level, horizon),
        )
        log.info("Prediction written: %s risk = %s (expires in %dh)", domain, level, horizon)

    conn.commit()
    conn.close()


# ---------------------------------------------------------------------------
# Context assembly
# ---------------------------------------------------------------------------

def _rule_verdict_for_prompt(raw: dict) -> dict:
    """The node's deterministic verdict, when it says something.

    Nodes evaluate their flag criteria twice: the domain model sets `flagged`,
    and flag_rules evaluates the same criteria as arithmetic. Both now travel
    on the record. This surfaces the second one so a divergence is visible
    here rather than only in the node's own logs.

    The case worth catching is `flagged` false with `rules_flagged` true: a
    finding the domain agent did not report. On 2026-08-26 a Napa node's rules
    measured 8.89 to 32.04 MW at 38.6 miles while that run's summary read "No
    hotspots detected within 20 miles". Nothing reached synthesis.

    Omitted entirely when the record carries no verdict — an older record, or
    a run where evaluation failed — because absent and false are different
    claims. Empty lists are dropped too, to keep a quiet record cheap: notes
    ride on most Fire records and the prompt is already the expensive part of
    a run.
    """
    if "rulesFlagged" not in raw:
        return {}
    out: dict = {"rules_flagged": bool(raw.get("rulesFlagged"))}
    if raw.get("rulesFired"):
        out["rules_fired"] = raw["rulesFired"]
    if raw.get("rulesNoted"):
        out["rules_noted"] = raw["rulesNoted"]
    return out


def gather_context(lookback_hours: float = 24.0,
                   memory_runs: int = 14,
                   obs_per_type: int = 6,
                   subscriber_db: Path = _DEFAULT_SUBSCRIBER_DB,
                   synthesis_db: Path = _DEFAULT_SYNTHESIS_DB,
                   dry_run: bool = False) -> str:
    """Assemble the full context string passed to the synthesis agent.

    Args:
        lookback_hours:  How far back to fetch domain observations from subscriber.db.
        memory_runs:     How many prior synthesis observations to include as memory.
                         Default 14 = 7 days at twice-daily cadence.
        obs_per_type:    Max domain observations per type to include.
        dry_run:         If True, prediction resolution is logged but not written to DB.
    """
    log.info("Reading observations from subscriber DB (last %.0fh)...", lookback_hours)

    sections = []

    # ── Fetch observations first — needed for prediction resolution ────────
    grouped = read_recent_observations(lookback_hours, subscriber_db=subscriber_db)

    # ── Resolve open predictions against current observations ──────────────
    # Must happen before building the prompt so the agent sees the updated ledger.
    pred_summary = check_predictions(grouped, synthesis_db, dry_run=dry_run)

    # ── Seasonal calendar ──────────────────────────────────────────────────
    sections.append(
        f"=== SEASONAL CALENDAR ===\n{seasonal_context()}"
    )

    # ── Prediction ledger ──────────────────────────────────────────────────
    if pred_summary:
        sections.append(pred_summary)
    else:
        sections.append("=== PREDICTION LEDGER ===\nNo prediction history yet.")

    # ── Memory: recent synthesis history ──────────────────────────────────
    prior = read_recent_synthesis(memory_runs, synthesis_db=synthesis_db)
    if prior:
        log.info("Memory: %d prior synthesis observations loaded", len(prior))
        # Your own past reasoning is prose, and prose carries numbers forward
        # that nothing re-derives. Two specific ways that has gone wrong here:
        # wind figures written before the unit fix are 3.6x too high, and a
        # "days without rain" counter has been incrementing itself across runs
        # since long before anything could measure it. Say so, rather than
        # letting the agent treat its own history as measurement.
        stale_wind = [p for p in prior
                      if not _wind_is_trustworthy(p.get("observed_at"))]
        caveats = [
            "These are your own prior write-ups, not measurements. Where a "
            "number appears both here and in the observations or computed "
            "trends below, the observation is authoritative and this is not."
        ]
        if stale_wind:
            caveats.append(
                f"{len(stale_wind)} of these runs predate the "
                f"{WIND_DATA_VALID_FROM[:10]} collector unit fix and quote "
                "wind speeds 3.6x too high. Do not read the difference "
                "between those figures and today's as a change in conditions."
            )
        entries, gap_notes = _mark_history_gaps(prior)
        caveats.extend(gap_notes)
        sections.append(
            f"=== SYNTHESIS HISTORY (last {len(prior)} runs — oldest first) ===\n"
            + "\n".join(f"NOTE: {c}" for c in caveats) + "\n"
            + json.dumps(entries, indent=2)
        )
    else:
        sections.append("=== SYNTHESIS HISTORY ===\nNone yet — first run.")

    # ── Domain observations from ATProto ───────────────────────────────────
    if not grouped:
        sections.append(
            "=== NODE OBSERVATIONS ===\n"
            "No observations received from the firehose yet.\n"
            "Check that the subscriber daemon is running and nodes are publishing."
        )
    else:
        # Say explicitly which domains did not arrive. Previously the prompt
        # simply had no section for them, and a missing section is not a fact
        # a reader can act on — the 2026-09-10 record asserted the watershed
        # was "at normal seasonal late-summer lows" with no watershed
        # observation in the run at all. An absent domain now has a line of
        # its own saying so.
        received = [d for d in KNOWN_DOMAINS if grouped.get(d)]
        missing = [d for d in KNOWN_DOMAINS if not grouped.get(d)]
        coverage = "=== DOMAIN COVERAGE ===\n"
        coverage += f"Received this run: {', '.join(received) if received else 'none'}\n"
        if missing:
            coverage += (
                f"NOT received this run: {', '.join(missing)}\n"
                "Assess each of those as \"unknown\" and say nothing about its conditions.\n"
            )
        else:
            coverage += "All known domains reported.\n"
        sections.append(coverage)
        age = data_age_section(grouped)
        if age:
            sections.append(age)
        alert_status = alert_status_section(grouped)
        if alert_status:
            sections.append(alert_status)

        for obs_type, records in grouped.items():
            log.info("  %s: %d observation(s)", obs_type, len(records))

            publishers = list({r["node_id"] for r in records})
            section = (
                f"=== {obs_type.upper()} OBSERVATIONS "
                f"(from: {', '.join(publishers)}, "
                f"{min(len(records), obs_per_type)} of {len(records)} shown, newest first) ===\n"
            )

            for r in records[:obs_per_type]:
                raw = json.loads(r["raw_record"]) if r["raw_record"] else {}
                section += json.dumps({
                    "observed_at": r["observed_at"],
                    "node": r["node_id"],
                    "summary": r["summary"],
                    "flagged": bool(r["flagged"]),
                    **_rule_verdict_for_prompt(raw),
                    # Domain-specific numeric/structured fields for trajectory reading
                    **{k: v for k, v in raw.items()
                       if k in ("watershed", "weather", "aqi", "fire") and v},
                }, indent=2) + "\n"

            sections.append(section)

        # Computed trends — pre-calculated deltas so the agent sees direction
        # explicitly rather than having to infer it from prose summaries.
        trends = compute_trends(grouped)
        if trends:
            sections.append(trends)
        else:
            log.info("Trends: insufficient data (need \u22652 observations per domain)")
            sections.append(
                "=== COMPUTED TRENDS ===\n"
                "Insufficient data for trend calculation (need \u22652 observations per domain). "
                "Assess trajectory from prose summaries and synthesis history."
            )

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    return (
        f"Synthesis run at: {now}\n"
        f"Region: {REGION}\n\n"
        + "\n\n".join(sections)
    )


# ---------------------------------------------------------------------------
# Reasoning and output (same as original synthesis agent)
# ---------------------------------------------------------------------------

# Structured output (output_config.format) instead of asking for free-text
# JSON: the API constrains the reply to this schema, so there is no prose to
# parse around — the failure mode hit 2026-07-02 22:56 UTC (a full page of
# prose, then a well-formed JSON object). This was a forced tool call until
# 2026-10-08; Sonnet 5.5 rejects forced tool_choice with a 400, and the call
# only ever existed to get schema-valid JSON back, which is exactly what
# structured output is for.
# "unknown" is not a severity — it is the answer for a domain this run never
# received. Until 2026-09-10 the enum had no such value, so the API itself
# forbade the honest answer and the model had to pick a level for a domain it
# had not seen; "none" being the least alarming, that is what it picked. The
# 2026-09-10 record set flood_risk "none" and wrote "watershed at normal
# seasonal late-summer lows" with watershed absent from domainsObserved
# entirely. That was a vocabulary defect, not a model one.
_RISK_ENUM = ["unknown", "none", "low", "moderate", "high", "extreme"]

# The domains a synthesis run can receive. Named here so the prompt can state
# which ones did NOT arrive: an absent section is not a salient fact, and
# asking a model to notice a gap is asking it to observe nothing.
KNOWN_DOMAINS = ("watershed", "weather", "aqi", "fire")

_ASSESSMENT_SCHEMA = {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "3-4 sentence cross-domain summary suitable for a public Bluesky post",
            },
            "fire_risk": {"type": "string", "enum": _RISK_ENUM},
            "flood_risk": {"type": "string", "enum": _RISK_ENUM},
            "air_quality_risk": {"type": "string", "enum": _RISK_ENUM},
            "overall_risk": {"type": "string", "enum": _RISK_ENUM},
            "flagged": {"type": "boolean"},
            "flag_reason": {
                "type": "string",
                "description": (
                    "One-line label for why this is flagged, 200 characters "
                    "maximum — the lexicon field it maps to is capped there and "
                    "the publisher will truncate anything longer. Empty string "
                    "if not flagged. Do NOT put the analysis here; it belongs "
                    "in `reasoning`."
                ),
            },
            "reasoning": {
                "type": "string",
                "description": (
                    "Full cross-domain reasoning including trajectory assessment "
                    "and seasonal context. This is the auditable record of the "
                    "run and must never be empty — it is where the long-form "
                    "analysis goes, not `flag_reason`."
                ),
            },
        },
        "required": [
            "summary", "fire_risk", "flood_risk", "air_quality_risk",
            "overall_risk", "flagged", "flag_reason", "reasoning",
        ],
        # Required by structured output: a reply may carry these keys and no
        # others.
        "additionalProperties": False,
}


def _failed_assessment(why: str, detail: str) -> dict:
    """The record for a run that produced no assessment.

    A failed run asserts nothing. The risk fields were once "none", which
    reads as "we checked and all is calm" — the most reassuring possible
    output for a run that produced no assessment at all.
    """
    return {
        "summary": f"Synthesis agent run failed: {why}.",
        "fire_risk": "unknown", "flood_risk": "unknown",
        "air_quality_risk": "unknown", "overall_risk": "unknown",
        "flagged": True, "flag_reason": why[:200],
        "reasoning": detail,
    }


def reason(context: str, model_key: str, verbose: bool = False) -> dict:
    model_id = MODELS[model_key]
    log.info("Reasoning with %s (%s)...", model_key, model_id)

    request = dict(
        model=model_id,
        max_tokens=MAX_TOKENS,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": context}],
        output_config={
            "effort": EFFORT,
            "format": {"type": "json_schema", "schema": _ASSESSMENT_SCHEMA},
        },
    )
    client = anthropic.Anthropic()
    if model_id in FALLBACK_MODELS:
        message = client.beta.messages.create(
            betas=[FALLBACK_BETA], fallbacks="default", **request)
    else:
        message = client.messages.create(**request)

    usage = getattr(message, "usage", None)
    if usage is not None:
        _LAST_USAGE["input_tokens"] = getattr(usage, "input_tokens", None)
        _LAST_USAGE["output_tokens"] = getattr(usage, "output_tokens", None)
        log.info("Tokens: %s in / %s out",
                 _LAST_USAGE["input_tokens"], _LAST_USAGE["output_tokens"])
    _LAST_MODEL["id"] = getattr(message, "model", None) or model_id
    if _LAST_MODEL["id"] != model_id:
        log.warning("Answered by %s, not %s — a refusal fallback ran",
                    _LAST_MODEL["id"], model_id)

    if verbose:
        log.info("Raw Claude response:\n%s", message.content)

    # Checked before content is read: a declined request returns HTTP 200
    # with no assessment in it.
    if message.stop_reason == "refusal":
        details = getattr(message, "stop_details", None)
        category = getattr(details, "category", None) if details else None
        log.error("Model declined the request (category %s)", category)
        return _failed_assessment(
            f"model declined the request (category {category})",
            f"stop_details: {details}")

    # Truncated JSON is not an assessment, even if most of it arrived.
    if message.stop_reason == "max_tokens":
        log.error("Reply hit max_tokens (%s) before the assessment finished",
                  MAX_TOKENS)
        return _failed_assessment(
            f"reply truncated at max_tokens={MAX_TOKENS}",
            f"Raw content blocks: {message.content}")

    # By type, never by position: thinking blocks come first.
    text = next((b.text for b in message.content if b.type == "text"), None)
    if text is None:
        log.error("No text block in the reply")
        return _failed_assessment(
            "model returned no assessment",
            f"Raw content blocks: {message.content}")
    try:
        return json.loads(text)
    except ValueError as exc:
        log.error("No usable assessment in the reply: %s", exc)
        return _failed_assessment(
            "model returned no usable assessment",
            f"{exc}; raw content blocks: {message.content}")


def write_observation(obs: dict, dry_run: bool = False,
                      synthesis_db: Path = _DEFAULT_SYNTHESIS_DB,
                      model: str | None = None,
                      grouped: dict | None = None) -> None:
    """Persist the run. *grouped* is what the subscriber actually delivered.

    Recorded rather than assumed: the published record's domainsObserved was
    hardcoded to all four domains, so the 2026-09-09T18:00Z record asserted
    watershed, weather, aqi and fire had contributed to a run whose own
    reasoning began "received no node observations at all". The prose was
    right and the structured field was not, which is the worse way round —
    a consumer parsing the record never reads the prose.
    """
    if dry_run:
        log.info("[DRY RUN] Would write synthesis observation:")
        log.info("  Summary:      %s", obs.get("summary", ""))
        log.info("  Overall risk: %s", obs.get("overall_risk", ""))
        log.info("  Flagged:      %s", obs.get("flagged", False))
        return

    synthesis_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(synthesis_db)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS synthesis_observations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            observed_at TEXT NOT NULL,
            summary TEXT NOT NULL,
            fire_risk TEXT, flood_risk TEXT,
            air_quality_risk TEXT, overall_risk TEXT,
            flagged INTEGER NOT NULL DEFAULT 0,
            flag_reason TEXT, reasoning TEXT,
            model TEXT, input_tokens INTEGER, output_tokens INTEGER,
            -- What actually reached this run, as opposed to what the record
            -- used to assert unconditionally. domains_observed was hardcoded
            -- to all four in the publisher, so the 2026-09-09T18:00Z record
            -- claimed watershed, weather, aqi and fire all contributed to a
            -- run whose own reasoning opened "received no node observations
            -- at all". A consumer reading the structured field got the
            -- opposite of the prose.
            domains_observed TEXT, node_count INTEGER,
            -- The at:// URIs of the records this run actually read. The
            -- Viewer previously reconstructed this from its own 24h constant
            -- and showed observations the advisory never saw.
            source_records TEXT
        )
    """)
    # Older synthesis.db files predate the model column.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(synthesis_observations)")}
    for _name, _decl in (("model", "TEXT"),
                         ("input_tokens", "INTEGER"),
                         ("output_tokens", "INTEGER"),
                         ("domains_observed", "TEXT"),
                         ("node_count", "INTEGER"),
                         ("source_records", "TEXT")):
        if _name not in cols:
            conn.execute(f"ALTER TABLE synthesis_observations ADD COLUMN {_name} {_decl}")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO synthesis_observations (
            observed_at, summary, fire_risk, flood_risk,
            air_quality_risk, overall_risk, flagged, flag_reason, reasoning, model,
            input_tokens, output_tokens, domains_observed, node_count,
            source_records
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            now, obs.get("summary", ""),
            obs.get("fire_risk", "unknown"), obs.get("flood_risk", "unknown"),
            obs.get("air_quality_risk", "unknown"), obs.get("overall_risk", "unknown"),
            int(obs.get("flagged", False)),
            obs.get("flag_reason", ""), obs.get("reasoning", ""), model,
            _LAST_USAGE["input_tokens"], _LAST_USAGE["output_tokens"],
            json.dumps(sorted((grouped or {}).keys())),
            len({r.get("node_id") for rs in (grouped or {}).values() for r in rs}),
            # Sorted so the array is stable run to run and diffable; the
            # Viewer orders by observedAt for display anyway.
            json.dumps(sorted(
                r["at_uri"] for rs in (grouped or {}).values() for r in rs
                if r.get("at_uri")
            )),
        ),
    )
    conn.commit()
    conn.close()
    log.info("Synthesis observation written to %s", synthesis_db)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Synthesis agent (ATProto version)")
    parser.add_argument("--model", choices=list(MODELS.keys()), default=DEFAULT_MODEL)
    parser.add_argument("--lookback", type=float, default=24.0,
                        help="Hours of observations to consider (default 24)")
    parser.add_argument("--memory", type=int, default=14,
                        help="Prior synthesis runs to include as memory (default 14 = 7 days)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--subscriber-db", type=Path, default=_DEFAULT_SUBSCRIBER_DB,
                        help="Path to subscriber.db (default: ../ATProto/data/subscriber.db on Pi, "
                             "override to Synthesis/data/subscriber.db when running from repo)")
    parser.add_argument("--synthesis-db", type=Path, default=_DEFAULT_SYNTHESIS_DB,
                        help="Path to synthesis output DB (default: agent/data/synthesis.db)")
    args = parser.parse_args()

    subscriber_db = args.subscriber_db
    synthesis_db  = args.synthesis_db

    log.info("=== Synthesis Agent (ATProto) starting ===")
    # Log what will actually be read, not what was asked for. The previous
    # line printed the request and was wrong by nine hours.
    log.info("Model: %s  |  Dry run: %s  |  Lookback: %.0fh",
             args.model, args.dry_run,
             effective_lookback(args.lookback, subscriber_db))
    log.info("Subscriber DB: %s", subscriber_db)
    log.info("Synthesis DB:  %s", synthesis_db)

    context = gather_context(lookback_hours=args.lookback,
                             memory_runs=args.memory,
                             subscriber_db=subscriber_db,
                             synthesis_db=synthesis_db,
                             dry_run=args.dry_run)

    # What actually arrived, read back so the record can state it rather than
    # assume it. Cheap, and subscriber.db does not change during a run.
    grouped = read_recent_observations(args.lookback, subscriber_db=subscriber_db)
    if not grouped:
        log.warning("No observations reached this run — the published record "
                    "will say so (domainsObserved empty, nodeCount 0).")

    observation = reason(context, args.model, verbose=args.verbose)

    log.info("--- Synthesis conclusion ---")
    log.info("Fire risk:    %s", observation.get("fire_risk", ""))
    log.info("Flood risk:   %s", observation.get("flood_risk", ""))
    log.info("AQI risk:     %s", observation.get("air_quality_risk", ""))
    log.info("Overall risk: %s", observation.get("overall_risk", ""))
    log.info("Flagged:      %s", observation.get("flagged", False))
    log.info("Summary: %s", observation.get("summary", ""))

    # Write predictions BEFORE the synthesis observation — the ledger is updated
    # even if the container is interrupted before publisher.py runs.
    write_predictions(observation, synthesis_db=synthesis_db, dry_run=args.dry_run)
    write_observation(observation, dry_run=args.dry_run, synthesis_db=synthesis_db,
                      grouped=grouped,
                      model=_LAST_MODEL["id"] or MODELS[args.model])
    log.info("=== Synthesis Agent (ATProto) run complete ===")


if __name__ == "__main__":
    main()
