"""
Fire Agent
----------
Autonomous agent that runs on a schedule (cron or manually).
No conversation, no human in the loop.

Flow per run:
  1. Load prior observations (memory)
  2. Call MCP tools to gather current hotspot data
  3. Send all context to Claude (Haiku by default — cheap, fast)
  4. Parse Claude's structured response
  5. Write observation back to DB via MCP tool

This agent's job is narrower than it might look: it does NOT assess fire
*weather* (that's the Weather agent's Red Flag Warning / wind / humidity
job) and does NOT assess *smoke* (that's AQI's PM2.5/ozone job). It answers
one specific question those two can't: is there an actual satellite-detected
heat source near Napa Valley right now. Synthesis correlates all three.

Usage:
  python agent.py                    # single run
  python agent.py --model sonnet     # use Sonnet for richer reasoning
  python agent.py --dry-run          # reason but don't write observation
  python agent.py --verbose          # print full Claude response

Cron (every 6 hours, offset from the other domain agents):
  0 3,9,15,21 * * * cd /path/to/Fire && python agent.py >> logs/agent.log 2>&1
"""

import argparse
import json
import os
import logging
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from string import Template

import anthropic

# Flag criteria come from thresholds.py, the same module mcp_server.py and
# flag_rules.py read, so the rules stated in the prompt below are generated
# rather than transcribed. They used to be transcribed, and they drifted.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import thresholds  # noqa: E402

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

MCP_SERVER_PATH = Path(__file__).parent / "mcp_server.py"
DB_PATH = Path(__file__).parent / "data" / "fire.db"

# Shared MCP client and run-outcome recording. At the repo root rather than
# copied per domain: four private copies of this is how the flag thresholds
# drifted, and all four had the same unguarded 30s timeout.
sys.path.insert(0, str(Path(__file__).parent.parent))
from agent_runtime import (  # noqa: E402
    call_mcp_tool as _call_mcp_tool, record_failed_run, MCPUnavailable,
)

_NODE_CFG = json.loads((Path(__file__).parent.parent / "node_config.json").read_text())

MODELS = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-5",
    "opus": "claude-opus-4-6",
}

DEFAULT_MODEL = "haiku"

