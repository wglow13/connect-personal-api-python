"""Track which trails in Wissahickon Valley Park you have walked, hiked or run, and show it on a map.

What it does
------------
1. Gets the park's trail network from OpenStreetMap the first time it runs, and saves it
   (~/garmin-data/wissahickon/osm_trails.json). Later runs reuse the saved copy.
2. Reads your converted activities from ~/garmin-data/fit-csv (made by convert_fit_files.py)
   and keeps only runs, walks and hikes. Bike rides and other activities are ignored.
3. Cuts every trail into 5-meter pieces and marks a piece done when one of your GPS tracks
   passed within 15 meters of it. Two clean-up rules handle GPS wobble:
     - a short undone gap (up to 30 m) between two done stretches counts as done;
     - a short done stretch (under 40 m) counts as not done, so crossing a trail or
       touching a junction doesn't tick it off.
4. Writes, in ~/garmin-data/wissahickon:
     wissahickon_progress.html   a map to open in your browser: done trails in green,
                                 remaining ones in red, and a table of every trail
     trail_progress.csv          the same table as a spreadsheet

Examples
--------
    python examples/wissahickon_trail_progress.py
    open ~/garmin-data/wissahickon/wissahickon_progress.html

    python examples/wissahickon_trail_progress.py --match-distance 10   # stricter matching
    python examples/wissahickon_trail_progress.py --refresh-trails      # get the latest trail map

Your GPS data never leaves your computer. The map's background imagery and the Leaflet
map library are loaded from the internet when you open the page.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

# Activity types (the FIT "sport" field) that count.
INCLUDED_SPORTS = {"running", "walking", "hiking"}

# The park is found by searching this area (northwest Philadelphia) for the largest
# park, nature reserve or protected area whose name contains PARK_SEARCH_WORD.
PARK_SEARCH_WORD = "Wissahickon"
PARK_SEARCH_BOX = "39.98,-75.30,40.14,-75.10"  # south, west, north, east
# Used only if no such park is found: a box around the park, with a warning.
FALLBACK_BOX = "40.020,-75.255,40.095,-75.185"
OVERPASS_SERVERS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]

PIECE_METERS = 5          # trails are cut into pieces about this long
GAP_BREAK_METERS = 60     # GPS points further apart than this are not joined into a line
FILL_GAP_METERS = 30      # undone gaps up to this long, between done stretches, count as done
MIN_RUN_METERS = 40       # done stretches shorter than this don't count (crossings, junctions)
METERS_PER_MILE = 1609.344

# Path types that count as trails, and tags that rule a path out.
TRAIL_HIGHWAYS = {"path", "footway", "track", "bridleway", "steps", "cycleway"}
EXCLUDED_FOOTWAY = {"sidewalk", "crossing", "access_aisle"}
EXCLUDED_ACCESS = {"private", "no"}


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Trail data from OpenStreetMap
# ---------------------------------------------------------------------------


def run_overpass(query: str) -> dict:
    """Send one query to OpenStreetMap's Overpass service, trying a second server if needed."""
    import requests  # installed with garmin_personal_api

    last_error = None
    for server in OVERPASS_SERVERS:
        try:
            response = requests.post(
                server,
                data={"data": query},
                headers={"User-Agent": "personal-trail-progress-script"},
                timeout=180,
            )
            if response.ok:
                return response.json()
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        except (requests.RequestException, ValueError) as error:
            last_error = str(error)
        log(f"  {server} didn't work ({last_error}); trying the next server.")
    raise SystemExit(f"Could not reach OpenStreetMap: {last_error}")


def box_area(element: dict) -> float:
    b = element.get("bounds") or {}
    try:
        return (b["maxlat"] - b["minlat"]) * (b["maxlon"] - b["minlon"])
    except KeyError:
        return 0.0


