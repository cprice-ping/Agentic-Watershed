"""
Build the Viewer's OpenStreetMap basemap — run once, commit the output
---------------------------------------------------------------------
Writes Viewer/basemap.jpg: the OSM standard map, Web Mercator at zoom 9,
cropped to MAP_RADIUS_MI around the node's home point. The Viewer draws its
map on top of it, and Synthesis/snapshot_tile.py copies it into every tile.

Why one fixed image rather than live tiles. A Web Tile cannot reach the
network, so it cannot load map tiles at all, and the map's extent never
changes, so one image serves every advisory. It also suits OSM's tile usage
policy (https://operations.osmfoundation.org/policies/tiles/) far better
than live tiles would: about sixteen tiles fetched once, with an
identifying User-Agent and a pause between requests, instead of requests
from every reader on every page view.

Licence. OpenStreetMap data is ODbL and the standard-style tiles are
CC BY-SA 2.0: attribution is required wherever the image is shown (the
Viewer prints "© OpenStreetMap contributors" under the map), and the image
itself, and anything derived from it, stays CC BY-SA. That covers the
image only. It is not software, so it does not touch PurpleAir's
copyleft-software condition (CONTEXT.md).

The projection constants below must match Viewer/index.html (MAP_HOME,
MAP_RADIUS_MI, MAP_ZOOM). If they differ, the drawing will not sit on the
map.

Usage, from the repo root (needs Pillow, and network access to
tile.openstreetmap.org):

    pip install pillow
    python Viewer/tools/build_basemap.py

Then commit Viewer/basemap.jpg and Viewer/basemap.txt. Until they exist the
map draws without a basemap, so nothing breaks in the meantime.
"""

import io
import math
import sys
import time
import urllib.request
from datetime import date
from pathlib import Path

from PIL import Image

HOME_LAT, HOME_LON = 38.2975, -122.2869     # node_config.json fire.home_*
MAP_RADIUS_MI = 55
MAP_ZOOM = 9
TILE = 256
URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
USER_AGENT = ("Agentic-Watershed basemap builder (one-time static basemap; "
              "https://github.com/cprice-ping/Agentic-Watershed)")
OUT = Path(__file__).resolve().parent.parent / "basemap.jpg"
NOTE = OUT.with_name("basemap.txt")


def merc_px(lat: float, lon: float) -> tuple[float, float]:
    n = TILE * 2 ** MAP_ZOOM
    phi = math.radians(lat)
    return ((lon + 180) / 360 * n,
            (1 - math.log(math.tan(phi) + 1 / math.cos(phi)) / math.pi) / 2 * n)


def crop_box() -> tuple[int, int, int]:
    """Same arithmetic as MAP_CROP in Viewer/index.html."""
    hx, hy = merc_px(HOME_LAT, HOME_LON)
    mpp = 156543.03392 * math.cos(math.radians(HOME_LAT)) / 2 ** MAP_ZOOM
    r = MAP_RADIUS_MI * 1609.344 / mpp
    return math.floor(hx - r), math.floor(hy - r), math.ceil(2 * r)


def main() -> int:
    x0, y0, size = crop_box()
    tx0, ty0 = x0 // TILE, y0 // TILE
    tx1, ty1 = (x0 + size - 1) // TILE, (y0 + size - 1) // TILE
    count = (tx1 - tx0 + 1) * (ty1 - ty0 + 1)
    print(f"zoom {MAP_ZOOM}, {count} tiles, crop {size}x{size} px")

    canvas = Image.new("RGB", ((tx1 - tx0 + 1) * TILE, (ty1 - ty0 + 1) * TILE))
    for ty in range(ty0, ty1 + 1):
        for tx in range(tx0, tx1 + 1):
            req = urllib.request.Request(URL.format(z=MAP_ZOOM, x=tx, y=ty),
                                         headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=30) as resp:
                tile = Image.open(io.BytesIO(resp.read())).convert("RGB")
            canvas.paste(tile, ((tx - tx0) * TILE, (ty - ty0) * TILE))
            time.sleep(1.0)              # be a polite one-off client
    left, top = x0 - tx0 * TILE, y0 - ty0 * TILE
    canvas.crop((left, top, left + size, top + size)).save(
        OUT, "JPEG", quality=82, optimize=True, progressive=True)
    NOTE.write_text(
        "basemap.jpg: OpenStreetMap standard style, zoom "
        f"{MAP_ZOOM}, {MAP_RADIUS_MI} mi around {HOME_LAT}, {HOME_LON}, "
        f"built {date.today().isoformat()} by Viewer/tools/build_basemap.py.\n"
        "© OpenStreetMap contributors. Data: ODbL "
        "(https://www.openstreetmap.org/copyright). Image: CC BY-SA 2.0 "
        "(https://creativecommons.org/licenses/by-sa/2.0/).\n")
    print(f"wrote {OUT} ({OUT.stat().st_size // 1024} KB) and {NOTE.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

