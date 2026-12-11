"""
Snapshot tile — each advisory sealed with the records it read
-------------------------------------------------------------
The Viewer reads live: it resolves DIDs and fetches records from each PDS
every time it loads, so it shows what the network holds today. This module
publishes a second, fixed view beside each advisory: a Web Tile
(https://webtil.es/llms.txt, part of DASL) holding the Viewer page, its
fonts, and a snapshot.json with the synthesis record and every source record
it cites, as Synthesis held them when it ran.

A tile's files are addressed by their content hash and it cannot reach the
network, so the tile is a fixed record of one run: nothing in it can
change or be fetched later. The renderer and fonts hash the same every run,
so the PDS stores them once and each advisory adds only its snapshot.json.

The renderer is fetched from the deployed Viewer at publish time rather than
copied into this image. This image builds from Synthesis/ alone (see
publisher.py's _atproto_safe_record), and the deployed Viewer is the one
readers see, so the tile seals the renderer that was live at the time.

Best effort by design. Any failure is logged and returns None; the advisory
record and post never wait on the tile.

Published as ing.dasl.masl under the same record key as the advisory, so
at://<synth-did>/ing.dasl.masl/<rkey> is the tile for
at://<synth-did>/net.cpricedomain.temp.monitor.observation/<rkey>.
"""

import hashlib
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import httpx
import libipld

log = logging.getLogger("atproto.synth_publisher")

COLLECTION = "ing.dasl.masl"

# The Viewer replaces nothing itself: this comment in its HTML becomes the
# script that switches it to snapshot mode. If the deployed Viewer lacks the
# hook it predates snapshot mode, and the tile is skipped rather than
# published as a page that would try to read live and be refused.
HOOK = "<!-- tile-snapshot-hook -->"
HOOK_SCRIPT = '<script>window.WATERSHED_SNAPSHOT_URL = "/snapshot.json";</script>'

# Paths in the tile, and their content types. Fonts and their licences
# travel together: the OFL requires the licence to accompany the font.
RENDERER_FILES = {
    "/fonts/newsreader-latin-opsz-normal.woff2": "font/woff2",
    "/fonts/jetbrains-mono-latin-400-normal.woff2": "font/woff2",
    "/fonts/LICENSE-newsreader.txt": "text/plain; charset=utf-8",
    "/fonts/LICENSE-jetbrains-mono.txt": "text/plain; charset=utf-8",
}

# Shipped when the Viewer has them, skipped when it does not. The basemap is
# built once by Viewer/tools/build_basemap.py; the page removes the map
# image and its credit when the file is absent, so a tile without it is
# complete, just plainer.
OPTIONAL_RENDERER_FILES = {
    "/basemap.jpg": "image/jpeg",
    "/basemap.txt": "text/plain; charset=utf-8",
}

_SHA256 = bytes([0x12, 0x20])


def raw_cid(data: bytes) -> str:
    """CIDv1, raw codec, SHA-256: the address of one tile resource."""
    return libipld.encode_multibase(
        "b", bytes([0x01, 0x55]) + _SHA256 + hashlib.sha256(data).digest())


def manifest_cid(manifest: dict) -> str:
    """CIDv1, DAG-CBOR (DRISL) codec, SHA-256 of the manifest object.

    {"$link": ...} becomes raw CID bytes, which libipld encodes as a CBOR
    tag-42 link. Checked on 2026-12-02 against the published Minesweeper
    tile: this reproduced its record's cid exactly.
    """
    def links(o):
        if isinstance(o, dict):
            if set(o) == {"$link"}:
                return libipld.decode_multibase(o["$link"])[1]
            return {k: links(v) for k, v in o.items()}
        if isinstance(o, list):
            return [links(v) for v in o]
        return o
    encoded = libipld.encode_dag_cbor(links(manifest))
    return libipld.encode_multibase(
        "b", bytes([0x01, 0x71]) + _SHA256 + hashlib.sha256(encoded).digest())


def fetch_renderer(viewer_base: str) -> dict[str, tuple[bytes, str]] | None:
    """The Viewer page, hooked into snapshot mode, plus its fonts."""
    with httpx.Client(timeout=30, follow_redirects=True) as client:
        resp = client.get(f"{viewer_base}/")
        resp.raise_for_status()
        html = resp.text
        if HOOK not in html:
            log.warning("Snapshot tile skipped: the Viewer at %s has no snapshot "
                        "hook (deployed before snapshot mode)", viewer_base)
            return None
        files = {"/": (html.replace(HOOK, HOOK_SCRIPT, 1).encode("utf-8"),
                       "text/html; charset=utf-8")}
        for path, ctype in RENDERER_FILES.items():
            r = client.get(f"{viewer_base}{path}")
            r.raise_for_status()
            files[path] = (r.content, ctype)
        for path, ctype in OPTIONAL_RENDERER_FILES.items():
            r = client.get(f"{viewer_base}{path}")
            # A static host may answer a missing file with its index page:
            # only take what comes back as the type expected.
            if r.status_code == 200 and r.headers.get(
                    "content-type", "").split(";")[0] == ctype.split(";")[0]:
                files[path] = (r.content, ctype)
    return files