def find_park(park_override: str | None) -> tuple[str, int, str] | None:
    """Return (type, id, name) of the park, or None if nothing suitable was found."""
    if park_override:
        kind, _, number = park_override.partition("/")
        if kind not in ("way", "relation") or not number.isdigit():
            raise SystemExit("--park must look like relation/12345 or way/12345.")
        return kind, int(number), park_override
    word = PARK_SEARCH_WORD
    log(f"Looking up the park in OpenStreetMap (anything named '{word}') ...")
    data = run_overpass(f"""
[out:json][timeout:60][bbox:{PARK_SEARCH_BOX}];
(
  way["name"~"{word}",i]["leisure"~"^(park|nature_reserve)$"];
  relation["name"~"{word}",i]["leisure"~"^(park|nature_reserve)$"];
  way["name"~"{word}",i]["boundary"~"^(protected_area|national_park)$"];
  relation["name"~"{word}",i]["boundary"~"^(protected_area|national_park)$"];
);
out tags bb;
""")
    candidates = sorted(data.get("elements", []), key=box_area, reverse=True)
    for c in candidates[:5]:
        tags = c.get("tags", {})
        kind_tag = tags.get("leisure") or tags.get("boundary")
        log(f"  found: {tags.get('name')} ({kind_tag}, {c['type']}/{c['id']})")
    if not candidates:
        return None
    best = candidates[0]
    return best["type"], best["id"], best.get("tags", {}).get("name", "")


def read_boundary(path: Path) -> list[tuple[float, float]]:
    """Read a boundary from a CSV with Latitude and Longitude columns (e.g. an exported AllTrails route)."""
    with path.open(newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        columns = {name.strip().lower(): name for name in reader.fieldnames or []}
        lat_col = columns.get("latitude") or columns.get("lat")
        lon_col = columns.get("longitude") or columns.get("lon") or columns.get("lng")
        if not lat_col or not lon_col:
            raise SystemExit(f"{path} needs Latitude and Longitude columns.")
        points = []
        for row in reader:
            try:
                points.append((float(row[lat_col]), float(row[lon_col])))
            except (TypeError, ValueError):
                continue
    if len(points) < 3:
        raise SystemExit(f"{path} has too few points to outline an area.")
    # Drop points closer than 15 m to the previous one; it keeps the request to OpenStreetMap small.
    projector = Projector(points[0][0], points[0][1])
    kept = [points[0]]
    for p in points[1:]:
        if math.dist(projector.xy(*p), projector.xy(*kept[-1])) >= 15:
            kept.append(p)
    if kept[0] != kept[-1]:
        kept.append(kept[0])
    return kept


def boundary_key(boundary: list[tuple[float, float]] | None) -> str | None:
    """A short fingerprint of the boundary, so a changed boundary triggers a new download."""
    if not boundary:
        return None
    import hashlib

    return hashlib.sha256(json.dumps(boundary).encode()).hexdigest()[:16]


def inside(point, polygon) -> bool:
    """True if an (x, y) point is inside a polygon given as a list of (x, y) points."""
    x, y = point
    result = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1]):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            result = not result
    return result


def fetch_trails(park_override: str | None, boundary: list[tuple[float, float]] | None = None) -> dict:
    """Get the park outline, every path inside it, and any named trail routes those paths belong to."""
    routes = 'rel(bw.trails)["route"~"^(hiking|foot|walking|running)$"];\nout body;'
    if boundary:
        log(f"Getting every path inside your boundary ({len(boundary)} points) from OpenStreetMap ...")
        poly = " ".join(f"{lat:.6f} {lon:.6f}" for lat, lon in boundary)
        data = run_overpass(f"""
[out:json][timeout:180];
way["highway"](poly:"{poly}")->.trails;
.trails out tags geom;
{routes}
""")
        data["park"] = None
        data["boundary_key"] = boundary_key(boundary)
        return data
    park = find_park(park_override)
    if park:
        kind, number, name = park
        log(f"Using {name} ({kind}/{number}). Getting its trails ...")
        data = run_overpass(f"""
[out:json][timeout:120];
{kind}({number})->.parkobj;
.parkobj map_to_area->.park;
way["highway"](area.park)->.trails;
.parkobj out geom;
.trails out tags geom;
{routes}
""")
        data["park"] = {"type": kind, "id": number, "name": name}
    else:
        log("No park named Wissahickon was found; using a box around the park instead.")
        log("  Paths just outside the park (in nearby yards, schools, etc.) may be included.")
        data = run_overpass(f"""
[out:json][timeout:120];
way["highway"]({FALLBACK_BOX})->.trails;
.trails out tags geom;
{routes}
""")
        data["park"] = None
    return data