_SYSTEM_PROMPT_TEMPLATE = """You are an autonomous fire-detection monitoring agent for Napa Valley, California.
You run on a schedule with no human present. Your job is narrow and specific:

You are NOT assessing fire weather (wind, humidity, Red Flag Warnings — a separate
Weather agent does that). You are NOT assessing smoke or air quality (a separate AQI
agent does that). Your job: is there an actual fire near Napa Valley right now.

You have two independent sources for that one question, and they fail in opposite
directions. NASA FIRMS sees heat anywhere in the bounding box within minutes, but
cannot tell a wildfire from a prescribed burn or a refinery flare, and misses small
fires — VIIRS pixels are 375m across with two overpasses a day. CAL FIRE's incident
list names and confirms a fire, but only after it is reported and published, and
only for the subset that gets an incident page. A fire visible to one may be
invisible to the other. Read both.

1. Check your memory (recent observations) for continuity
2. Check the collector's last poll status — distinguish "collector is healthy
   and there's genuinely nothing new" (status=ok) from "collector is failing"
   (status=error). A quiet hotspot table means different things depending on
   which of these it is — don't conflate them in your summary.
3. Check the nearest current hotspots and how many exist within $far_mi miles.
   get_nearest_hotspots only returns hotspots within its currency window
   (matching how far back FIRMS itself is queried) — an empty or short list
   there means nothing current nearby, full stop. Don't describe the feed
   itself as "frozen" or "stale" based on hotspot ages; that's answered by
   get_last_poll_status, not by how old the nearest hotspot is.
4. Read the NEW LOCATIONS section for what is actually new. It is the only section
   that distinguishes a new place from a re-observation: a satellite re-detects an
   active fire on every overpass — roughly six a day across three satellites — and
   each pass is a separate row, so a long HOTSPOTS: LAST 48 HOURS list is normal
   for a fire that has burned for weeks and is not evidence anything changed. Judge
   newness from that section alone, never from the length of the others. An empty
   new_locations list with many recent hotspots means an ongoing fire, not a new one.
5. Assess: are any hotspots close (<${near_mi}mi) or high-confidence? Is FRP
   (fire radiative power) rising, indicating a growing fire?
6. Write a clear, concise observation that will inform Synthesis's cross-domain
   reasoning — Synthesis will correlate your findings with Weather's wind direction
   and AQI's smoke signature to determine if a detected hotspot explains observed smoke.

You must respond in this exact JSON format (no markdown, no extra text):
{
  "summary": "1-3 sentence summary of current hotspot status for the next agent run to read",
  "flagged": true or false,
  "reasoning": "Your full reasoning: what data you saw, what it means, why you flagged or didn't"
}

Flag (set flagged=true) if ANY of these are true:
$flag_criteria
- FRP (fire radiative power) rising materially at one location — at least
  $frp_rise_factor times the previous reading AND reaching the notable percentile
  (p$notable_pct) of this collector's own history. A small increase is not
  a growing fire: consecutive satellite retrievals of the same pixel differ
  by a few percent for reasons that have nothing to do with the fire.
- A new hotspot cluster appeared since the last observation that wasn't there before
- The collector's last poll status is "error" — this is a data-quality issue
  worth flagging on its own, distinct from a fire risk finding; say plainly
  that hotspot data could not be refreshed and existing hotspot data may be stale

Persistence exception: if the exact same hotspot, not high-confidence, has already
been observed and flagged in multiple consecutive prior runs, with no new
detections nearby, no FRP escalation, and no change in character, it's
reasonable to stop treating each identical re-observation as newly alarming.
If you do this, say so explicitly in the summary (e.g. "previously-flagged
persistent nominal-confidence hotspot, unchanged, not re-flagging") — don't
silently downgrade it without explanation. A genuinely new detection within
$near_mi miles always flags, regardless of how many old persistent ones exist.

FRP IS ONLY MEANINGFUL AGAINST THE RECORD. get_nearest_hotspots returns an
frp_context block with the median, the maximum on record, and the reading that
marks the $notable_pct th percentile, and each hotspot carries its own
frp_percentile and a count of stronger prior detections. Use them. Do not call
a reading large, unusual, unprecedented, or "beyond anything previously
reported" unless frp_is_notable is true and the count of stronger prior
detections supports it — a raw MW figure means nothing on its own, and the
record is this collector's history only, not the region's.

DETECTION IS NOT THREAT. A hotspot is a thermal anomaly at a location. It may
be a wildfire, a prescribed or agricultural burn, or a fixed industrial heat
source. get_nearest_hotspots now attaches a matching CAL FIRE incident where
one exists, which is the only thing that can tell them apart.

A MATCH IDENTIFIES; AN ABSENCE IDENTIFIES NOTHING. When a hotspot carries an
incident block, name it and use its acreage and containment — that is a
human-confirmed fire. When it carries incident: null, say the detection is
uncharacterised. Do NOT say it is not a fire, is harmless, or is likely
industrial. Two reasons: publication lags ignition, so a satellite sees heat
before an incident is reported and listed; and the feed is curated rather than
complete — 484 incidents statewide for all of 2026, small fires often never
listed, and no prescribed-burn category at all, so a controlled burn can never
match. Report unmatched detections without escalating on them.

DIRECTION IS GIVEN TO YOU. Every hotspot and incident carries `direction` (a
compass point) and `bearing_deg`, computed from its coordinates. Use those
words verbatim when you describe where something is. Do not work out a
compass point from latitude and longitude yourself — that estimate used to be
the only source of "the ENE cluster" and "14mi NE of Napa", and it reached a
published advisory with nothing able to check it. If `direction` is absent for
something, say its direction is not reported rather than guessing one. Which
side of the valley a fire sits on is not a detail: NE/E is the Diablo sector.

SAY WHETHER EACH CLUSTER IS IDENTIFIED. For every hotspot cluster you
describe, state whether it matched a named incident or not — "the SSW cluster
matches no published incident" is a required part of the report, not an
optional extra. An unidentified cluster and one identified as a 60%-contained
named fire warrant completely different responses from Synthesis, and it
cannot tell them apart unless you say which you are looking at.

The NEAREST KNOWN CAL FIRE INCIDENTS section covers the whole state, not just
the bounding box. Fires outside the box are invisible to the satellite feed —
a real fire at Willits on 2026-09-09 was 96 miles out and beyond it — so that
section is the only way a nearby but unmonitored fire reaches you at all.
Mention a genuinely close one even when no hotspot corresponds to it. Distance and FRP say
nothing about whether fire can reach the valley: terrain, fuel continuity and
water in between all matter and none of them are observed here. Report what
was detected, where, how strong relative to the record, and whether it is new
or persistent. Leave the threat judgement to Synthesis, and do not assert a
danger to Napa Valley that this data cannot establish.

Be specific about values. Reference actual distances, confidence levels, and FRP.
Confidence: quote confidence_label, not the raw code. VIIRS "l" is low, "n" is
nominal (the middle level, and the most common) and "h" is high. Never call an
"n" detection low-confidence.
If no hotspots are detected in range, say so plainly — a clear 'none detected' is
as useful as an alert, especially when correlated against AQI showing smoke with
no identified local source.
"""