def source_records(subscriber_db: Path, uris: list[str]) -> list[dict]:
    """The cited records, as the subscriber stored them for this run."""
    if not uris or not subscriber_db.exists():
        return []
    conn = sqlite3.connect(subscriber_db)
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(observations)")}
        cid_col = "record_cid" if "record_cid" in cols else "NULL"
        marks = ",".join("?" * len(uris))
        rows = conn.execute(
            f"SELECT at_uri, raw_record, {cid_col} FROM observations "
            f"WHERE at_uri IN ({marks})", uris).fetchall()
    finally:
        conn.close()
    # Each source carries the CID its PDS reported when this run read it:
    # the content hash of that exact version, so anyone can ask the node's
    # PDS for the record and see whether it is still the one the advisory
    # was built on. Omitted rather than null when the subscriber had none.
    out = []
    for uri, raw, cid in rows:
        if not raw:
            continue
        rec = {"uri": uri, "value": json.loads(raw)}
        if cid:
            rec["cid"] = cid
        out.append(rec)
    return out


def build_snapshot(record_uri: str, record_cid: str, record: dict,
                   sources: list[dict], publishers: dict) -> bytes:
    """snapshot.json, in the envelope shape the Viewer reads from a PDS."""
    return json.dumps({
        "version": 2,     # 2: sources carry the CID read (2026-12-03)
        "sealedAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "publishers": publishers,
        "synthesis": {"uri": record_uri, "cid": record_cid, "value": record},
        "sources": sources,
    }, ensure_ascii=False, indent=1).encode("utf-8")


def tile_files(renderer: dict, snapshot: bytes) -> dict[str, tuple[bytes, str]]:
    files = dict(renderer)
    files["/snapshot.json"] = (snapshot, "application/json")
    return files


def publish(session, rkey: str, files: dict[str, tuple[bytes, str]],
            name: str, description: str) -> str:
    """Upload each file as a blob, then write the ing.dasl.masl record.

    Raises on any mismatch between what was sent and what the PDS stored:
    a manifest naming a blob the PDS holds under another CID would publish a
    tile that cannot load.
    """
    auth = {"Authorization": f"Bearer {session.access_jwt}"}
    resources = {}
    for path, (data, ctype) in files.items():
        resp = session.client.post(
            "/xrpc/com.atproto.repo.uploadBlob",
            headers={**auth, "Content-Type": "application/octet-stream"},
            content=data)
        resp.raise_for_status()
        blob = resp.json()["blob"]
        if blob["ref"]["$link"] != raw_cid(data) or blob["size"] != len(data):
            raise ValueError(f"PDS stored {path} as {blob['ref']['$link']} "
                             f"({blob['size']} bytes), expected {raw_cid(data)} "
                             f"({len(data)} bytes)")
        resources[path] = {"src": blob, "content-type": ctype}

    manifest = {
        "name": name,
        "description": description,
        "sizing": {"width": 720, "height": 900, "minWidth": 320},
        "categories": ["environment", "provenance"],
        "resources": resources,
    }
    record = {
        "$type": COLLECTION,
        "cid": manifest_cid(manifest),
        "tile": manifest,
        "createdAt": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    resp = session.client.post(
        "/xrpc/com.atproto.repo.putRecord", headers=auth,
        json={"repo": session.did, "collection": COLLECTION,
              "rkey": rkey, "record": record})
    resp.raise_for_status()
    return resp.json()["uri"]


def seal(session, viewer_base: str, subscriber_db: Path, publishers: dict,
         record_uri: str, record_cid: str, record: dict) -> str | None:
    """Build and publish the tile for one advisory. None on any failure."""
    try:
        renderer = fetch_renderer(viewer_base)
        if renderer is None:
            return None
        cited = (record.get("synthesis") or {}).get("sourceRecords") or []
        sources = source_records(subscriber_db, cited)
        if len(sources) < len(cited):
            # Sealed anyway: the Viewer states the shortfall, which is the
            # honest record of what this run could produce.
            log.warning("Snapshot tile: %d of %d cited records found in %s",
                        len(sources), len(cited), subscriber_db)
        snapshot = build_snapshot(record_uri, record_cid, record, sources, publishers)
        rkey = record_uri.rsplit("/", 1)[-1]
        when = (record.get("observedAt") or "")[:16].replace("T", " ")
        risk = (record.get("synthesis") or {}).get("overallRisk", "unknown")
        uri = publish(
            session, rkey, tile_files(renderer, snapshot),
            name=f"Napa Valley advisory {when} UTC",
            description=(f"Overall risk {risk}. The advisory and the "
                         f"{len(sources)} observations it read, sealed as "
                         f"published. For awareness only."))
        log.info("Published snapshot tile: %s", uri)
        return uri
    except Exception as exc:          # best effort: never block the advisory
        log.warning("Snapshot tile not published: %s", exc)
        return None
