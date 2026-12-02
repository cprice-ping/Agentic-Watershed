"""
ATProto Synthesis Publisher
---------------------------
Publishes synthesis (cross-domain advisory) observations to ATProto
as the synthesis identity — a separate Bluesky account from the node.

This is a distinct identity from the node publisher (ATProto/publisher.py):

  Node identity    (BSKY_HANDLE / BSKY_APP_PASSWORD)
    → napanode1.bsky.social (napa-node-01)
    → publishes: watershed, weather, aqi domain observations
    → audience: other agents subscribing to the firehose

  Synthesis identity  (BSKY_SYNTH_HANDLE / BSKY_SYNTH_APP_PASSWORD)
    → napasynth01.bsky.social (napa-synth-01)   ← needs creating
    → publishes: cross-domain advisory summaries
    → audience: people who want plain-language risk assessments

Separating these identities means:
  - A person can follow the synthesis account for advisories without
    seeing the raw domain observations
  - The synthesis DID can be moved to a different machine without
    touching the node's credentials
  - Trust is explicit: the synthesis account's DID is a distinct
    identity from the node, with its own key material

Setup required before first run:
  1. Create a Bluesky account for synthesis (e.g. napasynth01.bsky.social)
  2. Generate an App Password in Settings → Privacy → App Passwords
  3. Set BSKY_SYNTH_HANDLE and BSKY_SYNTH_APP_PASSWORD in /etc/environment

Usage:
  python publisher.py           # publish any unpublished synthesis observations
  python publisher.py --dry-run

Cron (run after synthesis agent — 15 min after agent fires):
  15 6,18 * * * . /etc/environment && cd /home/cprice/Agentic/Synthesis && .venv/bin/python publisher.py >> logs/publisher.log 2>&1
"""

import argparse
import json
import logging
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

import snapshot_tile

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

# Pi layout:    /Agentic/Synthesis/data/synthesis.db
# Laptop/repo:  Synthesis/agent/data/synthesis.db  (agent writes here when run in-tree)
_DEFAULT_SYNTHESIS_DB = Path(__file__).parent / "agent" / "data" / "synthesis.db"
_DEFAULT_PUBLISHER_DB = Path(__file__).parent / "data" / "synth_publisher.db"
_DEFAULT_SUBSCRIBER_DB = Path(__file__).parent / "data" / "subscriber.db"

# The same trusted-publisher list the subscriber reads, carried into the
# snapshot tile so its Viewer labels nodes without fetching publishers.json.
_DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
_PUBLISHERS_PATH = (_DATA_DIR / "publishers.json"
                    if (_DATA_DIR / "publishers.json").exists()
                    else Path(__file__).parent / "publishers.json")


def trusted_publishers() -> dict:
    try:
        return json.loads(_PUBLISHERS_PATH.read_text())
    except (OSError, ValueError):
        return {}

BSKY_PDS  = "https://bsky.social"
LEXICON   = "net.cpricedomain.temp.monitor.observation"
SYNTH_ID  = "napa-synth-01"

# Static observation viewer (see Viewer/) — shows the full reasoning and
# underlying domain records behind a (necessarily truncated) advisory post.
VIEWER_BASE = os.environ.get("VIEWER_BASE_URL", "https://viewer.watershed-agent.dev")
VIEWER_LINK_LABEL = "🔗 Full reasoning & underlying observations"

# Same text as ATProto/publisher.py's NOTICE — see there for why every record
# carries it. The post gets the short form: Bluesky's 300 graphemes are
# shared with the summary, and the full form is one tap away in the record.
NOTICE = ("For awareness only. Not a substitute for official emergency guidance: follow local authorities and alerts.")
POST_NOTICE = "Awareness only, not official emergency guidance."


def viewer_url(record_uri: str) -> str:
    return f"{VIEWER_BASE}/?uri={quote(record_uri, safe='')}"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%dT%H:%M:%S",
)
log = logging.getLogger("atproto.synth_publisher")