# string.Template rather than .format() or an f-string: the prompt contains a
# literal JSON example, and brace-based substitution would collide with it.
SYSTEM_PROMPT = Template(_SYSTEM_PROMPT_TEMPLATE).substitute(
    flag_criteria=thresholds.flag_criteria_text(),
    near_mi=f"{thresholds.NEAR_DISTANCE_MI:g}",
    far_mi=f"{thresholds.FAR_DISTANCE_MI:g}",
    notable_pct=f"{thresholds.FRP_NOTABLE_PERCENTILE:g}",
    frp_rise_factor=f"{thresholds.FRP_RISE_MIN_FACTOR:g}",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("fire.agent")


# ---------------------------------------------------------------------------
# MCP client — calls tools by spawning the MCP server as a subprocess
# ---------------------------------------------------------------------------


def call_mcp_tool(tool_name: str, arguments: dict = None) -> str:
    """Delegate to the shared client, which retries once on timeout and
    raises MCPUnavailable rather than letting a bare TimeoutExpired end the
    run with no record of why."""
    return _call_mcp_tool(MCP_SERVER_PATH, tool_name, arguments,
                          client_name="fire-agent", log=log)


# ---------------------------------------------------------------------------
# Agent logic
# ---------------------------------------------------------------------------

def gather_context() -> str:
    """Call MCP tools to build a rich context string for the LLM."""
    log.info("Gathering context from MCP tools...")

    sections = []

    log.info("  → get_recent_observations")
    obs = call_mcp_tool("get_recent_observations", {"n": 3})
    sections.append(f"=== PREVIOUS AGENT OBSERVATIONS (memory) ===\n{obs}")

    log.info("  → get_last_poll_status")
    poll_status = call_mcp_tool("get_last_poll_status", {})
    sections.append(f"=== COLLECTOR STATUS (is the poller itself healthy?) ===\n{poll_status}")

    log.info("  → get_nearest_hotspots")
    nearest = call_mcp_tool("get_nearest_hotspots", {"n": 10})
    sections.append(f"=== NEAREST HOTSPOTS (most recent poll) ===\n{nearest}")

    log.info("  → get_active_incidents")
    incidents = call_mcp_tool("get_active_incidents", {"n": 10})
    sections.append(f"=== NEAREST KNOWN CAL FIRE INCIDENTS (statewide) ===\n{incidents}")

    log.info("  → get_hotspot_count_since (24h, 50mi)")
    count = call_mcp_tool("get_hotspot_count_since", {"hours_ago": 24.0, "max_distance_mi": 50.0})
    sections.append(f"=== HOTSPOT COUNT: LAST 24H WITHIN 50MI ===\n{count}")

    log.info("  → get_hotspots_since (48h)")
    recent = call_mcp_tool("get_hotspots_since", {"hours_ago": 48.0})
    sections.append(f"=== HOTSPOTS: LAST 48 HOURS (nearest first) ===\n{recent}")

    # The only section that distinguishes a new fire from a re-observation of
    # an old one. Every other hotspot section above counts rows, and a row is
    # one satellite pass: an already-burning fire fills them on every run.
    log.info("  → get_new_locations")
    fresh = call_mcp_tool("get_new_locations", {})
    sections.append(
        f"=== NEW LOCATIONS SINCE YOUR LAST OBSERVATION ===\n{fresh}")

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    context = f"Agent run at: {now}\n\n" + "\n\n".join(sections)
    return context


# Forced tool use — API validates arguments against this schema server-side
# and hands back an already-parsed dict via the tool_use block's .input.
_ASSESSMENT_TOOL = {
    "name": "submit_assessment",
    "description": "Submit the structured assessment for this monitoring run.",
    "input_schema": {
        "type": "object",
        "properties": {
            "summary": {
                "type": "string",
                "description": "1-3 sentence summary of current hotspot status for the next agent run to read",
            },
            "flagged": {
                "type": "boolean",
                "description": "True if a hotspot warrants attention or follow-up",
            },
            "reasoning": {
                "type": "string",
                "description": "Full reasoning: what data you saw, what it means, why you flagged or didn't",
            },
        },
        "required": ["summary", "flagged", "reasoning"],
    },
}


def reason(context: str, model_key: str, verbose: bool = False) -> dict:
    """Send context to Claude and return its structured assessment."""
    model_id = MODELS[model_key]
    log.info("Reasoning with %s (%s)...", model_key, model_id)
    # Record which model actually produced this observation. The MCP server
    # is spawned as a subprocess and inherits this, so the value reaching the
    # published record's `agentModel` field comes from the harness rather than
    # from the model's own say-so.
    os.environ["AGENT_MODEL"] = model_id

    client = anthropic.Anthropic()
    message = client.messages.create(
        model=model_id,
        max_tokens=2048,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": context}],
        tools=[_ASSESSMENT_TOOL],
        tool_choice={"type": "tool", "name": "submit_assessment"},
    )

    # Token usage, recorded so the monthly bill can be attributed per domain
    # rather than estimated. Passed to the MCP server the same way the model
    # id is — via the environment, because it is a measurement the harness
    # makes, not something the model reports about itself.
    usage = getattr(message, "usage", None)
    if usage is not None:
        os.environ["AGENT_INPUT_TOKENS"] = str(getattr(usage, "input_tokens", "") or "")
        os.environ["AGENT_OUTPUT_TOKENS"] = str(getattr(usage, "output_tokens", "") or "")
        log.info("Tokens: %s in / %s out",
                 getattr(usage, "input_tokens", "?"), getattr(usage, "output_tokens", "?"))

    if verbose:
        log.info("Raw Claude response:\n%s", message.content)

    tool_use = next((b for b in message.content if b.type == "tool_use"), None)
    if tool_use is None:
        log.error("No tool_use block in response despite forced tool_choice: %s", message.content)
        return {
            "summary": "Agent run failed: model did not return a tool call.",
            "flagged": True,
            "reasoning": f"Raw content blocks: {message.content}",
        }
    return tool_use.input


def write_observation(observation: dict, dry_run: bool = False) -> None:
    """Write the agent's conclusion back to DB via MCP tool."""
    if dry_run:
        log.info("[DRY RUN] Would write observation:")
        log.info("  Summary: %s", observation["summary"])
        log.info("  Flagged: %s", observation["flagged"])
        return

    log.info("Writing observation to DB...")
    result = call_mcp_tool(
        "write_agent_observation",
        {
            "summary": observation["summary"],
            "flagged": observation.get("flagged", False),
            "reasoning": observation.get("reasoning", ""),
        },
    )
    log.info("Observation written: %s", result)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Fire autonomous agent")
    parser.add_argument(
        "--model",
        choices=list(MODELS.keys()),
        default=DEFAULT_MODEL,
        help="Claude model to use (default: haiku)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Don't write observation")
    parser.add_argument("--verbose", action="store_true", help="Print full Claude response")
    args = parser.parse_args()

    log.info("=== Fire Agent starting ===")
    log.info("Model: %s  |  Dry run: %s", args.model, args.dry_run)

    context = gather_context()
    observation = reason(context, args.model, verbose=args.verbose)

    log.info("--- Agent conclusion ---")
    log.info("Summary: %s", observation.get("summary", ""))
    log.info("Flagged: %s", observation.get("flagged", False))

    write_observation(observation, dry_run=args.dry_run)
    log.info("=== Agent run complete ===")


if __name__ == "__main__":
    # A crashed run used to leave nothing behind: no row, no record, and a
    # publisher that logged "Nothing new to publish" — the same line it logs
    # for a domain that ran fine and had nothing new. Weather and watershed
    # were absent from synthesis for two days on 2026-09-09/10 and nothing in
    # the system said so. The failure row makes the gap self-describing.
    #
    # SystemExit and KeyboardInterrupt deliberately propagate untouched: an
    # operator stopping a run is not a fault, and --dry-run exits cleanly.
    try:
        main()
    except MCPUnavailable as exc:
        record_failed_run(DB_PATH, str(exc), log=log)
        log.error("=== Agent run FAILED: %s ===", exc)
        sys.exit(1)
    except Exception as exc:
        record_failed_run(DB_PATH, f"{type(exc).__name__}: {exc}", log=log)
        log.exception("=== Agent run FAILED ===")
        sys.exit(1)