def load_osm(cache_file: Path, refresh: bool, park_override: str | None,
             boundary: list[tuple[float, float]] | None = None) -> dict:
    if cache_file.exists() and not refresh:
        data = json.loads(cache_file.read_text(encoding="utf-8"))
        if data.get("elements") and data.get("boundary_key") == boundary_key(boundary):
            return data
    data = fetch_trails(park_override, boundary)
    if not data.get("elements"):
        raise SystemExit("OpenStreetMap returned no paths. Nothing was saved; please tell Claude.")
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(json.dumps(data), encoding="utf-8")
    log(f"Saved the trail map to {cache_file}")
    return data


def is_trail(tags: dict, include_informal: bool) -> bool:
    if tags.get("highway") not in TRAIL_HIGHWAYS and tags.get("name") != "Forbidden Drive":
        return False
    if tags.get("footway") in EXCLUDED_FOOTWAY or tags.get("area") == "yes":
        return False
    if tags.get("access") in EXCLUDED_ACCESS or tags.get("foot") in EXCLUDED_ACCESS:
        return False
    if not include_informal and tags.get("informal") == "yes":
        return False
    return True


def parse_osm(data: dict, include_informal: bool):
    """Return (park outline lines, trail ways, {way id: [trail route names]})."""
    outline: list[list[tuple[float, float]]] = []
    ways: list[dict] = []
    routes: dict[int, list[str]] = defaultdict(list)
    park = data.get("park") or {}
    for element in data.get("elements", []):
        tags = element.get("tags", {})
        kind = element.get("type")
        if kind == park.get("type") and element.get("id") == park.get("id"):
            if kind == "way" and element.get("geometry"):
                outline.append([(p["lat"], p["lon"]) for p in element["geometry"]])
            for member in element.get("members", []):
                if member.get("type") == "way" and member.get("geometry"):
                    outline.append([(p["lat"], p["lon"]) for p in member["geometry"] if p])
        elif kind == "way" and element.get("geometry"):
            if is_trail(tags, include_informal):
                ways.append({
                    "id": element["id"],
                    "name": tags.get("name") or "",
                    "coords": [(p["lat"], p["lon"]) for p in element["geometry"]],
                })
        elif kind == "relation" and tags.get("route"):
            name = tags.get("name") or tags.get("ref") or f"Route {element['id']}"
            for member in element.get("members", []):
                if member.get("type") == "way":
                    routes[member["ref"]].append(name)
    return outline, ways, routes


UNNAMED_CONNECTING = "Unnamed paths - Connecting"
UNNAMED_NOT_CONNECTING = "Unnamed paths - Not Connecting"


def is_named(way: dict, routes: dict[int, list[str]]) -> bool:
    return bool(routes.get(way["id"]) or way["name"])


def connected_unnamed_ids(ways: list[dict], routes: dict[int, list[str]]) -> set[int]:
    """IDs of unnamed paths that lead to a named trail, directly or through other unnamed paths.

    Paths that join in OpenStreetMap share an exact point, so connections are found by
    spreading outward from the named trails through shared points.
    """
    reached_points = {p for w in ways if is_named(w, routes) for p in w["coords"]}
    unnamed_by_point: dict[tuple[float, float], list[dict]] = defaultdict(list)
    for w in ways:
        if not is_named(w, routes):
            for p in w["coords"]:
                unnamed_by_point[p].append(w)
    connected: set[int] = set()
    to_visit = [w for p in reached_points for w in unnamed_by_point.get(p, ())]
    while to_visit:
        way = to_visit.pop()
        if way["id"] in connected:
            continue
        connected.add(way["id"])
        for p in way["coords"]:
            to_visit.extend(w for w in unnamed_by_point[p] if w["id"] not in connected)
    return connected


def trail_groups(way: dict, routes: dict[int, list[str]], connected_ids: set[int]) -> list[str]:
    """The names a way counts toward in the table: its trail routes, else its own name.

    Unnamed paths are split by whether they lead to a named trail (see connected_unnamed_ids).
    """
    if routes.get(way["id"]):
        return sorted(set(routes[way["id"]]))
    if way["name"]:
        return [way["name"]]
    if way["id"] in connected_ids:
        return [UNNAMED_CONNECTING]
    return [UNNAMED_NOT_CONNECTING]


