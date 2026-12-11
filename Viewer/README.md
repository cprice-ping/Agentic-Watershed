# Observation Viewer

A static page that shows both sides of an observation: the (necessarily
truncated) Bluesky advisory post, and the full underlying record — complete
reasoning, risk breakdown, and the domain agent observations that fed it.

No backend. `com.atproto.repo.getRecord` and `listRecords` are public,
unauthenticated reads on any PDS, so the page fetches records client-side
directly from wherever they live (Synthesis's PDS for the advisory,
the node's self-hosted PDS for domain records) — same pattern as
`curl`-ing them by hand, just rendered.

## How it's linked

`Synthesis/publisher.py` appends a link to every advisory post pointing at:

```
https://viewer.watershed-agent.dev/?uri=at://<synthesis-did>/net.cpricedomain.temp.monitor.observation/<rkey>
```

The viewer resolves that `at://` URI's DID via the public PLC directory
(`plc.directory`) to find its PDS, fetches the full synthesis record, then
separately fetches domain records from `publishers.json`'s trusted node
DIDs and filters to the same lookback window (24h) Synthesis itself used
when it ran — there's no explicit link from a synthesis record to the
specific domain records it read, so this is an approximation by time window,
not an exact reference.

## `publishers.json`

Mirrors `Synthesis/publishers.json`. This page has no server, so it can't
read the repo's copy directly — **keep this file in sync by hand** when a
node's DID changes or a new node is added. (Small enough scale that this is
fine; if the node count grows meaningfully, worth fetching this from a
public URL instead of duplicating it.)

## Snapshot tiles

Since 2026-12-02 Synthesis also seals each advisory into a
[Web Tile](https://webtil.es/llms.txt): this page, its fonts, and a
`snapshot.json` holding the advisory and every record it cites, published as
`at://<synthesis-did>/ing.dasl.masl/<same rkey as the advisory>`. See
`Synthesis/snapshot_tile.py`.

A tile cannot reach the network, so this page has a snapshot mode. The
`<!-- tile-snapshot-hook -->` comment above the main script is replaced in
the tile by a line setting `WATERSHED_SNAPSHOT_URL`; with it set, every read
comes from the snapshot and the "Latest" button becomes a link to the live
Viewer. Served here, the hook stays a comment and nothing changes.

Keep the hook. The publisher fetches this page from the deployed Viewer at
publish time, and skips the tile (logging why) if the hook is missing.

In snapshot mode the page also reorders itself for a different job. The
live page answers "what is the latest?"; the tile answers "what exactly was
said, and on what?". So a provenance panel comes first: sealed time, the
advisory's URI and cid, and how many of its cited records are inside, each
with the cid its PDS reported when Synthesis read it. Reasoning and record
detail fold away, and the masthead shrinks, because a tile is often shown
small inside something else.

Live and sealed views differ on purpose. The live page shows what the PDSes
hold now; the tile shows what Synthesis held when it published, fixed by
content hash. If they disagree, a record changed or vanished after the
advisory.

## Deploying (Cloudflare Workers, static assets)

Cloudflare's dashboard now funnels Git-connected deploys through **Workers &
Pages → Create → Import a repository**, which defaults to Wrangler-based
deployment rather than the older "Pages: build output directory" flow. This
repo's root `wrangler.toml` configures a static-assets-only Worker (no
code) pointing at `Viewer/` — that's what makes the default deploy command
(`npx wrangler deploy`) work here.

1. **Workers & Pages → Create → Import a repository**, pick this repo.
   Leave **Build command** blank, leave **Deploy command** as
   `npx wrangler deploy` — it picks up `wrangler.toml` automatically.
2. Click **Deploy**. First deploy gives you a `*.workers.dev` URL — check
   that the prompt view loads before wiring up the real domain.
3. **Custom domain**: in the deployed project → **Settings → Domains &
   Routes → Add → Custom domain** → `viewer.watershed-agent.dev`. Since
   `watershed-agent.dev` is already on Cloudflare (registered via Cloudflare
   Registrar — see `ATProto/pds/README.md`), this just adds a DNS record in
   the same dashboard — no separate tunnel needed, unlike the PDS which
   needs `cloudflared` to reach the Pi.
4. Every push to `main` that touches `Viewer/` or `wrangler.toml`
   redeploys automatically.

## Local testing

```bash
cd Viewer && python3 -m http.server 8080
# open http://localhost:8080/?uri=at://did:plc:.../net.cpricedomain.temp.monitor.observation/...
```

## Known limitations

- Domain-record matching is time-window based, not an exact reference —
  see "How it's linked" above.
- If a PDS doesn't serve CORS headers on its XRPC endpoints, the fetch
  will fail silently in-browser. The official `bluesky-social/pds` and
  `bsky.social` both do; worth checking if a future node runs something
  else.
- `Viewer/publishers.json` needs manual updates — see above.

## Map basemap

The "Where the node is looking" map draws over `basemap.jpg`, a fixed
OpenStreetMap image built once by `tools/build_basemap.py` (Web Mercator,
zoom 9, 55 mi around the node). A tile cannot fetch map tiles, so the image
ships beside this page and `Synthesis/snapshot_tile.py` copies it into each
tile when the deployed Viewer has it. If it is missing, the page removes the
image and its credit and the drawing stands on its own.

The projection constants in `tools/build_basemap.py` and in `index.html`
(`MAP_HOME`, `MAP_RADIUS_MI`, `MAP_ZOOM`) must match, or the drawing will not
sit on the map. Rebuild the image only when they change. Wherever it is
shown, it must carry "© OpenStreetMap contributors" (the page does this).