# ---------------------------------------------------------------------------
# Publisher DB
# ---------------------------------------------------------------------------

def init_publisher_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS published (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            published_at TEXT NOT NULL,
            source_id    INTEGER NOT NULL UNIQUE,
            observed_at  TEXT NOT NULL,
            at_uri       TEXT,
            overall_risk TEXT,
            flagged      INTEGER DEFAULT 0
        );
    """)
    conn.commit()
    return conn


def already_published(conn: sqlite3.Connection, source_id: int) -> bool:
    return conn.execute(
        "SELECT id FROM published WHERE source_id = ?", (source_id,)
    ).fetchone() is not None


def mark_published(conn: sqlite3.Connection, source_id: int, observed_at: str,
                   at_uri: str, overall_risk: str, flagged: bool) -> None:
    conn.execute(
        """INSERT OR IGNORE INTO published
           (published_at, source_id, observed_at, at_uri, overall_risk, flagged)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (datetime.now(timezone.utc).isoformat(), source_id,
         observed_at, at_uri, overall_risk, int(flagged)),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# ATProto session (shared with node publisher — could extract to a lib later)
# ---------------------------------------------------------------------------

def _atproto_safe_record(value):
    """Stringify every float in a record. DAG-CBOR has no float type.

    Synthesis publishes one numeric field today (nodeCount, already an int),
    so nothing here is currently at risk — this is here so that adding one
    later cannot repeat what happened on the node. On 2026-09-13 a bearing
    went out as a raw 21.9 and the PDS rejected every fire record for a day,
    leaving a synthesis run with no fire domain at all.

    A second copy of the node's atproto_safe_record, deliberately. The two
    publishers deploy as independent containers and this one builds from
    Synthesis/ rather than the repo root, so a shared root module is not in
    its build context at all — unlike ATProto/publisher.py, which is why
    haversine could be merged into geo.py and this cannot. Ten lines of pure
    function against restructuring an image.

    bool before float: bool is an int subclass and DAG-CBOR has booleans, so
    True must survive as True.
    """
    if isinstance(value, dict):
        return {k: _atproto_safe_record(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_atproto_safe_record(v) for v in value]
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return str(value)
    return value


class BlueskySession:
    def __init__(self, handle: str, app_password: str):
        self.handle = handle
        self.app_password = app_password
        self.did = None
        self.access_jwt = None
        self.client = httpx.Client(base_url=BSKY_PDS, timeout=30)

    def login(self) -> None:
        resp = self.client.post(
            "/xrpc/com.atproto.server.createSession",
            json={"identifier": self.handle, "password": self.app_password},
        )
        resp.raise_for_status()
        data = resp.json()
        self.did = data["did"]
        self.access_jwt = data["accessJwt"]
        log.info("Logged in as %s (DID: %s)", self.handle, self.did)

    def create_record(self, collection: str, record: dict) -> str:
        return self.create_record_full(collection, record)[0]

    def create_record_full(self, collection: str, record: dict) -> tuple[str, str]:
        """(uri, cid). The snapshot tile records the advisory's CID, so the
        sealed copy names the exact version it holds."""
        resp = self.client.post(
            "/xrpc/com.atproto.repo.createRecord",
            headers={"Authorization": f"Bearer {self.access_jwt}"},
            json={"repo": self.did, "collection": collection,
                  "record": _atproto_safe_record(record)},
        )
        resp.raise_for_status()
        data = resp.json()
        return data.get("uri", ""), data.get("cid", "")

    def create_post(self, text: str, tags: list[str] = None,
                    link_url: str = None, link_label: str = None) -> str:
        now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        facets = []
        full_text = text

        if link_url and link_label:
            full_text = full_text + "\n\n" + link_label
            full_bytes = full_text.encode("utf-8")
            needle = link_label.encode("utf-8")
            idx = full_bytes.rfind(needle)
            if idx != -1:
                facets.append({
                    "index": {"byteStart": idx, "byteEnd": idx + len(needle)},
                    "features": [{"$type": "app.bsky.richtext.facet#link", "uri": link_url}],
                })

        if tags:
            tag_str = " " + " ".join(f"#{t}" for t in tags)
            full_text = full_text + tag_str
            full_bytes = full_text.encode("utf-8")
            for tag in tags:
                needle = f"#{tag}".encode("utf-8")
                idx = full_bytes.find(needle)
                if idx == -1:
                    continue
                facets.append({
                    "index": {"byteStart": idx, "byteEnd": idx + len(needle)},
                    "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag}],
                })

        record = {"$type": "app.bsky.feed.post", "text": full_text, "createdAt": now}
        if facets:
            record["facets"] = facets
        return self.create_record("app.bsky.feed.post", record)


# ---------------------------------------------------------------------------
# Build synthesis lexicon record and post
# ---------------------------------------------------------------------------

# Declared limits from the lexicon, enforced here because nothing else does.
# Neither PDS validates an unknown custom lexicon, so an over-length field is
# accepted silently and the record is only discoverably invalid later — the
# 2026-09-04 advisory published a 996-byte flagReason against a 200-byte cap
# and nothing anywhere complained.
FLAG_REASON_MAX_BYTES = 200
SUMMARY_MAX_BYTES     = 2000


def _fit(text: str, max_bytes: int) -> str:
    """Truncate to the lexicon's byte limit on a character boundary."""
    encoded = (text or "").encode("utf-8")
    if len(encoded) <= max_bytes:
        return text or ""
    # Reserve room for the ellipsis, then back off to a valid UTF-8 boundary.
    return encoded[:max_bytes - 3].decode("utf-8", errors="ignore") + "…"


def build_synthesis_record(row: dict, observed_at: str, synth_did: str) -> dict:
    summary = row.get("summary", "") or ""
    flag_reason = row.get("flag_reason", "") or ""
    reasoning = row.get("reasoning", "") or ""

    # The agent has been putting its long-form analysis in flag_reason and
    # leaving reasoning empty, which inverts what the two fields are for:
    # reasoning is the auditable record, flagReason is a one-line label. When
    # that happens, keep the text rather than truncating it away — move it to
    # the field it belongs in, and log loudly enough to notice.
    if not reasoning.strip() and len(flag_reason.encode("utf-8")) > FLAG_REASON_MAX_BYTES:
        log.warning(
            "flag_reason is %d bytes with an empty reasoning field — treating it "
            "as the reasoning and truncating flagReason to the lexicon's %d-byte "
            "limit. The agent should be writing long-form analysis to reasoning.",
            len(flag_reason.encode("utf-8")), FLAG_REASON_MAX_BYTES,
        )
        reasoning = flag_reason

    if len(summary.encode("utf-8")) > SUMMARY_MAX_BYTES:
        log.warning("summary is %d bytes; truncating to the lexicon's %d-byte limit",
                    len(summary.encode("utf-8")), SUMMARY_MAX_BYTES)

    record = {
        "$type": LEXICON,
        "observedAt": observed_at,
        "nodeId": SYNTH_ID,
        "observationType": f"{LEXICON}#synthesis",
        "notice": NOTICE,
        "summary": _fit(summary, SUMMARY_MAX_BYTES),
        "flagged": bool(row.get("flagged", False)),
        "flagReason": _fit(flag_reason, FLAG_REASON_MAX_BYTES),
        "agentModel": row.get("model") or "unknown",
        "synthesis": {
            # Default "unknown", not "none": a row missing a risk value
            # has no assessment for that domain, and "none" would publish
            # that gap as an all-clear.
            "fireRisk":        row.get("fire_risk", "unknown"),
            "floodRisk":       row.get("flood_risk", "unknown"),
            "airQualityRisk":  row.get("air_quality_risk", "unknown"),
            "overallRisk":     row.get("overall_risk", "unknown"),
            "synthesisDid":    synth_did,
            # What actually reached the run, recorded by the agent. This was
            # hardcoded to all four domains, so the 2026-09-09T18:00Z record
            # asserted watershed, weather, aqi and fire had all contributed to
            # a run whose own reasoning opened "received no node observations
            # at all". The prose was right and the structured field was not,
            # which is the worse way round: a consumer parsing the record
            # never reads the prose.
            "domainsObserved": _domains_observed(row),
            "nodeCount":       int(row["node_count"] or 0)
                               if _has(row, "node_count") else 0,
            # The exact records this run read. Without it the Viewer had to
            # reconstruct the set from its own 24h constant, which never
            # matched the subscriber's window and so displayed observations
            # the advisory had never seen under the heading "Underlying
            # Observations".
            # Full cross-domain reasoning, not just the public-facing summary —
            # makes the ATProto record itself the complete, publicly auditable
            # source of truth rather than just what fits in a Bluesky post.
            "reasoning":       reasoning,
        },
    }

    # Set only when non-empty. [] and absent mean different things: [] asserts
    # "this run read no records", which is true of a genuinely empty window
    # but not of a row written before this column existed. The Viewer needs to
    # tell them apart — absent means fall back to reconstructing the window,
    # empty means there was nothing to show.
    sources = _source_records(row)
    if sources:
        record["synthesis"]["sourceRecords"] = sources
    return record


def _has(row, key) -> bool:
    """Whether a row carries a column — older synthesis.db files predate these."""
    try:
        return row[key] is not None
    except (IndexError, KeyError):
        return False


def _domains_observed(row) -> list[str]:
    """The domains that actually contributed, as recorded by the agent.

    An empty list is a real assertion — it says nothing reached this run —
    and is published as such rather than being padded out to look complete.
    A row from before this column existed returns empty for the same reason:
    the honest answer to "which domains contributed" is not "all of them".
    """
    if not _has(row, "domains_observed"):
        return []
    try:
        value = json.loads(row["domains_observed"])
    except (TypeError, ValueError):
        return []
    return [str(d) for d in value] if isinstance(value, list) else []


def _source_records(row) -> list[str]:
    """The at:// URIs the agent actually read, as it recorded them.

    Omitted from the record entirely when empty rather than published as [],
    because the two mean different things here and a consumer must be able to
    tell them apart. An empty array would assert "this run read no records",
    which is true only for a genuinely empty window; a row from before this
    column existed cannot make that claim, and the Viewer needs to fall back
    to its window reconstruction for those rather than render nothing.
    """
    if not _has(row, "source_records"):
        return []
    try:
        value = json.loads(row["source_records"])
    except (TypeError, ValueError):
        return []
    return [str(u) for u in value] if isinstance(value, list) else []


def build_post(row: dict) -> tuple[str, list[str]]:
    overall = row.get("overall_risk", "none")
    flagged = bool(row.get("flagged", False))
    summary = row.get("summary", "")

    risk_emoji = {"none": "🟢", "low": "🟢", "moderate": "🟡",
                  "high": "🟠", "extreme": "🔴"}.get(overall, "⚪")
    header = f"{risk_emoji} Napa Valley Advisory — {overall.upper()} risk"

    tags = ["NapaValley", "NapaFire", "NapaWeather"]
    if row.get("fire_risk") in ("high", "extreme"):
        tags.append("FireWeather")
    if row.get("flood_risk") in ("high", "extreme"):
        tags.append("FloodWatch")
    if flagged:
        tags.append("Flagged")

    tag_str = " " + " ".join(f"#{t}" for t in tags)
    # Reserve room for "\n\n" + the viewer link line added by create_post(),
    # so the full post (summary + link + tags) still fits Bluesky's 300-grapheme limit.
    overhead = (len(header) + 2 + 2 + len(POST_NOTICE)
                + len(tag_str) + 2 + len(VIEWER_LINK_LABEL))
    max_summary = 300 - overhead
    if len(summary) > max_summary:
        summary = summary[:max_summary - 1] + "…"

    return f"{header}\n\n{summary}\n\n{POST_NOTICE}", tags


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Synthesis ATProto publisher")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--synthesis-db", type=Path, default=_DEFAULT_SYNTHESIS_DB,
                        help="Path to synthesis.db (default: agent/data/synthesis.db)")
    parser.add_argument("--subscriber-db", type=Path, default=_DEFAULT_SUBSCRIBER_DB,
                        help="subscriber.db for this run: the source records the "
                             "snapshot tile seals (default: data/subscriber.db)")
    parser.add_argument("--publisher-db", type=Path, default=_DEFAULT_PUBLISHER_DB,
                        help="Path to synth_publisher.db (default: data/synth_publisher.db)")
    args = parser.parse_args()

    SYNTHESIS_DB = args.synthesis_db

    handle = os.environ.get("BSKY_SYNTH_HANDLE", "").strip()
    app_password = os.environ.get("BSKY_SYNTH_APP_PASSWORD", "").strip()

    if not args.dry_run and (not handle or not app_password):
        raise RuntimeError(
            "BSKY_SYNTH_HANDLE and BSKY_SYNTH_APP_PASSWORD must be set. "
            "Create a Bluesky account for the synthesis identity and generate an App Password. "
            "This is a separate account from the node (BSKY_HANDLE)."
        )

    if not SYNTHESIS_DB.exists():
        log.warning("Synthesis DB not found at %s — nothing to publish", SYNTHESIS_DB)
        return

    pub_conn = init_publisher_db(args.publisher_db)

    # Read unpublished synthesis observations
    conn = sqlite3.connect(SYNTHESIS_DB)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT rowid AS source_id, * FROM synthesis_observations ORDER BY rowid DESC LIMIT 1"
    ).fetchall()
    conn.close()

    unpublished = [dict(r) for r in rows if not already_published(pub_conn, r["source_id"])]
    if not unpublished:
        log.info("Nothing new to publish")
        return

    log.info("=== Synthesis Publisher starting ===")
    log.info("Account: %s  |  Dry run: %s  |  Unpublished: %d",
             handle or "(dry-run)", args.dry_run, len(unpublished))

    session = None
    if not args.dry_run:
        session = BlueskySession(handle, app_password)
        session.login()

    for row in reversed(unpublished):  # oldest first
        source_id = row["source_id"]
        observed_at = (row.get("observed_at") or "").replace("+00:00", "Z")
        if observed_at and not observed_at.endswith("Z"):
            observed_at += "Z"

        post_text, tags = build_post(row)
        overall_risk = row.get("overall_risk", "none")
        flagged = bool(row.get("flagged", False))

        if args.dry_run:
            log.info("[DRY RUN] Would publish synthesis observation %d:", source_id)
            log.info("  Risk: %s  |  Flagged: %s", overall_risk, flagged)
            log.info("  Post: %s", post_text[:120] + "...")
            mark_published(pub_conn, source_id, observed_at, "dry-run", overall_risk, flagged)
            continue

        try:
            record = build_synthesis_record(row, observed_at, session.did)
            record_uri, record_cid = session.create_record_full(LEXICON, record)
            log.info("Published lexicon record: %s", record_uri)

            # Best effort: returns None and logs on any failure, never raises.
            snapshot_tile.seal(session, VIEWER_BASE, args.subscriber_db,
                               trusted_publishers(), record_uri, record_cid,
                               _atproto_safe_record(record))

            post_uri = session.create_post(
                post_text, tags,
                link_url=viewer_url(record_uri), link_label=VIEWER_LINK_LABEL,
            )
            log.info("Published advisory post: %s", post_uri)

            mark_published(pub_conn, source_id, observed_at, record_uri, overall_risk, flagged)

        except httpx.HTTPStatusError as exc:
            log.error("Failed to publish observation %d: %s — %s",
                      source_id, exc, exc.response.text)
        except httpx.HTTPError as exc:
            log.error("Failed to publish observation %d: %s", source_id, exc)

    log.info("=== Synthesis Publisher complete ===")


if __name__ == "__main__":
    main()