# ---------------------------------------------------------------------------
# Geometry (flat x/y meters around the park, accurate enough at this scale)
# ---------------------------------------------------------------------------


class Projector:
    def __init__(self, lat0: float, lon0: float) -> None:
        self.lat0, self.lon0 = lat0, lon0
        self.kx = 111_320 * math.cos(math.radians(lat0))
        self.ky = 110_540

    def xy(self, lat: float, lon: float) -> tuple[float, float]:
        return ((lon - self.lon0) * self.kx, (lat - self.lat0) * self.ky)

    def latlon(self, x: float, y: float) -> tuple[float, float]:
        return (self.lat0 + y / self.ky, self.lon0 + x / self.kx)


def segment_distance(p, a, b) -> float:
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    length2 = dx * dx + dy * dy
    t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / length2))
    return math.hypot(p[0] - (ax + t * dx), p[1] - (ay + t * dy))


class TrackIndex:
    """A grid of GPS track segments, so 'is any track near this point?' is quick."""

    def __init__(self, distance: float) -> None:
        self.distance = distance
        self.cell = max(distance, 20.0)
        self.grid: dict[tuple[int, int], list] = defaultdict(list)

    def add(self, a, b) -> None:
        pad = self.distance
        x0, x1 = sorted((a[0], b[0]))
        y0, y1 = sorted((a[1], b[1]))
        for i in range(math.floor((x0 - pad) / self.cell), math.floor((x1 + pad) / self.cell) + 1):
            for j in range(math.floor((y0 - pad) / self.cell), math.floor((y1 + pad) / self.cell) + 1):
                self.grid[(i, j)].append((a, b))

    def near(self, p) -> bool:
        key = (math.floor(p[0] / self.cell), math.floor(p[1] / self.cell))
        return any(segment_distance(p, a, b) <= self.distance for a, b in self.grid.get(key, ()))


# ---------------------------------------------------------------------------
# Your activities
# ---------------------------------------------------------------------------


def load_activities(fit_csv_dir: Path, bounds, projector: Projector):
    """Return [(activity info, [track lines in x/y])] for runs, walks and hikes inside `bounds`."""
    lat_min, lat_max, lon_min, lon_max = bounds
    session_dir, record_dir = fit_csv_dir / "session", fit_csv_dir / "record"
    if not session_dir.exists():
        raise SystemExit(f"No converted activities in {fit_csv_dir}. Run convert_fit_files.py first.")
    activities = []
    for session_file in sorted(session_dir.glob("*.csv")):
        with session_file.open(newline="", encoding="utf-8") as handle:
            session = next(csv.DictReader(handle), None)
        if not session or session.get("sport") not in INCLUDED_SPORTS:
            continue
        record_file = record_dir / session_file.name
        if not record_file.exists():
            continue
        lines, current, last = [], [], None
        with record_file.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                try:
                    lat, lon = float(row["position_lat"]), float(row["position_long"])
                except (KeyError, TypeError, ValueError):
                    continue
                if not (lat_min <= lat <= lat_max and lon_min <= lon <= lon_max):
                    continue
                point = projector.xy(lat, lon)
                if last is not None and math.dist(point, last) > GAP_BREAK_METERS:
                    if len(current) > 1:
                        lines.append(current)
                    current = []
                current.append(point)
                last = point
        if len(current) > 1:
            lines.append(current)
        if lines:
            activities.append(({
                "id": session.get("activity_id", session_file.stem),
                "date": (session.get("start_time") or "")[:10],
                "sport": session.get("sport"),
            }, lines))
    return activities


# ---------------------------------------------------------------------------
# Matching tracks to trails
# ---------------------------------------------------------------------------


def cut_into_pieces(xy_coords):
    """Split a line into pieces of about PIECE_METERS: [(start, end, length, middle)]."""
    pieces = []
    for a, b in zip(xy_coords, xy_coords[1:]):
        length = math.dist(a, b)
        count = max(1, math.ceil(length / PIECE_METERS))
        for k in range(count):
            s = (a[0] + (b[0] - a[0]) * k / count, a[1] + (b[1] - a[1]) * k / count)
            e = (a[0] + (b[0] - a[0]) * (k + 1) / count, a[1] + (b[1] - a[1]) * (k + 1) / count)
            pieces.append((s, e, length / count, ((s[0] + e[0]) / 2, (s[1] + e[1]) / 2)))
    return pieces


def runs_of(done: list[bool], lengths: list[float]):
    """Group consecutive equal values: [(value, first index, last index, total length)]."""
    result = []
    for i, value in enumerate(done):
        if result and result[-1][0] == value:
            v, first, _, total = result[-1]
            result[-1] = (v, first, i, total + lengths[i])
        else:
            result.append((value, i, i, lengths[i]))
    return result


def clean_up(done: list[bool], lengths: list[float]) -> list[bool]:
    done = list(done)
    runs = runs_of(done, lengths)
    for n, (value, first, last, total) in enumerate(runs):
        if not value and 0 < n < len(runs) - 1 and total <= FILL_GAP_METERS:
            done[first:last + 1] = [True] * (last - first + 1)
    way_length = sum(lengths)
    for value, first, last, total in runs_of(done, lengths):
        if value and total < MIN_RUN_METERS and total < way_length - 0.01:
            done[first:last + 1] = [False] * (last - first + 1)
    return done


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def miles(meters: float) -> float:
    return meters / METERS_PER_MILE


def write_table(path: Path, groups: list[dict]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["trail", "total_miles", "done_miles", "remaining_miles", "percent_done"])
        for g in groups:
            writer.writerow([
                g["name"], f"{miles(g['total']):.2f}", f"{miles(g['done']):.2f}",
                f"{miles(g['total'] - g['done']):.2f}",
                f"{100 * g['done'] / g['total']:.0f}" if g["total"] else "0",
            ])


def write_map(path: Path, payload: dict) -> None:
    data = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    path.write_text(HTML_TEMPLATE.replace("__DATA__", data), encoding="utf-8")


# ---------------------------------------------------------------------------
# The main program
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--fit-csv-dir", type=Path, default=Path("~/garmin-data/fit-csv"),
                        help="Converted activities (default: ~/garmin-data/fit-csv).")
    parser.add_argument("--out-dir", type=Path, default=Path("~/garmin-data/wissahickon"),
                        help="Where the map, table and saved trail data go (default: ~/garmin-data/wissahickon).")
    parser.add_argument("--match-distance", type=float, default=15.0,
                        help="Meters a track may be from a trail and still count (default: 15).")
    parser.add_argument("--refresh-trails", action="store_true",
                        help="Download the trail map from OpenStreetMap again.")
    parser.add_argument("--include-informal", action="store_true",
                        help="Also count paths OpenStreetMap marks as informal (unofficial) trails.")
    parser.add_argument("--park", metavar="relation/ID",
                        help="Use this exact OpenStreetMap object as the park, e.g. relation/12345 "
                             "(default: find it automatically). Use with --refresh-trails.")
    parser.add_argument("--boundary", type=Path,
                        help="CSV of Latitude/Longitude points outlining the area to count "
                             "(default: boundary.csv in the output folder, if it exists).")
    args = parser.parse_args()

    out_dir = args.out_dir.expanduser()
    boundary_file = args.boundary.expanduser() if args.boundary else out_dir / "boundary.csv"
    boundary = None
    if args.boundary or boundary_file.exists():
        boundary = read_boundary(boundary_file)
        log(f"Using the boundary in {boundary_file}")
    osm = load_osm(out_dir / "osm_trails.json", args.refresh_trails, args.park, boundary)
    outline, ways, routes = parse_osm(osm, args.include_informal)
    if boundary:
        outline = [boundary]
    if not ways:
        log("OpenStreetMap returned paths, but none of them count as trails. Please tell Claude.")
        return 1

    all_points = [p for w in ways for p in w["coords"]] + (boundary or [])
    lat_min = min(p[0] for p in all_points) - 0.002
    lat_max = max(p[0] for p in all_points) + 0.002
    lon_min = min(p[1] for p in all_points) - 0.002
    lon_max = max(p[1] for p in all_points) + 0.002
    projector = Projector((lat_min + lat_max) / 2, (lon_min + lon_max) / 2)
    boundary_xy = [projector.xy(*p) for p in boundary] if boundary else None

    activities = load_activities(args.fit_csv_dir.expanduser(), (lat_min, lat_max, lon_min, lon_max), projector)
    log(f"{len(ways)} trail sections; {len(activities)} runs, walks and hikes near the park.")

    index = TrackIndex(args.match_distance)
    for _, lines in activities:
        for line in lines:
            for a, b in zip(line, line[1:]):
                index.add(a, b)

    group_totals: dict[str, dict] = {}
    map_lines = []
    total = done_total = 0.0
    chunks = []
    for way in ways:
        pieces = cut_into_pieces([projector.xy(*c) for c in way["coords"]])
        if boundary_xy is None:
            chunks.append((way, pieces))
            continue
        # Keep only the parts of the path inside the boundary, as separate stretches.
        current = []
        for piece in pieces:
            if inside(piece[3], boundary_xy):
                current.append(piece)
            elif current:
                chunks.append((way, current))
                current = []
        if current:
            chunks.append((way, current))

    connected_ids = connected_unnamed_ids(ways, routes)
    for way, pieces in chunks:
        if not pieces:
            continue
        lengths = [p[2] for p in pieces]
        done = clean_up([index.near(p[3]) for p in pieces], lengths)
        way_length, way_done = sum(lengths), sum(l for l, d in zip(lengths, done) if d)
        total += way_length
        done_total += way_done
        names = trail_groups(way, routes, connected_ids)
        for name in names:
            g = group_totals.setdefault(name, {"name": name, "total": 0.0, "done": 0.0})
            g["total"] += way_length
            g["done"] += way_done
        for value, first, last, _ in runs_of(done, lengths):
            coords = [pieces[first][0]] + [pieces[i][1] for i in range(first, last + 1)]
            map_lines.append({
                "d": 1 if value else 0,
                "g": names,
                "c": [[round(v, 6) for v in projector.latlon(*xy)] for xy in coords],
            })

    # Named trails first (longest first), then the two unnamed groups at the bottom.
    unnamed_order = {UNNAMED_CONNECTING: 1, UNNAMED_NOT_CONNECTING: 2}
    groups = sorted(group_totals.values(), key=lambda g: (unnamed_order.get(g["name"], 0), -g["total"]))
    out_dir.mkdir(parents=True, exist_ok=True)
    write_table(out_dir / "trail_progress.csv", groups)

    tracks = []
    for info, lines in activities:
        for line in lines:
            tracks.append({
                "a": f"{info['date']} {info['sport']}",
                "c": [[round(v, 6) for v in projector.latlon(*xy)] for xy in line[::3] + [line[-1]]],
            })
    write_map(out_dir / "wissahickon_progress.html", {
        "outline": [[[round(a, 6), round(b, 6)] for a, b in line] for line in outline],
        "lines": map_lines,
        "groups": [{"name": g["name"], "total": round(g["total"]), "done": round(g["done"])} for g in groups],
        "tracks": tracks,
        "activities": [{"date": i["date"], "sport": i["sport"]} for i, _ in activities],
        "total": round(total),
        "done": round(done_total),
        "matchDistance": args.match_distance,
        "generated": datetime.now().strftime("%B %d, %Y at %I:%M %p").replace(" 0", " "),
    })

    percent = 100 * done_total / total if total else 0
    log(f"Done: {miles(done_total):.1f} of {miles(total):.1f} trail miles ({percent:.0f}%).")
    log(f"Map:   {out_dir / 'wissahickon_progress.html'}")
    log(f"Table: {out_dir / 'trail_progress.csv'}")
    return 0


HTML_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Wissahickon trail progress</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css">
<style>
  :root { --bg:#fbfaf7; --panel:#ffffff; --text:#1f2420; --muted:#66706a; --line:#e3e1da;
          --done:#1f8a4c; --todo:#d2463b; --track:#3d6fd1; --bar:#e9e7e0;
          --sel-done:#1d5fd6; --sel-todo:#f28c18; }
  @media (prefers-color-scheme: dark) {
    :root { --bg:#151816; --panel:#1d211f; --text:#e8ebe8; --muted:#9aa39d; --line:#2e3430;
            --done:#3fbf73; --todo:#f06a5e; --track:#7aa2f7; --bar:#2c322e;
            --sel-done:#5b9bff; --sel-todo:#ffa63d; }
  }
  .legend.selected { display:none; margin-top:0; }
  .legend.selected.on { display:flex; }
  * { box-sizing:border-box; }
  html, body { margin:0; height:100%; background:var(--bg); color:var(--text);
               font:15px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
  .wrap { display:flex; height:100%; }
  #map { flex:1; min-height:60vh; }
  aside { width:380px; overflow:auto; background:var(--panel); border-left:1px solid var(--line); padding:20px; }
  h1 { font-size:19px; margin:0 0 2px; font-weight:600; }
  .sub { color:var(--muted); font-size:13px; margin-bottom:16px; }
  .big { font-size:34px; font-weight:600; letter-spacing:-0.5px; }
  .bar { height:10px; background:var(--bar); border-radius:5px; overflow:hidden; margin:8px 0 4px; }
  .bar > div { height:100%; background:var(--done); }
  .stat { color:var(--muted); font-size:13px; }
  .legend { display:flex; gap:14px; flex-wrap:wrap; margin:16px 0 8px; font-size:13px; color:var(--muted); align-items:center; }
  .sw { display:inline-block; width:18px; height:4px; border-radius:2px; vertical-align:middle; margin-right:5px; }
  label.toggle { cursor:pointer; }
  table { width:100%; border-collapse:collapse; font-size:13.5px; margin-top:8px; }
  th { text-align:left; color:var(--muted); font-weight:500; border-bottom:1px solid var(--line); padding:6px 4px; }
  th.n, td.n { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
  td { border-bottom:1px solid var(--line); padding:7px 4px; vertical-align:middle; }
  tr.row { cursor:pointer; }
  tr.row:hover td, tr.row.active td { background:color-mix(in srgb, var(--done) 10%, transparent); }
  .mini { height:5px; background:var(--bar); border-radius:3px; overflow:hidden; margin-top:4px; }
  .mini > div { height:100%; background:var(--done); }
  .foot { color:var(--muted); font-size:12px; margin-top:16px; }
  @media (max-width: 760px) {
    .wrap { flex-direction:column; height:auto; }
    #map { height:60vh; flex:none; }
    aside { width:auto; border-left:none; border-top:1px solid var(--line); padding:16px; }
  }
</style>
</head>
<body>
<div class="wrap">
  <div id="map" role="region" aria-label="Map of trails"></div>
  <aside>
    <h1>Wissahickon trail progress</h1>
    <div class="sub" id="sub"></div>
    <div class="big" id="pct"></div>
    <div class="bar"><div id="barfill"></div></div>
    <div class="stat" id="miles"></div>
    <div class="legend">
      <span><span class="sw" style="background:var(--done)"></span>Done</span>
      <span><span class="sw" style="background:var(--todo)"></span>Not yet</span>
      <label class="toggle"><input type="checkbox" id="showTracks"> Show my GPS tracks</label>
    </div>
    <div class="legend selected" id="selLegend">
      <span id="selName"></span>
      <span><span class="sw" style="background:var(--sel-done)"></span>Done</span>
      <span><span class="sw" style="background:var(--sel-todo)"></span>Not yet</span>
    </div>
    <table>
      <thead><tr><th>Trail</th><th class="n">Done</th><th class="n">Left</th></tr></thead>
      <tbody id="rows"></tbody>
    </table>
    <div class="foot" id="foot"></div>
  </aside>
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"></script>
<script>
const DATA = __DATA__;
const MI = 1609.344;
const css = getComputedStyle(document.documentElement);
const color = (name) => css.getPropertyValue(name).trim();
const fmt = (m) => (m / MI).toFixed(m / MI < 10 ? 2 : 1);
const pct = (d, t) => t ? Math.round(100 * d / t) : 0;

document.getElementById("sub").textContent =
  `${DATA.activities.length} runs, walks and hikes counted · updated ${DATA.generated}`;
document.getElementById("pct").textContent = `${pct(DATA.done, DATA.total)}% done`;
document.getElementById("barfill").style.width = `${pct(DATA.done, DATA.total)}%`;
document.getElementById("miles").textContent =
  `${fmt(DATA.done)} of ${fmt(DATA.total)} trail miles · ${fmt(DATA.total - DATA.done)} miles to go`;
document.getElementById("foot").innerHTML =
  `A trail piece counts as done when one of your tracks passed within ${DATA.matchDistance} m of it. ` +
  `Trail data © <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors.`;

const map = L.map("map", { preferCanvas: true });
// OpenStreetMap's own tile server blocks pages opened from a file, so these
// background maps come from services that allow it.
const esri = "https://server.arcgisonline.com/ArcGIS/rest/services/";
const base = {
  "Street map": L.tileLayer("https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png", {
    maxZoom: 20, subdomains: "abcd",
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>' }),
  "Topographic": L.tileLayer(esri + "World_Topo_Map/MapServer/tile/{z}/{y}/{x}", {
    maxZoom: 19, attribution: "Tiles &copy; Esri and contributors" }),
  "Satellite": L.tileLayer(esri + "World_Imagery/MapServer/tile/{z}/{y}/{x}", {
    maxZoom: 19, attribution: "Imagery &copy; Esri, Maxar, Earthstar Geographics" }),
};
base["Street map"].addTo(map);
L.control.layers(base, null, { collapsed: true }).addTo(map);

L.polyline(DATA.outline, { color: color("--muted"), weight: 1.5, dashArray: "4 6", interactive: false }).addTo(map);

const tracks = L.layerGroup(DATA.tracks.map(t =>
  L.polyline(t.c, { color: color("--track"), weight: 2, opacity: 0.55 }).bindTooltip(t.a, { sticky: true })));
document.getElementById("showTracks").addEventListener("change", (e) =>
  e.target.checked ? tracks.addTo(map) : map.removeLayer(tracks));

const groupInfo = Object.fromEntries(DATA.groups.map(g => [g.name, g]));
const byGroup = {};
const todoLayer = L.layerGroup().addTo(map), doneLayer = L.layerGroup().addTo(map);
for (const line of DATA.lines) {
  const label = line.g.map(n => `${n}: ${pct(groupInfo[n].done, groupInfo[n].total)}% done`).join("<br>");
  const layer = L.polyline(line.c, { color: color(line.d ? "--done" : "--todo"), weight: 4, opacity: 0.9 })
    .bindTooltip(label, { sticky: true });
  layer.addTo(line.d ? doneLayer : todoLayer);
  layer.done = !!line.d;
  for (const n of line.g) (byGroup[n] = byGroup[n] || []).push(layer);
}
const normalStyle = (l) => ({ weight: 4, color: color(l.done ? "--done" : "--todo") });
const selectedStyle = (l) => ({ weight: 8, color: color(l.done ? "--sel-done" : "--sel-todo") });
const all = DATA.lines.map(l => l.c).flat();
map.fitBounds(all.length ? all : [[40.03, -75.23], [40.09, -75.19]], { padding: [20, 20] });

let active = null;
function highlight(name, row) {
  const legend = document.getElementById("selLegend");
  if (active) { active.layers.forEach(l => l.setStyle(normalStyle(l))); active.row.classList.remove("active"); }
  if (active && active.name === name) { active = null; legend.classList.remove("on"); return; }
  const layers = byGroup[name] || [];
  layers.forEach(l => { l.setStyle(selectedStyle(l)); l.bringToFront(); });
  row.classList.add("active");
  document.getElementById("selName").textContent = `${name}:`;
  legend.classList.add("on");
  active = { name, layers, row };
  if (layers.length) map.fitBounds(L.featureGroup(layers).getBounds(), { padding: [40, 40], maxZoom: 17 });
}
const rows = document.getElementById("rows");
for (const g of DATA.groups) {
  const tr = document.createElement("tr");
  tr.className = "row";
  const name = document.createElement("td");
  name.textContent = g.name;
  const mini = document.createElement("div");
  mini.className = "mini";
  mini.innerHTML = `<div style="width:${pct(g.done, g.total)}%"></div>`;
  name.appendChild(mini);
  const done = document.createElement("td");
  done.className = "n";
  done.textContent = `${pct(g.done, g.total)}%`;
  const left = document.createElement("td");
  left.className = "n";
  left.textContent = `${fmt(g.total - g.done)} mi`;
  tr.append(name, done, left);
  tr.addEventListener("click", () => highlight(g.name, tr));
  rows.appendChild(tr);
}
</script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
