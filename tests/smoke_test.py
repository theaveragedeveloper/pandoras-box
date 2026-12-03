#!/usr/bin/env python3
"""Smoke test for the Search Hub. Run from the search-hub folder:

    python3 tests/smoke_test.py

Starts the hub on an ephemeral localhost port with a throwaway config
that points at the fixtures, then checks:
  - the UI page loads and contains the design-preview elements
  - /api/search?q=tourniquet returns groups from all five sources
  - /api/search?q=braintree returns Place results from the gazetteer
  - /api/status reports per-source availability
  - POST /api/sources adds a source (and the throwaway config is used,
    so the real config.json is untouched)
  - hardening (round 4): --no-demo actually disables sample data,
    duplicate sources are refused, a plug-in whose status() fails
    cannot kill a search, and the Recoll/maps/myfiles/Kiwix parsers
    tolerate bad input
  - reliability (round 9): safe-mode startup (corrupt/missing config
    starts from defaults with a backup + last-known-good restore),
    fault injection (garbage/slow/missing backends, a raising plug-in,
    two backends down at once), parallel fan-out with a 30 s search
    deadline, the 4-concurrent-search limit (5th gets 503), port
    fallback + hub.port, mtime reload of the frequencies/gazetteer
    files, the kiwix 5 MB page cap, tiles served in 8 MiB chunks, a
    FIFO that must not block My Files, logging that never raises,
    and parse checks on every .ps1 script
  - audit fixes (2026-11-21, section 38): maps shared-filter mutants,
    corrupt inventory/pins DBs answering 503, pins duplicate-id and
    missing-key 400s, the replace shrink guard, pins merge, the
    frequencies tokeniser, geocode ZIP/state handling, the XSS
    escapes, the map-config endpoint, the PDF-twin citation, and
    fresh-clone completeness (pins_db + staging manifest + shipped files)

Exit code 0 = all checks passed.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hub import Hub, make_handler  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402
from sqlite3 import OperationalError  # noqa: E402
from plugins import kiwix as kiwix_plugin  # noqa: E402
from plugins import frequencies as freq_plugin  # noqa: E402
from plugins import maps as maps_plugin  # noqa: E402
from plugins import myfiles as myfiles_plugin  # noqa: E402
from plugins import recoll as recoll_plugin  # noqa: E402
from plugins.base import PluginBase  # noqa: E402
from sqlite_files import open_readonly, rebuild_index  # noqa: E402

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAILURES = []


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f" — {extra}" if extra and not cond else ""))
    if not cond:
        FAILURES.append(name)

# node is installed on the dev VM but NOT on the laptop, so the
# node-based JS checks (sections 50-51) skip there instead of
# crashing the whole suite (FileNotFoundError) or failing as
# environment noise. _NODE_OK is False when node is missing.
_NODE_OK = True


def run_node(script):
    """Run a JS snippet under node; return the parsed JSON dict, or
    None when node is not installed."""
    global _NODE_OK
    try:
        r = subprocess.run(["node", "-e", script],
                           capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        _NODE_OK = False
        return None
    if r.returncode == 0 and r.stdout.strip():
        try:
            return json.loads(r.stdout)
        except ValueError:
            pass
    return {}


def check_node(name, cond, extra=""):
    """A check that needs node: skipped (not failed) when node is
    not installed on this machine."""
    if not _NODE_OK:
        print("SKIP " + name + " — node is not installed here")
        return
    check(name, cond, extra)


def get(server_url, path, timeout=10):
    with urllib.request.urlopen(server_url + path, timeout=timeout) as resp:
        return resp.status, resp.read()


def post(server_url, path, body):
    req = urllib.request.Request(
        server_url + path,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", "Origin": server_url},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        return resp.status, resp.read()


def check_hotspot(tmp):
    folder = os.path.join(tmp, "hotspot")
    os.mkdir(folder)
    manuals = os.path.join(folder, "FieldManuals")
    personal = os.path.join(folder, "MyFiles")
    os.mkdir(manuals)
    os.mkdir(personal)
    manual = os.path.join(manuals, "guide.txt")
    private = os.path.join(personal, "notes.txt")
    for path, body in ((manual, "shared reference"), (private, "private reference")):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
    nested = os.path.join(manuals, "Handbooks")
    os.mkdir(nested)
    with open(os.path.join(nested, "Field & safety #1.txt"), "w", encoding="utf-8") as fh:
        fh.write("nested reference")
    with open(os.path.join(manuals, "large.pdf"), "wb") as fh:
        fh.write(b"%PDF-")
        fh.seek(16 * 1024 * 1024)
        fh.write(b"%%EOF")
    gazetteer = os.path.join(folder, "places.json")
    with open(gazetteer, "w", encoding="utf-8") as fh:
        json.dump([
            {"name": "Sample public place", "public": True, "lat": 42, "lon": -72},
            {"name": "Sample private place", "lat": 43, "lon": -73},
        ], fh)
    config_file = os.path.join(folder, "config.json")
    config = {"demo_fallback": False, "sources": [
        {"plugin": "maps", "id": "map-samples", "gazetteer": gazetteer},
        {"plugin": "recoll", "id": "reference", "config_dir": folder},
        {"plugin": "myfiles", "id": "personal", "folder": personal},
    ]}
    with open(config_file, "w", encoding="utf-8") as fh:
        json.dump(config, fh)
    hub = Hub(config_file)
    recoll = next(p for p in hub.plugins if p.kind == "recoll")
    recoll._topdirs = [manuals, personal, folder]
    recoll.search = lambda q: [
        recoll._result_for(path, text) for path, text in
        ((manual, "shared reference"), (private, "private reference"))
    ]

    class HotspotHandler(make_handler(hub)):
        def _is_local(self):
            return False

    def denied(url, path):
        try:
            get(url, path)
        except urllib.error.HTTPError as exc:
            return exc.code == 404
        return False

    with ThreadingHTTPServer(("127.0.0.1", 0), HotspotHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            check("hotspot starts with no shared sources or direct file access",
                  not json.loads(get(url, "/api/search?q=sample")[1])["groups"]
                  and denied(url, "/map") and denied(url, "/files/manuals/guide.txt")
                  and denied(url, "/api/source-files?source=reference"))
            hub.config["hotspot"] = {
                "sources": ["map-samples", "reference", "personal"],
                "file_roots": ["manuals", "myfiles"],
            }
            browse = json.loads(get(url, "/api/source-files?source=reference")[1])
            nested_files = json.loads(get(url, "/api/source-files?source=reference&folder=Handbooks")[1])
            check("manual browse lists shared folders and opens encoded filenames",
                  browse["roots"] == ["manuals"]
                  and {item["name"] for item in browse["entries"]} == {"Handbooks", "guide.txt", "large.pdf"}
                  and nested_files["entries"] == [{"name": "Field & safety #1.txt",
                                                   "url": "/files/manuals/Handbooks/Field%20%26%20safety%20%231.txt"}]
                  and get(url, nested_files["entries"][0]["url"]) == (200, b"nested reference"))
            check("source browse denies private sources, unshared roots and traversal",
                  denied(url, "/api/source-files?source=personal")
                  and denied(url, "/api/source-files?source=reference&root=myfiles")
                  and denied(url, "/api/source-files?source=reference&root=hotspot")
                  and denied(url, "/api/source-files?source=reference&folder=%2e%2e%2fMyFiles"))
            hub.config["hotspot"]["file_roots"].append("hotspot")
            parent = json.loads(get(url, "/api/source-files?source=reference&root=hotspot")[1])
            check("a shared parent root does not list or enter private folders",
                  all(entry.get("folder") != "MyFiles" for entry in parent["entries"])
                  and denied(url, "/api/source-files?source=reference&root=hotspot&folder=MyFiles"))
            result = json.loads(get(url, "/api/search?q=sample&fresh=1")[1])
            groups = {g["source_id"]: g["results"] for g in result["groups"]}
            check("hotspot search excludes personal sources and private Recoll matches",
                  set(groups) == {"map-samples", "reference"}
                  and [r["title"] for r in groups["reference"]] == ["guide"])
            places = json.loads(get(url, "/api/places")[1])["places"]
            check("hotspot place search and palette only expose marked public places",
                  [p["name"] for p in places] == ["Sample public place"]
                  and [p["title"] for p in groups["map-samples"]] == ["Sample public place"])
            check("direct file reads enforce the same hotspot sharing policy",
                  get(url, "/files/manuals/guide.txt") == (200, b"shared reference")
                  and denied(url, "/files/myfiles/notes.txt")
                  and denied(url, "/files/hotspot/MyFiles/notes.txt"))
            request = urllib.request.Request(url + "/files/manuals/large.pdf",
                                              headers={"Range": "bytes=-5"})
            with urllib.request.urlopen(request, timeout=5) as reply:
                check("document suffix ranges return the requested bytes",
                      reply.status == 206 and reply.read() == b"%%EOF")
            with urllib.request.urlopen(url + "/files/manuals/large.pdf", timeout=5) as reply:
                prefix = reply.read(5)
                data = json.loads(get(url, "/api/search?q=sample+public")[1])
                check("shared search responds while a phone download is open",
                      prefix == b"%PDF-" and int(reply.headers["Content-Length"]) > 16 * 1024 * 1024
                      and any(r["title"] == "Sample public place"
                              for g in data["groups"] for r in g["results"]))
        finally:
            server.shutdown()
            worker.join()


def check_smart_search(tmp):
    root = os.path.join(tmp, "FieldManuals")
    os.mkdir(root)
    config = os.path.join(tmp, "smart-search.json")
    with open(config, "w", encoding="utf-8") as fh:
        json.dump({"sources": [{"plugin": "recoll", "id": "manuals", "name": "Manuals"}],
                   "demo_fallback": False,
                   "hotspot": {"sources": ["manuals"], "file_roots": ["manuals"]}}, fh)
    hub = Hub(config)
    hub.plugins[0]._topdirs = [root]
    for name in ("Winterization", "Electrical Reference", "Second Reference", "Unrelated"):
        with open(os.path.join(root, name + ".pdf"), "wb") as fh:
            fh.write(b"%PDF-1.4\n%%EOF\n")
    calls = []

    def fake_recoll(args, **kwargs):
        if args[-1] == "-h":
            return SimpleNamespace(returncode=0, stdout="")
        # _live_search quotes every word as a literal term (Sec L24);
        # real recollq matches the quoted words as terms, so the stub
        # strips the quotes before lookup to simulate that. The test
        # queries contain no embedded quotes, so a plain strip is exact.
        query = args[-1].replace('"', "")
        calls.append(query)
        hits = {
            "winterize pipes": [("Winterization", 4, "Winterize pipes: referenced chapter.")],
            "winterization": [("Winterization", 5, "Winterization and seasonal maintenance.")],
            "uninterruptible power supply": [("Electrical Reference", 7, "Uninterruptible power supply reference.")],
            "power reference": [("Electrical Reference", 7, "Power reference excerpt."),
                                ("Second Reference", 2, "Power reference excerpt.")],
            "power outlet": [("Unrelated", 1, "Power equipment inventory.")],
        }
        stdout = ""
        for name, page, text in hits.get(query, []):
            from pathlib import Path
            path = Path(root, name + ".pdf").as_uri()
            stdout += f"application/pdf\t[{path}]\nSNIPPETS\n{page}: {text}\n/SNIPPETS\n"
        return SimpleNamespace(returncode=0, stdout=stdout)

    with patch("plugins.recoll.subprocess.run", fake_recoll):
        question = "how do I keep pipes from freezing?"
        result = hub.search(question, fresh=True)
        answer = result.get("answer", {})
        check("plain-language search retries once and quotes the actual indexed page",
              calls == [question, "winterize pipes"]
              and answer.get("text") == "Winterize pipes: referenced chapter."
              and answer.get("source") == "Manuals"
              and answer.get("url", "").endswith("/Winterization.pdf#page=4"))
        corrected = hub.search("winterizaton", fresh=True)
        expanded = hub.search("UPS", fresh=True)
        check("manual search recognizes a misspelling and an abbreviation",
              (corrected.get("answer") or {}).get("page") == 5
              and (expanded.get("answer") or {}).get("page") == 7)
        for query in ("power reference", "power outlet"):
            result = hub.search(query, fresh=True)
            check("ambiguous or weak matches stay in grouped results: " + query,
                  bool(result["groups"][0]["results"]) and "answer" not in result)
        shared = hub.search(question, fresh=True, shared=True)
        check("shared search still finds the authorized manual while excerpts stay laptop-only",
              bool(shared["groups"][0]["results"]) and "answer" not in shared)


def check_index_storage(tmp):
    path = os.path.join(tmp, "offline index #1.db")
    with rebuild_index(path) as db:
        db.execute("CREATE TABLE titles (title TEXT)")
        db.execute("INSERT INTO titles VALUES (?)", ("Original",))
    try:
        with rebuild_index(path) as db:
            db.execute("CREATE TABLE titles (title TEXT)")
            raise RuntimeError("Interrupted rebuild")
    except RuntimeError:
        pass
    with closing(open_readonly(path)) as db:
        check("a failed rebuild leaves the original SQLite index readable",
              db.execute("SELECT title FROM titles").fetchall() == [("Original",)])
        try:
            db.execute("DELETE FROM titles")
        except OperationalError as exc:
            check("offline indexes open read-only", "readonly" in str(exc))
        else:
            check("offline indexes open read-only", False)


def _tiny_routing_db(path):
    """A 3-node road grid + one isolated node, for routing checks."""
    import sqlite3
    from routing import haversine_m
    conn = sqlite3.connect(path)
    conn.executescript("""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE nodes (id INTEGER PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL);
CREATE TABLE edges (a INTEGER NOT NULL, b INTEGER NOT NULL, name TEXT NOT NULL,
    length_m REAL NOT NULL, time_s REAL NOT NULL, PRIMARY KEY (a, b));
CREATE INDEX edges_a ON edges (a);
""")
    conn.execute("INSERT INTO meta VALUES ('coverage', 'Test grid')")
    nodes = [(1, 42.20, -71.00), (2, 42.21, -71.00),
             (3, 42.21, -71.01), (4, 42.30, -71.05)]
    conn.executemany("INSERT INTO nodes VALUES (?,?,?)", nodes)
    speed_mps = 40 * 1000.0 / 3600.0
    for (a, b, name) in ((1, 2, "Main Street"), (2, 3, "Granite Street")):
        alat, alon = nodes[a - 1][1], nodes[a - 1][2]
        blat, blon = nodes[b - 1][1], nodes[b - 1][2]
        length = haversine_m(alat, alon, blat, blon)
        for x, y in ((a, b), (b, a)):
            conn.execute(
                "INSERT INTO edges VALUES (?,?,?,?,?)",
                (x, y, name, length, length / speed_mps))
    conn.commit()
    conn.close()
    return path


def _tiny_routing_db_two_components(path):
    """Two separate 3-node road grids + a nodecomp table, for the
    disconnected-pair check: routes inside a component work, routes
    across components fail at once via nodecomp instead of searching
    the whole graph (CONUS vs Hawaii on the US-wide index)."""
    import sqlite3
    from routing import haversine_m
    conn = sqlite3.connect(path)
    conn.executescript("""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE nodes (id INTEGER PRIMARY KEY, lat REAL NOT NULL, lon REAL NOT NULL);
CREATE TABLE edges (a INTEGER NOT NULL, b INTEGER NOT NULL, name TEXT NOT NULL,
    length_m REAL NOT NULL, time_s REAL NOT NULL, PRIMARY KEY (a, b));
CREATE INDEX edges_a ON edges (a);
CREATE TABLE nodecomp (id INTEGER PRIMARY KEY, comp INTEGER NOT NULL);
""")
    conn.execute("INSERT INTO meta VALUES ('coverage', 'Test grid x2')")
    nodes = [(1, 42.20, -71.00), (2, 42.21, -71.00),
             (3, 42.21, -71.01),
             (5, 43.00, -72.00), (6, 43.01, -72.00),
             (7, 43.01, -72.01)]
    conn.executemany("INSERT INTO nodes VALUES (?,?,?)", nodes)
    by_id = {n[0]: (n[1], n[2]) for n in nodes}
    speed_mps = 40 * 1000.0 / 3600.0
    for (a, b, name) in ((1, 2, "Main Street"), (2, 3, "Granite Street"),
                         (5, 6, "Elm Street"), (6, 7, "Oak Street")):
        alat, alon = by_id[a]
        blat, blon = by_id[b]
        length = haversine_m(alat, alon, blat, blon)
        for x, y in ((a, b), (b, a)):
            conn.execute(
                "INSERT INTO edges VALUES (?,?,?,?,?)",
                (x, y, name, length, length / speed_mps))
    conn.executemany("INSERT INTO nodecomp VALUES (?,?)",
                     [(1, 1), (2, 1), (3, 1), (5, 2), (6, 2), (7, 2)])
    conn.commit()
    conn.close()
    return path


def _add_csr_blobs(path):
    """Pack a tiny routing DB's tables into csr blobs, mirroring
    scripts/build-routing-index-us.py's export_csr (reimplemented
    here with stdlib only, since the VM has no pyosmium). Lets the
    smoke test exercise the hub's blob fast-path loader."""
    import json
    import sqlite3
    from array import array
    from itertools import accumulate
    conn = sqlite3.connect(path)
    lat = array("d")
    lon = array("d")
    ord_of = {}
    for node_id, nlat, nlon in conn.execute(
            "SELECT id, lat, lon FROM nodes ORDER BY id"):
        ord_of[node_id] = len(lat)
        lat.append(nlat)
        lon.append(nlon)
    counts = array("i", [0]) * len(lat)
    names = []
    name_idx = {}
    for a, _b, name, _l, _t in conn.execute(
            "SELECT a, b, name, length_m, time_s FROM edges"):
        counts[ord_of[a]] += 1
        if name not in name_idx:
            name_idx[name] = len(names)
            names.append(name)
    off = array("q", accumulate(counts, initial=0))
    cursor = array("q", off[:len(lat)])
    nbr = array("i", [0]) * sum(counts)
    elen = array("f", [0.0]) * sum(counts)
    etime = array("f", [0.0]) * sum(counts)
    ename = array("i", [0]) * sum(counts)
    for a, b, name, length_m, time_s in conn.execute(
            "SELECT a, b, name, length_m, time_s FROM edges"):
        slot = cursor[ord_of[a]]
        cursor[ord_of[a]] = slot + 1
        nbr[slot] = ord_of[b]
        elen[slot] = length_m
        etime[slot] = time_s
        ename[slot] = name_idx[name]
    comp = array("q", [0]) * len(lat)
    if conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            " AND name='nodecomp'").fetchone()[0]:
        for node_id, c in conn.execute("SELECT id, comp FROM nodecomp"):
            comp[ord_of[node_id]] = c
    conn.execute(
        "CREATE TABLE IF NOT EXISTS csr ("
        " key TEXT PRIMARY KEY, blob BLOB NOT NULL)")
    blobs = {"lat": lat.tobytes(), "lon": lon.tobytes(),
             "off": off.tobytes(), "nbr": nbr.tobytes(),
             "elen": elen.tobytes(), "etime": etime.tobytes(),
             "ename": ename.tobytes(), "comp": comp.tobytes(),
             "names_json": json.dumps(names).encode("utf-8")}
    conn.executemany("INSERT OR REPLACE INTO csr (key, blob) VALUES (?, ?)",
                     [(k, v) for k, v in blobs.items()])
    conn.execute(
        "INSERT OR REPLACE INTO meta (key, value) VALUES ('csr', '1')")
    conn.commit()
    conn.close()
    return path


def check_family_plan(tmp, base, hub, ui_text):
    """Exercise the plan editor API with synthetic household data."""
    from family_plan_store import FamilyPlanStore

    path = Path(tmp) / "private-plan" / "plan.db"
    route = "/api/family-plan"
    contact = {"label": "Reference contact", "value": "Contact method", "detail": ""}
    point = {"label": "Example meeting point", "address": "See marked entrance", "lat": 0, "lon": 0}
    edit = {"revision": 0, "contacts": [contact], "meeting_points": [point], "instructions": "Check in at midday."}

    def status_of(action):
        try:
            return action()[0]
        except urllib.error.HTTPError as exc:
            return exc.code

    with patch.object(hub.family_plan_store, "path", path):
        with patch("hub._family_plan_fn", None):
            fresh = json.loads(get(base, route)[1])
            check("new family plan can be edited without a legacy module",
                  fresh["revision"] == 0 and fresh["contacts"] == [] and fresh["meeting_points"] == []
                  and isinstance(fresh["readiness"].get("water_days"), (int, float))
                  and not path.exists())
        with patch("hub._family_plan_fn", return_value={"contacts": [contact], "meeting_points": [point]}):
            migrated = json.loads(get(base, route)[1])
            check("an existing family plan seeds the editor",
                  migrated["revision"] == 0 and migrated["contacts"] == [contact]
                  and migrated["meeting_points"] == [point] and migrated["instructions"])
            invalid = {**edit, "meeting_points": [{**point, "lat": 91}]}
            check("invalid coordinates leave the plan unchanged",
                  status_of(lambda: post(base, route, invalid)) == 400 and not path.exists())
            saved = json.loads(post(base, route, edit)[1])
            reader = FamilyPlanStore(hub.config_path)
            reader.path = path
            check("family plan saves contacts, meeting points and instructions to disk",
                  saved == {**edit, "revision": 1} == reader.read()
                  and json.loads(get(base, route)[1])["instructions"] == edit["instructions"]
                  and hub.is_private_library_path(path))
            check("a stale family plan editor cannot overwrite a save",
                  status_of(lambda: post(base, route, {**edit, "contacts": []})) == 409
                  and reader.read() == saved)
            check("a later family plan edit can remove entries",
                  status_of(lambda: post(base, route, {**edit, "revision": 1, "contacts": []})) == 200
                  and reader.read()["contacts"] == [])
        # The legacy plan (family_plan.py, laptop/workspace only —
        # absent from a public checkout) still seeds the editor with the
        # real household data when no saved plan exists. Uses a fresh
        # store path so the saved plan above cannot mask the seed.
        if os.path.isfile(os.path.join(BASE_DIR, "family_plan.py")):
            seed_path = Path(tmp) / "seed-plan" / "plan.db"
            with patch.object(hub.family_plan_store, "path", seed_path):
                seeded = json.loads(get(base, route)[1])
            check("legacy family plan seeds the editor with real contacts and meeting points",
                  seeded["revision"] == 0 and len(seeded["contacts"]) == 6
                  and len(seeded["meeting_points"]) == 2
                  and any("38276" in (c.get("value") or "") for c in seeded["contacts"])
                  and all(isinstance(p.get("lat"), (int, float))
                          and isinstance(p.get("lon"), (int, float))
                          and p.get("address") for p in seeded["meeting_points"])
                  and seeded["instructions"]
                  and not seed_path.exists())

        request = urllib.request.Request(base + route, data=b"{}", headers={
            "Content-Type": "application/json", "Origin": "http://example.invalid"})

        def cross_origin_write():
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()

        with patch.object(hub.family_plan_store, "save", side_effect=AssertionError("write should be blocked")):
            check("cross-origin family plan writes are refused",
                  status_of(cross_origin_write) == 403)

    check("family plan view includes edit and print actions",
          all(f'id="{element}"' in ui_text for element in ("fp-edit", "fp-editor", "fp-print")))

    class SharedHandler(make_handler(hub)):
        def _is_local(self):
            return False

    with ThreadingHTTPServer(("127.0.0.1", 0), SharedHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            check("hotspot clients cannot read or edit the family plan",
                  status_of(lambda: get(url, route)) == 403 and status_of(lambda: post(url, route, edit)) == 403)
        finally:
            server.shutdown()
            worker.join()


def _tiny_mbtiles(path, tiles):
    """A minimal MBTiles file with the given {(z, x, tms_y): bytes} tiles."""
    import sqlite3
    conn = sqlite3.connect(path)
    conn.executescript("""
CREATE TABLE metadata (name TEXT PRIMARY KEY, value TEXT);
CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB,
    PRIMARY KEY (zoom_level, tile_column, tile_row));
""")
    conn.execute("INSERT INTO metadata VALUES ('center', '-71.05,42.20,14')")
    conn.execute("INSERT INTO metadata VALUES ('bounds', '-71.21,42.12,-70.89,42.27')")
    conn.execute("INSERT INTO metadata VALUES ('minzoom', '12')")
    conn.execute("INSERT INTO metadata VALUES ('maxzoom', '15')")
    for (z, x, tms_y), data in tiles.items():
        conn.execute("INSERT INTO tiles VALUES (?,?,?,?)", (z, x, tms_y, data))
    conn.commit()
    conn.close()
    return path


def check_trex_tiles(tmp):
    """ATAK layers (security audit finding #2): the T.REX home-area
    layer must not leak to hotspot clients through Maps sharing alone
    — it follows the T.REX print-PDF precedent and is gated on the
    Recoll source being shared too. USGS layers stay shared."""
    folder = os.path.join(tmp, "trex")
    os.mkdir(folder)
    maps_dir = os.path.join(folder, "maps")
    trex_dir = os.path.join(maps_dir, "trex-arms")
    os.makedirs(trex_dir)
    jpeg = b"\xff\xd8\xff\xe0" + b"fake-tile"
    # XYZ z14 x4950 y6074 -> TMS row 16383-6074 = 10309.
    _tiny_mbtiles(
        os.path.join(trex_dir, "trex-arms-19TCG3056073516-atak-z12-15.mbtiles"),
        {(14, 4950, 10309): jpeg})
    _tiny_mbtiles(
        os.path.join(trex_dir, "usgs-test-z12-15.mbtiles"),
        {(14, 4950, 10309): jpeg})
    config_file = os.path.join(folder, "config.json")
    with open(config_file, "w", encoding="utf-8") as fh:
        json.dump({"demo_fallback": False, "maps_dir": maps_dir,
                   "sources": [{"plugin": "maps", "id": "maps",
                                "gazetteer": os.path.join(
                                    BASE_DIR, "fixtures", "gazetteer-ne.json")},
                               {"plugin": "recoll", "id": "reference",
                                "config_dir": folder}],
                   "hotspot": {"sources": ["maps"], "file_roots": []}}, fh)
    trex_hub = Hub(config_file)

    def denied(url, path):
        try:
            get(url, path)
        except urllib.error.HTTPError as exc:
            return exc.code == 404
        return False

    # Localhost: the default (no-layer) form still serves the T.REX tile.
    with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(trex_hub)) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            check("localhost still gets the T.REX tile via the default form",
                  get(url, "/tiles/trex/14/4950/6074.jpg") == (200, jpeg))
        finally:
            server.shutdown()
            worker.join()

    class SharedHandler(make_handler(trex_hub)):
        def _is_local(self):
            return False

    with ThreadingHTTPServer(("127.0.0.1", 0), SharedHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            check("shared client cannot fetch the T.REX layer via the default tile form",
                  denied(url, "/tiles/trex/14/4950/6074.jpg"))
            check("shared client cannot fetch the T.REX layer by id",
                  denied(url, "/tiles/trex/trex-arms-19TCG3056073516-atak-z12-15/14/4950/6074.jpg"))
            check("shared client still gets USGS layers",
                  get(url, "/tiles/trex/usgs-test-z12-15/14/4950/6074.jpg") == (200, jpeg))
            trex_hub.config["hotspot"] = {"sources": ["maps", "reference"],
                                          "file_roots": []}
            check("shared client gets the T.REX layer once Recoll is shared",
                  get(url, "/tiles/trex/14/4950/6074.jpg") == (200, jpeg))
        finally:
            server.shutdown()
            worker.join()


def check_kiwix_proxy_slots(tmp, kiwix_base_url):
    """Kiwix proxy per-client download slot (audit #8)."""
    config_file = os.path.join(tmp, "kiwix-share.json")
    with open(config_file, "w", encoding="utf-8") as fh:
        json.dump({"demo_fallback": False,
                   "sources": [{"plugin": "kiwix", "id": "kiwix",
                                "base_url": kiwix_base_url}],
                   "hotspot": {"sources": ["kiwix"], "file_roots": []}}, fh)
    proxy_hub = Hub(config_file)

    class SharedHandler(make_handler(proxy_hub)):
        def _is_local(self):
            return False

    with ThreadingHTTPServer(("127.0.0.1", 0), SharedHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            code, _body = get(url, "/kiwix/wikipedia_en_all_nopic/A/Tourniquet")
            check("shared client gets proxied articles when kiwix is shared",
                  code == 200, f"got {code}")
            per_ip = proxy_hub.remote_download_slot("127.0.0.1")
            per_ip.acquire()
            per_ip.acquire()
            try:
                get(url, "/kiwix/wikipedia_en_all_nopic/A/Tourniquet")
                check("proxied article past the per-client download cap is 503",
                      False)
            except urllib.error.HTTPError as exc:
                check("proxied article past the per-client download cap is 503",
                      exc.code == 503, f"got {exc.code}")
            finally:
                per_ip.release()
                per_ip.release()
        finally:
            server.shutdown()
            worker.join()


def check_geocode_slots(tmp, geocode_db):
    """Geocode slots for shared clients (audit #4) + the query deadline."""
    config_file = os.path.join(tmp, "geocode-share.json")
    with open(config_file, "w", encoding="utf-8") as fh:
        json.dump({"demo_fallback": False,
                   "sources": [{"plugin": "maps", "id": "maps",
                                "gazetteer": os.path.join(
                                    BASE_DIR, "fixtures", "gazetteer-ne.json")}],
                   "geocode_db": geocode_db,
                   "hotspot": {"sources": ["maps"], "file_roots": []}}, fh)
    geo_hub = Hub(config_file)

    # The 30 s query deadline: an already-expired deadline returns
    # no rows instead of running the FTS5 query.
    try:
        res, avail = geo_hub.geocode_search("123 Main Street", deadline_seconds=0)
    except TypeError as exc:
        # geocode_search takes no deadline_seconds yet: the red state.
        check("geocode honours an expired deadline", False, str(exc))
    else:
        check("geocode honours an expired deadline",
              res == [] and avail is False, f"got {res}, {avail}")
    res, avail = geo_hub.geocode_search("123 Main Street, Braintree")
    check("geocode still resolves with the default deadline",
          avail is True and len(res) == 1, f"got {res}, {avail}")

    class SharedHandler(make_handler(geo_hub)):
        def _is_local(self):
            return False

    with ThreadingHTTPServer(("127.0.0.1", 0), SharedHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            code, _body = get(url, "/api/geocode?q=123+Main+St%2C+Braintree")
            check("shared client gets geocode results when Maps is shared",
                  code == 200, f"got {code}")
            remote_slot_fn = getattr(geo_hub, "remote_geocode_slot", None)
            check("geocode handler has a per-client slot",
                  remote_slot_fn is not None)
            if remote_slot_fn is not None:
                per_ip = remote_slot_fn("127.0.0.1")
                per_ip.acquire()
                per_ip.acquire()
                try:
                    get(url, "/api/geocode?q=123+Main+St%2C+Braintree")
                    check("geocode past the per-client slot cap is 503", False)
                except urllib.error.HTTPError as exc:
                    check("geocode past the per-client slot cap is 503",
                          exc.code == 503, f"got {exc.code}")
                finally:
                    per_ip.release()
                    per_ip.release()
        finally:
            server.shutdown()
            worker.join()


def check_routing(tmp, base, routing_db):
    """Road routing: unit checks on a tiny grid + HTTP + sharing."""
    from routing import NoRouteError, Router, RoutingUnavailableError
    router = Router(routing_db)
    result = router.route(42.20, -71.00, 42.21, -71.01)
    legs = result["legs"]
    roads = [leg["road"] for leg in legs[:-1]]
    check("router returns turn-by-turn legs with road names",
          roads == ["Main Street", "Granite Street"]
          and legs[0]["instruction"].startswith("Head ")
          and "Granite Street" in legs[1]["instruction"]
          and result["distance_m"] > 1000
          and result["geometry"][0] == [42.2, -71.0]
          and result["geometry"][-1] == [42.21, -71.01],
          str(legs))
    try:
        router.route(42.20, -71.00, 42.30, -71.05)
        check("router fails cleanly for an unconnected destination", False)
    except NoRouteError:
        check("router fails cleanly for an unconnected destination", True)
    try:
        router.route(42.20, -71.00, 40.0, -70.0)
        check("router fails cleanly far from any road", False)
    except NoRouteError:
        check("router fails cleanly far from any road", True)
    try:
        from routing import RouteTimeoutError
    except ImportError:
        RouteTimeoutError = None
    if RouteTimeoutError is None:
        check("router honours an expired deadline", False,
              "RouteTimeoutError not defined")
    else:
        try:
            router.route(42.20, -71.00, 42.21, -71.01, deadline_seconds=0)
            check("router honours an expired deadline", False)
        except RouteTimeoutError:
            check("router honours an expired deadline", True)
        except TypeError as exc:
            # route() takes no deadline_seconds yet: the red state.
            check("router honours an expired deadline", False, str(exc))
    try:
        Router(os.path.join(tmp, "no-such.db")).load()
        check("router reports a missing index as unavailable", False)
    except RoutingUnavailableError:
        check("router reports a missing index as unavailable", True)

    # Disconnected components (nodecomp): routes inside a component
    # work; a route across components fails at once, without a
    # whole-graph search.
    two_comp_db = _tiny_routing_db_two_components(
        os.path.join(tmp, "routing-two-comp.db"))
    router2 = Router(two_comp_db)
    result2 = router2.route(43.00, -72.00, 43.01, -72.01)
    check("router routes inside the second component",
          [leg["road"] for leg in result2["legs"][:-1]]
          == ["Elm Street", "Oak Street"], str(result2["legs"]))
    try:
        router2.route(42.20, -71.00, 43.00, -72.00)
        check("router fails fast for a disconnected component pair", False)
    except NoRouteError:
        check("router fails fast for a disconnected component pair", True)

    # CSR blobs: the same two-component graph packed as blobs loads
    # through the fast path and routes identically; a truncated blob
    # falls back to the plain tables and still routes.
    import shutil as _shutil
    import sqlite3 as _sqlite3
    blob_db = os.path.join(tmp, "routing-blob.db")
    _shutil.copyfile(two_comp_db, blob_db)
    _add_csr_blobs(blob_db)
    router3 = Router(blob_db)
    nodes3, edges3 = router3.load()
    check("router loads the blob-packed graph",
          (nodes3, edges3) == (6, 8) and router3.comp is not None,
          f"got {(nodes3, edges3)}")
    result3 = router3.route(42.20, -71.00, 42.21, -71.01)
    check("router routes from the blob-packed graph",
          [leg["road"] for leg in result3["legs"][:-1]]
          == ["Main Street", "Granite Street"], str(result3["legs"]))
    try:
        router3.route(42.20, -71.00, 43.00, -72.00)
        check("blob-packed router fails fast across components", False)
    except NoRouteError:
        check("blob-packed router fails fast across components", True)
    corrupt_db = os.path.join(tmp, "routing-corrupt-blob.db")
    _shutil.copyfile(blob_db, corrupt_db)
    _c = _sqlite3.connect(corrupt_db)
    _blob = _c.execute("SELECT blob FROM csr WHERE key='nbr'").fetchone()[0]
    _c.execute("UPDATE csr SET blob=? WHERE key='nbr'", (_blob[:4],))
    _c.commit()
    _c.close()
    router4 = Router(corrupt_db)
    result4 = router4.route(42.20, -71.00, 42.21, -71.01)
    check("router falls back to tables when a blob is corrupt",
          [leg["road"] for leg in result4["legs"][:-1]]
          == ["Main Street", "Granite Street"], str(result4["legs"]))

    # HTTP: the main test server points at the same tiny index.
    code, body = get(base, "/api/route?from=42.20,-71.00&to=42.21,-71.01")
    data = json.loads(body)
    check("HTTP route returns legs and geometry",
          code == 200 and [leg["road"] for leg in data["legs"][:-1]]
          == ["Main Street", "Granite Street"], f"got {code} {str(data)[:200]}")
    try:
        get(base, "/api/route?from=42.20,-71.00&to=42.30,-71.05")
        check("HTTP route to an unconnected point is 404", False)
    except urllib.error.HTTPError as exc:
        check("HTTP route to an unconnected point is 404",
              exc.code == 404, f"got {exc.code}")
    try:
        get(base, "/api/route?from=&to=42.21,-71.01")
        check("HTTP route with an empty endpoint is 400", False)
    except urllib.error.HTTPError as exc:
        check("HTTP route with an empty endpoint is 400",
              exc.code == 400, f"got {exc.code}")
    # Address endpoints resolve through the offline address index
    # (the fixture has 123 Main Street, Braintree).
    code, body = get(base, "/api/route?from=123%20Main%20Street%2C%20Braintree&to=42.21,-71.01")
    data = json.loads(body)
    check("HTTP route accepts an address as an endpoint",
          code == 200 and "Braintree" in (data["from"].get("display") or ""),
          f"got {code} {str(data)[:200]}")

    # Sharing: routing follows Maps — a shared client gets routes
    # only when Maps is shared, and the map gate 404s otherwise.
    config_file = os.path.join(tmp, "routing-share.json")
    with open(config_file, "w", encoding="utf-8") as fh:
        json.dump({"demo_fallback": False,
                   "sources": [{"plugin": "maps", "id": "maps",
                                "gazetteer": os.path.join(
                                    BASE_DIR, "fixtures", "gazetteer-ne.json")}],
                   "routing_db": routing_db,
                   "hotspot": {"sources": ["maps"], "file_roots": []}}, fh)
    share_hub = Hub(config_file)

    class SharedHandler(make_handler(share_hub)):
        def _is_local(self):
            return False

    with ThreadingHTTPServer(("127.0.0.1", 0), SharedHandler) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            code, body = get(url, "/api/route?from=42.20,-71.00&to=42.21,-71.01")
            check("shared client gets a route when Maps is shared",
                  code == 200, f"got {code}")
            share_hub.config["hotspot"] = {"sources": [], "file_roots": []}
            try:
                get(url, "/api/route?from=42.20,-71.00&to=42.21,-71.01")
                check("shared client is refused routing when Maps is not shared", False)
            except urllib.error.HTTPError as exc:
                check("shared client is refused routing when Maps is not shared",
                      exc.code == 404, f"got {exc.code}")
            # Audit #3: routes are slot-bound (global 2, 1 per remote
            # client) so a burst cannot starve the owner's searches.
            share_hub.config["hotspot"] = {"sources": ["maps"], "file_roots": []}
            route_slots = getattr(share_hub, "_route_slots", None)
            check("route handler has a global slot semaphore",
                  route_slots is not None)
            if route_slots is not None:
                route_slots.acquire()
                route_slots.acquire()
                try:
                    get(url, "/api/route?from=42.20,-71.00&to=42.21,-71.01")
                    check("route past the global slot cap is 503", False)
                except urllib.error.HTTPError as exc:
                    check("route past the global slot cap is 503",
                          exc.code == 503, f"got {exc.code}")
                finally:
                    route_slots.release()
                    route_slots.release()
                code, _body = get(url, "/api/route?from=42.20,-71.00&to=42.21,-71.01")
                check("route works again once a slot frees",
                      code == 200, f"got {code}")
            remote_slot_fn = getattr(share_hub, "remote_route_slot", None)
            check("route handler has a per-client slot",
                  remote_slot_fn is not None)
            if remote_slot_fn is not None:
                per_ip = remote_slot_fn("127.0.0.1")
                per_ip.acquire()
                try:
                    get(url, "/api/route?from=42.20,-71.00&to=42.21,-71.01")
                    check("route past the per-client slot cap is 503", False)
                except urllib.error.HTTPError as exc:
                    check("route past the per-client slot cap is 503",
                          exc.code == 503, f"got {exc.code}")
                finally:
                    per_ip.release()
        finally:
            server.shutdown()
            worker.join()


def main():
    tmp = tempfile.mkdtemp(prefix="hub-test-")
    try:
        check_hotspot(tmp)
        check_smart_search(tmp)
        check_index_storage(tmp)
        # Throwaway config: same sources, but the test owns the file.
        # The shipped default is demo OFF (round 4); the test opts in
        # explicitly so the demo checks below still exercise the fallback.
        config = json.load(open(os.path.join(BASE_DIR, "config.json")))
        config["demo_fallback"] = True
        config["host"] = "127.0.0.1"
        config["port"] = 0
        # Fixture address index with the same street in several towns and states.
        import sqlite3 as _sqlite3
        _geo_db = os.path.join(tmp, "addresses #offline.db")
        _gc = _sqlite3.connect(_geo_db)
        _gc.executescript("""
CREATE TABLE addresses (
    housenumber TEXT NOT NULL, street_norm TEXT NOT NULL,
    street_raw TEXT NOT NULL, city TEXT NOT NULL,
    postcode TEXT NOT NULL, state TEXT NOT NULL,
    lat REAL NOT NULL, lon REAL NOT NULL, display TEXT NOT NULL,
    UNIQUE (housenumber, street_norm, city, state));
CREATE VIRTUAL TABLE addresses_fts USING fts5(
    housenumber, street_norm, city, postcode, state,
    content='addresses', content_rowid='rowid', tokenize='unicode61');
""")
        _geo_rows = [
            ("123", "main street", "Main Street", "braintree", "02184", "MA",
             42.204, -71.004, "123 Main Street, Braintree, MA, 02184"),
            ("456", "washington street", "Washington Street", "braintree", "",
             "MA", 42.22, -71.0, "456 Washington Street, Braintree, MA"),
            ("123", "main street", "Main Street", "exampleville", "",
             "MA", 41.1, -71.1, "123 Main Street, Exampleville, MA"),
            ("123", "main street", "Main Street", "exampleville", "",
             "VT", 44.1, -72.1, "123 Main Street, Exampleville, VT"),
        ]
        for _r in _geo_rows:
            _cur = _gc.execute(
                "INSERT INTO addresses (housenumber, street_norm, street_raw,"
                " city, postcode, state, lat, lon, display)"
                " VALUES (?,?,?,?,?,?,?,?,?)", _r)
            _gc.execute(
                "INSERT INTO addresses_fts(rowid, housenumber, street_norm,"
                " city, postcode, state) VALUES (?,?,?,?,?,?)",
                (_cur.lastrowid, _r[0], _r[1], _r[3], _r[4], _r[5]))
        _gc.commit()
        _gc.close()
        config["geocode_db"] = _geo_db
        # Road-routing index for the route checks: a tiny 3-node grid.
        _routing_db = _tiny_routing_db(os.path.join(tmp, "routing.db"))
        config["routing_db"] = _routing_db
        # Inventory DB: point the inventory source at a throwaway
        # file in tmp, so the test seeds and writes there and never
        # touches the workspace inventory.db.
        for _src in config.get("sources", []):
            if _src.get("id") == "inventory":
                _src["db"] = os.path.join(tmp, "inventory.db")
        # Pins DB: same — a throwaway file, so the test never touches
        # the workspace pins.db.
        config["pins_db"] = os.path.join(tmp, "pins.db")
        # Drawings DB: same — a throwaway file, so the test never
        # touches the workspace drawings.db.
        config["drawings_db"] = os.path.join(tmp, "drawings.db")
        # Power DB: same — a throwaway file, so the test never
        # touches the workspace power.db.
        config["power_db"] = os.path.join(tmp, "power.db")
        # Weather cache: same — a throwaway file, so the test never
        # touches the workspace weather.json.
        config["weather_cache"] = os.path.join(tmp, "weather.json")
        # MeshCore port: a port that never exists, so the test hub's
        # no-radio state is deterministic on any machine (no_library
        # when the meshcore library is absent, no_answer when it is
        # present but the port cannot open) — never "starting" and
        # never "connected", whatever is plugged in.
        config["meshcore_port"] = "COM999"
        config_path = os.path.join(tmp, "config.json")
        with open(config_path, "w", encoding="utf-8") as fh:
            json.dump(config, fh)

        hub = Hub(config_path)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(hub))
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        # 1. UI loads.
        code, body = get(base, "/")
        text = body.decode("utf-8")
        check("UI loads (200)", code == 200, f"got {code}")
        check("UI has search box", 'id="q"' in text)
        check("UI has sources rail + Add a source", 'id="addsrc"' in text)
        # The demo query ("tourniquet" in the UI) was removed in a
        # redesign; the covers line below is the round-8 feature that
        # names the sources one search covers.
        check("UI names the sources one search covers",
              'id="covers"' in text and "One search across" in text)
        check("UI names Pandora's Box Mk1", "Pandora" in text)
        check("dashboard keeps search above quick tools and offers appearance settings",
              0 <= text.find('id="results"') < text.find('id="launchers"')
              and 'id="setting-layout"' in text and 'id="setting-theme"' in text)
        check("home editor follows the readiness link and has separate section and tool lists",
              0 <= text.find('id="home-readiness"') < text.find('id="home-edit"')
              and 'aria-controls="home-editor" aria-expanded="false"' in text
              and 'id="home-sections-order"' in text and 'id="home-tools-order"' in text)
        check("map tile links to the US map and all four styles, no New England option",
              'href="/map">' in text
              and all(f'href="/map?style={style}">' in text
                      for style in ("dark", "light", "topo", "trex"))
              and "ne.pmtiles" not in text)
        check("library rows render as links in the same tab",
              'class="src" href="${esc(href)}"${scope}><span class="icon source-icon' in text
              and 'class="source-state"' in text and 'icon-chevron source-chevron' in text)
        browse = json.loads(get(base, "/api/source-files?source=myfiles")[1])
        link = next((item.get("url") for item in browse["entries"]
                     if item["name"] == "water-purification-notes.md"), None)
        check("the My Files destination lists files without a query and links to readable content",
              'id="source-browser"' in text and link == "/files/myfiles/water-purification-notes.md"
              and get(base, link)[0] == 200)
        for filename, content_type in (
                ("pandora.png", "image/png"), ("terrain.webp", "image/webp"),
                ("inter.woff2", "font/woff2")):
            # Brand binaries are not staged (see above); skip the check
            # when the file is absent instead of crashing on the 404.
            try:
                with urllib.request.urlopen(base + "/static/brand/" + filename, timeout=5) as reply:
                    check("offline brand asset serves " + filename,
                          reply.status == 200 and reply.headers.get_content_type() == content_type and bool(reply.read(1)))
            except Exception as exc:  # urllib raises HTTPError on 404
                print("SKIP offline brand asset serves " + filename + " — brand file not staged: " + str(exc))
        check("empty scoped search offers to search all sources",
              "Search all sources" in text)

        # 2. Search: tourniquet hits Reference, Manual/Medical, My Files.
        code, body = get(base, "/api/search?q=tourniquet")
        data = json.loads(body)
        groups = {g["source_id"]: g for g in data["groups"]}
        check("search returns 6 groups", len(data["groups"]) == 6,
              f"got {len(data['groups'])}")
        _, scoped_body = get(base, "/api/search?q=tourniquet&source=recoll")
        scoped = json.loads(scoped_body)
        check("scoped search returns only Recoll, even after a cached all-source search",
              [g["source_id"] for g in scoped["groups"]] == ["recoll"]
              and bool(scoped["groups"][0]["results"]) and "answer" not in scoped)
        _, scoped_body = get(base, "/api/search?q=water&source=myfiles")
        scoped = json.loads(scoped_body)
        check("My Files scope returns only My Files",
              [g["source_id"] for g in scoped["groups"]] == ["myfiles"]
              and bool(scoped["groups"][0]["results"]))
        original_search = hub._search_uncached
        lookup = {"query": "before repair", "groups": []}
        started = threading.Event()
        release = threading.Event()

        def search_stub(query, source_id, **kwargs):
            if query == "in-flight cache test":
                started.set()
                release.wait(timeout=5)
            return dict(lookup)

        hub._search_uncached = search_stub
        try:
            path = "/api/search?q=readiness-cache-test&source=myfiles"
            get(base, path)
            lookup["query"] = "after repair"
            _, fresh = get(base, path + "&fresh=1")
            _, cached = get(base, path)
            check("readiness search bypasses the hub result cache",
                  json.loads(fresh)["query"] == "after repair"
                  and json.loads(cached)["query"] == "before repair")
            worker = threading.Thread(target=hub.search, args=("in-flight cache test",))
            worker.start()
            running = started.wait(timeout=5)
            hub.clear_search_cache()
            release.set()
            worker.join(timeout=5)
            check("an in-flight search cannot refill a cleared cache",
                  running and not worker.is_alive() and hub.health()["search_cache"] == 0)
        finally:
            release.set()
            hub._search_uncached = original_search
        check("kiwix returns tourniquet hits",
              len(groups["kiwix"]["results"]) >= 1)
        check("kiwix demo-flagged (no live kiwix-serve here)",
              all(r.get("demo") for r in groups["kiwix"]["results"]))
        check("recoll returns tourniquet hits",
              len(groups["recoll"]["results"]) >= 1)
        # My Files has no tourniquet hits in the repo fixtures
        # (the family emergency plan is not shipped); check it with
        # "water", which the sample notes do contain.
        code, body = get(base, "/api/search?q=water")
        wdata = json.loads(body)
        wgroups = {g["source_id"]: g for g in wdata["groups"]}
        check("myfiles returns water hits",
              len(wgroups["myfiles"]["results"]) >= 1)
        check("maps returns no tourniquet places (correct: no place matches)",
              len(groups["maps"]["results"]) == 0)
        badges = {r["badge"] for g in data["groups"] for r in g["results"]}
        check("badges include Reference, Medical",
              {"Reference", "Medical"} <= badges, str(badges))
        wbadges = {r["badge"] for g in wdata["groups"] for r in g["results"]}
        check("myfiles water hits carry the My Files badge",
              "My Files" in wbadges, str(wbadges))

        # 3. Place search: braintree finds the gazetteer.
        code, body = get(base, "/api/search?q=braintree")
        data = json.loads(body)
        maps = {g["source_id"]: g for g in data["groups"]}["maps"]
        check("maps finds Braintree places",
              len(maps["results"]) >= 2, f"got {len(maps['results'])}")
        check("place results carry coordinates",
              all("lat" in r and "lon" in r for r in maps["results"]))
        check("place badge is Place",
              all(r["badge"] == "Place" for r in maps["results"]))

        # 3b. Geocode: street addresses resolve offline.
        code, body = get(base, "/api/geocode?q=123+Main+St%2C+Braintree")
        data = json.loads(body)
        check("geocode returns the Main St address",
              data.get("available") is True and len(data["results"]) == 1
              and abs(data["results"][0]["lat"] - 42.204) < 0.001,
              f"got {data}")
        code, body = get(base, "/api/geocode?q=123+Main+Street+Braintree+MA")
        data = json.loads(body)
        check("geocode handles an address typed without commas",
              data.get("available") is True and len(data["results"]) == 1
              and data["results"][0]["city"] == "braintree",
              f"got {data}")
        code, body = get(base, "/api/geocode?q=123+Main+St+Exampleville+VT")
        data = json.loads(body)
        check("geocode honors the state in an address without commas",
              [row["state"] for row in data["results"]] == ["VT"])
        code, body = get(base, "/api/geocode?q=123+Main+St+Unknownville+MA")
        check("geocode does not substitute a different town for an unknown one",
              json.loads(body)["results"] == [])
        code, body = get(base, "/api/geocode?q=999+Nowhere+St")
        data = json.loads(body)
        check("geocode returns empty for an unknown address",
              data.get("available") is True and data["results"] == [],
              f"got {data}")
        # Audit #4: geocode is slot-bound like /api/search (global 4)
        # so a burst cannot starve the owner's searches.
        geo_slots = getattr(hub, "_geocode_slots", None)
        check("geocode handler has a global slot semaphore",
              geo_slots is not None)
        if geo_slots is not None:
            for _ in range(4):
                geo_slots.acquire()
            try:
                get(base, "/api/geocode?q=123+Main+St%2C+Braintree")
                check("geocode past the global slot cap is 503", False)
            except urllib.error.HTTPError as exc:
                check("geocode past the global slot cap is 503",
                      exc.code == 503, f"got {exc.code}")
            finally:
                for _ in range(4):
                    geo_slots.release()
            code, body = get(base, "/api/geocode?q=123+Main+St%2C+Braintree")
            check("geocode works again once a slot frees",
                  code == 200 and json.loads(body).get("available") is True,
                  f"got {code}")
        # No index configured: fail-open, available False.
        _no_geo_cfg = os.path.join(tmp, "config-nogeo.json")
        _cfg2 = dict(config)
        _cfg2.pop("geocode_db", None)
        _cfg2["geocode_db"] = os.path.join(tmp, "does-not-exist.db")
        with open(_no_geo_cfg, "w", encoding="utf-8") as fh:
            json.dump(_cfg2, fh)
        _hub_nogeo = Hub(_no_geo_cfg)
        _res, _avail = _hub_nogeo.geocode_search("123 Main St")
        check("geocode reports unavailable with no index",
              _res == [] and _avail is False, f"got {_res}, {_avail}")

        # 4. Hospital search crosses sources.
        code, body = get(base, "/api/search?q=hospital")
        data = json.loads(body)
        maps = {g["source_id"]: g for g in data["groups"]}["maps"]
        check("maps finds hospitals",
              any("Hospital" in r["title"] for r in maps["results"]))

        # 4b. Peak + multi-state town search over the real gazetteer.
        code, body = get(base, "/api/search?q=washington")
        data = json.loads(body)
        maps = {g["source_id"]: g for g in data["groups"]}["maps"]
        check("maps finds Mount Washington (peak)",
              any("Mount Washington" in r["title"] for r in maps["results"]))
        code, body = get(base, "/api/search?q=portland")
        data = json.loads(body)
        maps = {g["source_id"]: g for g in data["groups"]}["maps"]
        check("maps finds Portland, ME",
              any(r["title"] == "Portland" and "Cumberland" in r["detail"]
                  for r in maps["results"]))

        # 5. Status endpoint.
        code, body = get(base, "/api/status")
        data = json.loads(body)
        check("status lists 6 sources", len(data["sources"]) == 6)
        by_id = {s["id"]: s for s in data["sources"]}
        check("status identifies the plug-in kind for library navigation",
              all(by_id[k]["kind"] == k for k in
                  ("kiwix", "recoll", "maps", "frequencies", "myfiles", "inventory")))
        check("maps + myfiles available (local data)",
              by_id["maps"]["available"] and by_id["myfiles"]["available"])
        check("kiwix + recoll unavailable here, demo-flagged",
              (not by_id["kiwix"]["available"]) and by_id["kiwix"]["demo"]
              and (not by_id["recoll"]["available"]) and by_id["recoll"]["demo"])
        # The gazetteer count differs between the full copy (303, with
        # the two family meeting points) and the sanitized repo copy
        # (301): expect whatever the fixture on disk holds.
        gazetteer = json.load(open(os.path.join(
            BASE_DIR, "fixtures", "gazetteer-ne.json")))
        expected_places = len(gazetteer if isinstance(gazetteer, list)
                              else gazetteer.get("places", []))
        check("maps gazetteer holds the full New England set "
              f"({expected_places} places)",
              f"{expected_places} places" in by_id["maps"]["detail"],
              by_id["maps"]["detail"])
        check("status includes library snapshots (not set until setup)",
              data.get("library", {}).get("zim_snapshot_status") == "not set"
              and data.get("library", {}).get("recoll_index_date") == "not set",
              str(data.get("library")))

        # 6. Add a source via the API.
        code, body = post(base, "/api/sources",
                          {"name": "Test Notes", "plugin": "myfiles",
                           "folder": "fixtures/myfiles"})
        check("POST /api/sources returns 201", code == 201, f"got {code}")
        code, body = get(base, "/api/config")
        data = json.loads(body)
        check("new source persisted in config",
              any(s["name"] == "Test Notes" for s in data["sources"]))
        code, body = get(base, "/api/search?q=water")
        data = json.loads(body)
        check("new source answers searches",
              any(g["source_id"] == "test-notes" and g["results"]
                  for g in data["groups"]))

        # 7. Bad input is rejected, hub keeps running.
        try:
            post(base, "/api/sources", {"name": "Bad", "plugin": "nope"})
            check("unknown plugin rejected", False, "got 2xx")
        except Exception as exc:  # urllib raises HTTPError on 400
            check("unknown plugin rejected", "400" in str(exc), str(exc))
        code, _ = get(base, "/api/status")
        check("hub still up after bad input", code == 200)
        for path in ("/api/sources", "/api/cache/clear"):
            req = urllib.request.Request(base + path, data=b"{}", method="POST",
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=10).close()
                check("settings write requires a same-origin request " + path, False)
            except urllib.error.HTTPError as exc:
                check("settings write requires a same-origin request " + path, exc.code == 403)
        try:
            post(base, "/api/sources", {"name": "Nonlocal reader", "plugin": "kiwix",
                                       "base_url": "https://example.invalid"})
            check("settings rejects a nonlocal reader", False)
        except urllib.error.HTTPError as exc:
            check("settings rejects a nonlocal reader", exc.code == 400)
        tune_calls = []
        original_tune = hub.receiver.tune
        def tune_stub(hz, config):
            tune_calls.append(hz)
            return hz - 1
        hub.receiver.tune = tune_stub
        try:
            tune_request = urllib.request.Request(
                base + "/api/radio/tune", data=b'{"frequency_hz":162400000}',
                headers={"Origin": base, "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(tune_request, timeout=10) as response:
                check("local SDR++ request forwards an integer receive frequency",
                      response.status == 200
                      and json.load(response)["frequency_hz"] == 162399999
                      and tune_calls == [162400000])
            for origin, payload, expected in [
                ("https://example.invalid", b'{"frequency_hz":162400000}', 403),
                (base, b'{"frequency_hz":true}', 400),
            ]:
                request = urllib.request.Request(
                    base + "/api/radio/tune", data=payload,
                    headers={"Origin": origin, "Content-Type": "application/json"},
                )
                code = None
                try:
                    with urllib.request.urlopen(request, timeout=10) as response:
                        code = response.status
                except urllib.error.HTTPError as exc:
                    code = exc.code
                    exc.close()
                check(f"SDR++ rejects invalid or cross-origin requests ({expected})",
                      code == expected and tune_calls == [162400000])
        finally:
            hub.receiver.tune = original_tune

        from socketserver import StreamRequestHandler, TCPServer
        from sdrpp import Receiver

        connections = []
        commands = []
        receiver_frequency = 162400000

        class RigctlFixture(StreamRequestHandler):
            def handle(self):
                nonlocal receiver_frequency
                connections.append(self.client_address)
                for line in self.rfile:
                    commands.append(line)
                    if line == b"\\dump_state\n":
                        report = [
                            b"0", b"2", b"1", b"0.000000 10000000000.000000 0x2ef -1 -1 0x1 0x0",
                            b"0 0 0 0 0 0 0", b"0 0 0 0 0 0 0",
                        ] + [b"0"] * 28
                        self.wfile.write(b"\n".join(report) + b"\n")
                    elif line == b"f\n":
                        self.wfile.write(f"{receiver_frequency}\n".encode("ascii"))
                    elif line == b"F 162550000\n":
                        receiver_frequency = 162549999
                        self.wfile.write(b"RPRT 0\n")

        port_before = hub.config.get("sdrpp_rigctl_port")
        with TCPServer(("127.0.0.1", 0), RigctlFixture) as rigctl:
            thread = threading.Thread(target=rigctl.serve_forever, daemon=True)
            thread.start()
            hub.config["sdrpp_rigctl_port"] = rigctl.server_address[1]
            try:
                _, check_body = get(base, "/api/radio/check")
                check("SDR++ connection check reads frequency without tuning",
                      json.loads(check_body)["frequency_hz"] == 162400000
                      and commands == [b"\\dump_state\n", b"f\n"])
                confirmed = Receiver().tune(162550000, hub.config)
                check("SDR++ verifies identity and tunes over one new connection",
                      len(connections) == 2 and confirmed == 162549999
                      and commands[2:] == [b"\\dump_state\n", b"F 162550000\n", b"f\n"])
            finally:
                if port_before is None:
                    hub.config.pop("sdrpp_rigctl_port", None)
                else:
                    hub.config["sdrpp_rigctl_port"] = port_before
                rigctl.shutdown()

        # 8. --no-demo actually disables the sample fallback (round 4:
        # the old code re-read config.json after setting the flag, so
        # --no-demo silently did nothing).
        hub_nodemo = Hub(config_path, demo_fallback=False)
        check("--no-demo flag is in effect", hub_nodemo.demo_fallback is False)
        data = hub_nodemo.search("tourniquet")
        groups = {g["source_id"]: g for g in data["groups"]}
        check("--no-demo: kiwix returns no sample results",
              len(groups["kiwix"]["results"]) == 0)
        check("--no-demo: recoll returns no sample results",
              len(groups["recoll"]["results"]) == 0)
        wdata = hub_nodemo.search("water")
        wgroups = {g["source_id"]: g for g in wdata["groups"]}
        check("--no-demo: real local sources still answer",
              len(wgroups["myfiles"]["results"]) >= 1)
        check("--no-demo does not rewrite config.json",
              json.load(open(config_path)).get("demo_fallback", True) is True)

        # 9. Bad configs start the hub in safe mode instead of crashing
        # it (round 9: a corrupt config must never leave the owner with a
        # dead hub — it backs the file up, tries the last-known-good
        # copy, and otherwise starts from built-in defaults).
        bad_path = os.path.join(tmp, "bad-config.json")
        with open(bad_path, "w", encoding="utf-8") as fh:
            json.dump({"sources": "not-a-list", "port": 0}, fh)
        hub_safe = Hub(bad_path)
        check("non-list sources starts in safe mode (6 default sources)",
              len(hub_safe.plugins) == 6
              and hub_safe.demo_fallback is False,
              f"got {len(hub_safe.plugins)} plugins")
        check("corrupt config is backed up, not deleted",
              len([f for f in os.listdir(tmp)
                   if f.startswith("bad-config.json.corrupt-")]) == 1,
              str(os.listdir(tmp)))
        check("safe-mode hub still searches",
              len(hub_safe.search("tourniquet")["groups"]) == 6)
        with open(bad_path, "w", encoding="utf-8") as fh:
            json.dump({"sources": ["junk",
                                   {"id": "mf", "name": "MF", "plugin": "myfiles",
                                    "folder": "fixtures/myfiles", "enabled": True}],
                       "port": 0}, fh)
        hub_bad = Hub(bad_path)
        check("non-dict source entry skipped, valid source loads",
              len(hub_bad.plugins) == 1
              and getattr(hub_bad.plugins[0], "source_id", "") == "mf")
        hub_missing = Hub(os.path.join(tmp, "does-not-exist.json"))
        check("missing config file starts from defaults (6 sources)",
              len(hub_missing.plugins) == 6)
        # A corrupt main config + a valid last-known-good copy restores
        # the good copy and repairs the main file.
        good_path = bad_path + ".good"
        with open(good_path, "w", encoding="utf-8") as fh:
            json.dump({"sources": [
                {"id": "good-one", "name": "Good One", "plugin": "myfiles",
                 "folder": "fixtures/myfiles", "enabled": True}],
                "port": 0, "demo_fallback": False}, fh)
        with open(bad_path, "w", encoding="utf-8") as fh:
            fh.write("{this is not json")
        hub_good = Hub(bad_path)
        check("corrupt config restores from last-known-good copy",
              len(hub_good.plugins) == 1
              and getattr(hub_good.plugins[0], "source_id", "") == "good-one",
              f"got {[getattr(p, 'source_id', '') for p in hub_good.plugins]}")
        check("restored config repairs the main file",
              json.load(open(bad_path))["sources"][0]["id"] == "good-one")
        # A successful save writes the last-known-good copy.
        hub_good.save_config()
        check("save_config writes the last-known-good copy",
              os.path.exists(good_path)
              and json.load(open(good_path))["sources"][0]["id"] == "good-one")
        # Zero sources: the hub still starts and serves empty groups.
        zero_path = os.path.join(tmp, "zero-config.json")
        with open(zero_path, "w", encoding="utf-8") as fh:
            json.dump({"sources": [], "port": 0, "demo_fallback": False}, fh)
        hub_zero = Hub(zero_path)
        check("zero sources: search returns empty groups, not an error",
              hub_zero.search("tourniquet") == {"query": "tourniquet", "groups": []})
        check("zero sources: status returns no sources",
              hub_zero.status()["sources"] == [])

        # 10. Duplicate source ids refused; slug collapses repeated dashes.
        try:
            post(base, "/api/sources",
                 {"name": "Test Notes", "plugin": "myfiles",
                  "folder": "fixtures/myfiles"})
            check("duplicate source id rejected", False, "got 2xx")
        except Exception as exc:  # urllib raises HTTPError on 400
            check("duplicate source id rejected", "400" in str(exc), str(exc))
        code, body = post(base, "/api/sources",
                          {"name": "My  Notes!", "plugin": "myfiles",
                           "folder": "fixtures/myfiles"})
        data = json.loads(body)
        check("odd name slugs to my-notes", code == 201
              and data.get("added", {}).get("id") == "my-notes",
              f"got {code} {data}")

        # 11. A plug-in whose status() fails cannot kill a search.
        def _boom():
            raise RuntimeError("boom")

        fake_real = PluginBase({"name": "Bad Status", "badge": "Reference"},
                               {"base_dir": BASE_DIR, "demo_fallback": True})
        fake_real.id = "badstatus"
        fake_real.source_id = "badstatus"
        fake_real.display_name = "Bad Status"
        fake_real.display_badge = "Reference"
        fake_real.search = lambda q: [{"title": "Real hit", "snippet": "x",
                                       "url": "", "badge": "Reference",
                                       "detail": "", "demo": False}]
        fake_real.status = _boom
        fake_empty = PluginBase({"name": "Bad Status 2", "badge": "Reference"},
                                {"base_dir": BASE_DIR, "demo_fallback": True})
        fake_empty.id = "badstatus2"
        fake_empty.source_id = "badstatus2"
        fake_empty.display_name = "Bad Status 2"
        fake_empty.display_badge = "Reference"
        fake_empty.search = lambda q: []
        fake_empty.status = _boom
        fake_nondict = PluginBase({"name": "Bad Status 3", "badge": "Reference"},
                                  {"base_dir": BASE_DIR, "demo_fallback": True})
        fake_nondict.id = "badstatus3"
        fake_nondict.source_id = "badstatus3"
        fake_nondict.display_name = "Bad Status 3"
        fake_nondict.display_badge = "Reference"
        fake_nondict.search = lambda q: []
        fake_nondict.status = lambda: "up"  # not a dict
        hub.plugins.extend([fake_real, fake_empty, fake_nondict])
        # Round 2 cache: the test mutates hub.plugins directly (bypassing
        # _apply_config, which clears the cache), so clear it here or
        # the cached "tourniquet" result from before these plug-ins
        # existed is returned and the new groups are missing.
        hub.clear_search_cache()
        data = hub.search("tourniquet")
        groups = {g["source_id"]: g for g in data["groups"]}
        check("real results survive a failing status()",
              groups["badstatus"]["available"] is True)
        check("empty results + failing status() marks source down",
              groups["badstatus2"]["available"] is False
              and "status error" in groups["badstatus2"]["note"])
        check("non-dict status() is handled, not fatal",
              groups["badstatus3"]["available"] is False
              and "bad status" in groups["badstatus3"]["note"])
        code, _ = get(base, "/api/search?q=tourniquet")
        check("HTTP search still 200 with failing-status plug-ins",
              code == 200, f"got {code}")
        hub.plugins = [p for p in hub.plugins
                       if getattr(p, "source_id", "") not in
                       ("badstatus", "badstatus2", "badstatus3")]

        # 12. Recoll parser + config clamps.
        rp_clamp = recoll_plugin.Plugin(
            {"timeout_seconds": 0, "max_results": -5},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        check("recoll timeout clamped to >= 1", rp_clamp.timeout == 1)
        check("recoll max_results clamped to >= 1", rp_clamp.max_results == 1)
        rp = recoll_plugin.Plugin({}, {"base_dir": BASE_DIR, "demo_fallback": False})
        text = ("file:///C:/Library/FieldManuals/fm-3-05-70.pdf\n"
                "Survival manual abstract here.\n\n"
                "Just a snippet line with no URL.\nMore snippet text.\n\n"
                "file:///C:/Library/FieldManuals/tc-4-02-1.pdf\nTCCC abstract.")
        parsed = rp._parse_recollq(text)
        check("recoll parser keeps real file:// blocks", len(parsed) == 2,
              f"got {len(parsed)}")
        check("recoll parser drops snippet-only blocks",
              all(p["url"].startswith("file://") for p in parsed))
        check("recoll path check accepts a Windows path",
              recoll_plugin.Plugin._looks_like_path("C:\\Docs\\file.pdf") is True)
        check("recoll path check rejects plain text",
              recoll_plugin.Plugin._looks_like_path("hello world") is False)
        # The real recollq -t -A format is line-based with NO blank
        # lines (audit 2026-11-20): the old parser split on "\n\n"
        # and returned zero results for it. This sample mirrors the
        # live output (MIME header, ABSTRACT block, next header).
        real_out = (
            "Recoll query: Query((tourniquet))\n"
            "230 results\n"
            "text/html\t[file:///C:/Library/FieldManuals/EPUB/Medical & TCCC/FM 8-10-4 (1990-11) Medical Platoon.epub]\t[ch013.xhtml]\t32307\tbytes\t\n"
            "ABSTRACT\n"
            "Cut clothing around bandages, tourniquets, and splints.\n"
            "/ABSTRACT\n"
            "application/pdf\t[file:///C:/Library/FieldManuals/PDF/Doctrine & Field Manuals/Small-Unit Tactics/ATP 3-06.11 (2024-09) BRIGADE COMBAT TEAM URBAN OPERATIONS.pdf]\t\t12345\tbytes\t\n"
            "ABSTRACT\n"
            "Urban operations tourniquet application.\n"
            "/ABSTRACT\n"
        )
        parsed_real = rp._parse_recollq(real_out)
        check("recoll parser handles the real -t -A format",
              len(parsed_real) == 2, f"got {len(parsed_real)}")
        check("recoll parser extracts the PDF result",
              any(p["title"].startswith("ATP 3 06.11") for p in parsed_real),
              f"got {[p['title'] for p in parsed_real]}")
        check("recoll parser keeps the abstract as the snippet",
              any("tourniquet application" in p["snippet"] for p in parsed_real),
              f"got {[p['snippet'] for p in parsed_real]}")
        # -n must come before -q: a trailing "-n 3" is absorbed into
        # the query and recollq returns everything. The command the
        # plug-in builds must have -n first.
        import subprocess as _sp
        _seen = {}
        _real_run = _sp.run
        def _cap(cmd, **kw):
            _seen["cmd"] = list(cmd)
            class _P:
                returncode = 0
                stdout = ""
            return _P()
        _sp.run = _cap
        try:
            rp._live_search("tourniquet")
        except Exception:
            pass
        finally:
            _sp.run = _real_run
        _cmd = _seen.get("cmd", [])
        check("recoll -n comes before -q in the command",
              "-n" in _cmd and "-q" in _cmd and _cmd.index("-n") < _cmd.index("-q"),
              f"got {_cmd}")
        # EPUB/MD results prefer the PDF sibling (2026-11-20): a
        # browser downloads an EPUB instead of opening it, so the
        # manual must link its PDF copy when one sits next to it.
        _man_dir = os.path.join(tmp, "manuals")
        os.makedirs(_man_dir, exist_ok=True)
        _stem = os.path.join(_man_dir, "FM 8-10-4 Test Manual")
        open(_stem + ".epub", "wb").close()
        open(_stem + ".pdf", "wb").close()
        _res = rp._result_for(
            "file://" + _stem.replace(os.sep, "/") + ".epub", "snippet")
        check("recoll EPUB result links the PDF sibling",
              _res["url"].endswith(".pdf") and "Test Manual" in _res["title"],
              f"got {_res['url']}")
        check("recoll EPUB result detail is the PDF path",
              _res["detail"].endswith(".pdf"), f"got {_res['detail']}")
        _md = os.path.join(_man_dir, "Lonely Note")
        open(_md + ".md", "wb").close()
        _res2 = rp._result_for(
            "file://" + _md.replace(os.sep, "/") + ".md", "snippet")
        check("recoll result without a PDF sibling keeps its file",
              _res2["url"].endswith(".md"), f"got {_res2['url']}")
        # Format-dir twin (2026-11-20): the vault keeps PDF/EPUB/MD
        # as sibling top-level dirs with identical relative paths, so
        # an EPUB under EPUB/<rel> has its PDF under PDF/<rel>.
        _vault = os.path.join(tmp, "FieldManuals")
        _epub_sub = os.path.join(_vault, "EPUB", "Cat One")
        _pdf_sub = os.path.join(_vault, "PDF", "Cat One")
        os.makedirs(_epub_sub, exist_ok=True)
        os.makedirs(_pdf_sub, exist_ok=True)
        _twin_epub = os.path.join(_epub_sub, "FM 1-2 Twin Manual.epub")
        _twin_pdf = os.path.join(_pdf_sub, "FM 1-2 Twin Manual.pdf")
        open(_twin_epub, "wb").close()
        open(_twin_pdf, "wb").close()
        _orig_roots = rp.library_roots
        rp.library_roots = lambda: {"manuals": _vault}
        try:
            _res3 = rp._result_for(
                "file://" + _twin_epub.replace(os.sep, "/"), "snippet", page=8)
            _dated_pdf = os.path.join(_pdf_sub, "Test Manual (2024-09).pdf")
            open(_dated_pdf, "wb").close()
            _indexed_path = _dated_pdf.replace(os.sep, "/").replace("(", "%28").replace(")", "%29")
            paged = rp._parse_recollq(
                f"application/pdf\t[file://{_indexed_path}]"
                "\t[Test Manual]\t123\tbytes\n"
                "SNIPPETS\n0 : Position unavailable.\n12 : The matching passage.\n/SNIPPETS\n"
            )[0]
        finally:
            rp.library_roots = _orig_roots
        check("recoll EPUB result links the format-dir PDF twin",
              _res3["url"].endswith("FM%201-2%20Twin%20Manual.pdf")
              or _res3["url"].endswith("FM 1-2 Twin Manual.pdf"),
              f"got {_res3['url']}")
        check("recoll EPUB twin detail is the PDF path",
              _res3["detail"].endswith(".pdf"), f"got {_res3['detail']}")
        check("Recoll opens a matching PDF at its indexed page",
              paged.get("page") == 12 and paged.get("pdf_url", "").endswith(".pdf#page=12")
              and paged["snippet"] == "The matching passage.")
        check("Recoll exposes an explicit filename date label", paged.get("date_label") == "2024-09")
        check("Recoll EPUB page is never applied to the PDF twin",
              "page" not in _res3 and _res3.get("pdf_url", "").endswith(".pdf"))

        # 13. Maps plug-in tolerates bad gazetteer rows + bad templates.
        gz = os.path.join(tmp, "bad-gazetteer.json")
        with open(gz, "w", encoding="utf-8") as fh:
            json.dump([
                "a stray string",
                {"name": None, "type": "Town", "lat": 42.0, "lon": -71.0},
                {"name": "Nowhere", "type": "Town", "lat": 0, "lon": 0},
                {"name": "Testville", "type": "Town", "lat": 42.5,
                 "lon": -71.5, "county": "Test", "aliases": ""},
            ], fh)
        mp = maps_plugin.Plugin(
            {"gazetteer": gz,
             "viewer_url_template": "http://x/{lat}/{lon}/{unknown}"},
            {"base_dir": BASE_DIR, "demo_fallback": True})
        res = mp.search("testville")
        check("maps skips bad gazetteer rows",
              len(res) == 1 and res[0]["title"] == "Testville",
              f"got {len(res)}")
        check("maps survives a bad viewer template", res[0]["url"] == "")
        check("maps status counts only good rows",
              "1 places" in mp.status()["detail"], mp.status()["detail"])

        # 14. My Files skips files over 5 MB.
        mf_dir = os.path.join(tmp, "myfiles")
        os.makedirs(mf_dir)
        with open(os.path.join(mf_dir, "small.txt"), "w", encoding="utf-8") as fh:
            fh.write("needle in a small file\n")
        with open(os.path.join(mf_dir, "big.txt"), "w", encoding="utf-8") as fh:
            fh.write("needle " + "x" * (6 * 1024 * 1024))
        mfp = myfiles_plugin.Plugin({"folder": mf_dir},
                                    {"base_dir": BASE_DIR, "demo_fallback": True})
        res = mfp.search("needle")
        check("myfiles skips files over 5 MB",
              len(res) == 1 and res[0]["title"] == "small.txt",
              f"got {[r['title'] for r in res]}")

        # 15. Kiwix parser skips protocol-relative links.
        parser = kiwix_plugin._SearchPageParser()
        parser.feed('<html><body><a href="//cdn.example.com/x">CDN</a>'
                    '<a href="/wikipedia_en_all_nopic/A/Tourniquet">Tourniquet</a>'
                    ' tail text</body></html>')
        check("kiwix parser skips protocol-relative links",
              len(parser.results) == 1
              and parser.results[0]["title"] == "Tourniquet",
              f"got {len(parser.results)}")

        # 16. Oversized body + very long query.
        try:
            post(base, "/api/sources",
                 {"name": "X" * 70000, "plugin": "myfiles"})
            check("oversized POST body rejected", False, "got 2xx")
        except Exception as exc:  # urllib raises HTTPError on 413
            check("oversized POST body rejected", "413" in str(exc), str(exc))
        code, _ = get(base, "/api/search?q=" + "x" * 600)
        check("very long query returns 200 (truncated)", code == 200,
              f"got {code}")

        # 17. Status cache: consistent, and invalidated by a new source.
        code, body = get(base, "/api/status")
        data1 = json.loads(body)
        code, body = get(base, "/api/status")
        data2 = json.loads(body)
        check("status cache returns consistent data",
              len(data1["sources"]) == len(data2["sources"]) == 8,
              f"got {len(data1['sources'])} / {len(data2['sources'])}")
        check("status shows the source added in section 10",
              any(s["id"] == "my-notes" for s in data1["sources"]))

        # 18. Shipped config defaults demo fallback OFF (round 4 audit).
        shipped = json.load(open(os.path.join(BASE_DIR, "config.json")))
        check("shipped config defaults demo fallback OFF",
              shipped.get("demo_fallback") is False)
        saved = json.loads(post(base, "/api/hotspot", {"sources": ["maps"], "file_roots": []})[1])
        with open(config_path, encoding="utf-8") as fh:
            stored_policy = json.load(fh)["hotspot"]
        check("sharing settings persist only the selected sources",
              [s["id"] for s in saved["sources"] if s["shared"]] == ["maps"]
              and stored_policy == {"sources": ["maps"], "file_roots": []})
        try:
            post(base, "/api/hotspot", {"sources": ["myfiles"], "file_roots": []})
            check("sharing settings reject My Files", False)
        except urllib.error.HTTPError as exc:
            check("sharing settings reject My Files", exc.code == 400)
        post(base, "/api/hotspot", {"sources": [], "file_roots": []})
        coords = json.loads(get(base, "/api/search?q=42.2%2C-71.0")[1])
        radio = json.loads(get(base, "/api/search?q=162.475+MHz")[1])
        check("coordinates and frequency lookups skip unrelated sources",
              len(coords["groups"]) == len(radio["groups"]) == 1
              and coords["groups"][0]["results"][0]["url"].startswith("/map?lat=42.2")
              and all(r["frequency_mhz"] == "162.475" for r in radio["groups"][0]["results"])
              and bool(radio["groups"][0]["results"]))

        # 19. Kiwix proxy: result links are hub-relative and the hub
        # relays article pages (audit flaw #3).
        from http.server import BaseHTTPRequestHandler

        class FakeKiwix(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                # kiwix-serve decodes the path before routing, so the
                # fake does the same — an encoded API path
                # (/%63atalog/…) must still reach the catalog branch.
                path = urllib.parse.unquote(self.path)
                if path.startswith("/catalog/"):
                    body = b'<?xml version="1.0"?><feed>catalog</feed>'
                elif path.startswith("/suggest"):
                    body = b'[{"title": "Tourniquet"}]'
                elif path.startswith("/skin/"):
                    body = b'body { color: black; }'
                elif path.startswith("/viewer"):
                    body = b'<html><body>viewer</body></html>'
                elif path == "/":
                    body = b'<html><body>library</body></html>'
                elif path.startswith("/search"):
                    body = (b'<html><body><a href="/wikipedia_en_all_nopic/A/Tourniquet">'
                            b'Tourniquet</a> stops bleeding</body></html>')
                elif path.startswith("/wikipedia_en_all_nopic/A/Tourniquet"):
                    body = (b'<html><body><h1>Tourniquet</h1>'
                            b'<div class="mw-parser-output"><p>Sample lead paragraph from the installed reference archive. '
                            b'This article is used to check local search citations while testing offline.</p></div>'
                            b'<script>document.title="pwned"</script>'
                            b'<a href="/wikipedia_en_all_nopic/A/Other">Other</a>'
                            b"<form action='/search'><input name='pattern'></form>"
                            b'</body></html>')
                    if getattr(self.server, "second_reader", False):
                        body = body.replace(b"Tourniquet</h1>", b"Second reader article</h1>")
                else:
                    self.send_error(404, "not found")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeKiwix)
        fake_port = fake.server_address[1]
        fake_thread = threading.Thread(target=fake.serve_forever, daemon=True)
        fake_thread.start()
        kiwix_plugin_inst = next(
            p for p in hub.plugins if getattr(p, "kind", "") == "kiwix")
        kiwix_plugin_inst.base_url = f"http://127.0.0.1:{fake_port}"
        res = kiwix_plugin_inst.search("tourniquet")
        check("kiwix live results use hub-relative /kiwix/ URLs",
              len(res) == 1 and res[0]["url"].startswith("/kiwix/"),
              f"got {[r.get('url') for r in res]}")
        code, body = get(base, "/kiwix/wikipedia_en_all_nopic/A/Tourniquet")
        text = body.decode("utf-8")
        check("hub proxies kiwix article pages", code == 200
              and "Tourniquet" in text, f"got {code}")
        check("proxied article links stay inside /kiwix/",
              'href="/kiwix/wikipedia_en_all_nopic/A/Other"' in text)
        check("proxied reader forms submit to Kiwix instead of the hub root",
              "action='/kiwix/search'" in text)
        # Audit #6: proxied article HTML carries the same sandbox CSP
        # _write_document uses for served HTML files, so a script in
        # installed ZIM content cannot run as the hub origin.
        with urllib.request.urlopen(
                base + "/kiwix/wikipedia_en_all_nopic/A/Tourniquet",
                timeout=10) as reply:
            csp = reply.headers.get("Content-Security-Policy", "")
            nosniff = reply.headers.get("X-Content-Type-Options", "")
            page = reply.read()
            check("proxied article HTML carries the sandbox CSP",
                  csp.startswith("sandbox;") and nosniff == "nosniff"
                  and b"<script>" in page,
                  f"got CSP={csp!r} nosniff={nosniff!r}")
        # Audit #7: the proxy allowlists content fetches only — the
        # kiwix-serve API (catalog, search, suggest, skin, viewer,
        # library root) is not reachable through it. The subpath is
        # unquoted before the check, so an encoded first segment
        # (/%63atalog/…) cannot slip past it — kiwix-serve decodes
        # the path before routing, so the check must see the same
        # decoded form. (Spec review, 2026-11-23.)
        for _api_path in ("/kiwix/catalog/v2/entries",
                          "/kiwix/search?pattern=a",
                          "/kiwix/suggest?pattern=a",
                          "/kiwix/skin/test.css",
                          "/kiwix/viewer",
                          "/kiwix/",
                          "/kiwix/%63atalog/v2/entries"):
            try:
                get(base, _api_path)
                check(f"proxy denies kiwix API path {_api_path}", False)
            except urllib.error.HTTPError as exc:
                check(f"proxy denies kiwix API path {_api_path}",
                      exc.code == 404, f"got {exc.code}")
        code, body = get(base, "/kiwix/wikipedia_en_all_nopic/A/Tourniquet")
        check("proxy still serves article content fetches",
              code == 200 and b"Tourniquet" in body, f"got {code}")
        # Audit #8: the kiwix proxy is capped by the download slots
        # like /files/ is, so a flood of large-article fetches
        # cannot starve the owner's downloads.
        dl_slots = getattr(hub, "_download_slots", None)
        check("kiwix proxy is capped by the download slots",
              dl_slots is not None)
        if dl_slots is not None:
            for _ in range(4):
                dl_slots.acquire()
            try:
                get(base, "/kiwix/wikipedia_en_all_nopic/A/Tourniquet")
                check("proxied article past the download cap is 503", False)
            except urllib.error.HTTPError as exc:
                check("proxied article past the download cap is 503",
                      exc.code == 503, f"got {exc.code}")
            finally:
                for _ in range(4):
                    dl_slots.release()
            code, body = get(base, "/kiwix/wikipedia_en_all_nopic/A/Tourniquet")
            check("proxied article works again once a slot frees",
                  code == 200 and b"Tourniquet" in body, f"got {code}")
        check_kiwix_proxy_slots(tmp, f"http://127.0.0.1:{fake_port}")
        with ThreadingHTTPServer(("127.0.0.1", 0), FakeKiwix) as second:
            second.second_reader = True
            worker = threading.Thread(target=second.serve_forever, daemon=True)
            worker.start()
            reader = kiwix_plugin.Plugin({"base_url": f"http://127.0.0.1:{second.server_address[1]}"}, {})
            reader.source_id = "second-reader"
            hub.plugins.append(reader)
            try:
                data = json.loads(get(base, "/api/search?q=tourniquet&source=second-reader&fresh=1")[1])
                article = data["groups"][0]["results"][0]["url"]
                code, body = get(base, article)
                check("second Kiwix reader opens its own articles and search forms",
                      code == 200 and article.startswith("/kiwix-readers/second-reader/")
                      and b"Second reader article" in body
                      and b"action='/kiwix-readers/second-reader/search'" in body)
                check("article Best match cites the reader that served its lead",
                      data.get("answer", {}).get("url") == article
                      and data.get("answer", {}).get("text", "").startswith("Sample lead paragraph"))
            finally:
                hub.plugins.remove(reader)
                second.shutdown()
                worker.join()
        fake.shutdown()
        fake.server_close()  # actually close the port, or the proxy's
        # connection succeeds into the backlog and waits out its timeout
        try:
            code, body = get(base, "/kiwix/wikipedia_en_all_nopic/A/Tourniquet")
            check("proxy reports 502 when kiwix-serve is down", False,
                  f"got {code}")
        except urllib.error.HTTPError as exc:  # urlopen raises on 502
            check("proxy reports 502 when kiwix-serve is down",
                  exc.code == 502 and json.load(exc)["error"] == "kiwix-serve not reachable",
                  f"got {exc.code}")
        # Kiwix down: a proxied article fetch shows a recovery card
        # instead of a raw upstream error. (An article URL, not the
        # library root — the proxy allowlist (audit #7) denies the
        # root with a 404, so the outage path is exercised through a
        # content fetch.)
        request = urllib.request.Request(
            base + "/kiwix/wikipedia_en_all_nopic/A/Tourniquet",
            headers={"Accept": "text/html"})
        try:
            urllib.request.urlopen(request, timeout=10)
            check("Kiwix browser outage offers recovery links", False, "got 2xx")
        except urllib.error.HTTPError as exc:
            body = exc.read()
            check("Kiwix browser outage offers recovery links",
                  exc.code == 502 and b"Kiwix reader unavailable" in body
                  and b'href="/?view=settings"' in body)

        # 20. Recoll query passes -A so snippets come back (audit flaw #4).
        captured = {}
        real_run = subprocess.run

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd

            class P:
                returncode = 0
                stdout = ("file:///C:/Library/FieldManuals/fm.pdf\n"
                          "Abstract line here.\n")
            return P()

        subprocess.run = fake_run
        try:
            rp2 = recoll_plugin.Plugin(
                {}, {"base_dir": BASE_DIR, "demo_fallback": False})
            out = rp2.search("tourniquet")
        finally:
            subprocess.run = real_run
        check("recoll query passes -A for snippets",
              "-A" in captured.get("cmd", []), str(captured.get("cmd")))
        check("recoll -A results carry the abstract as snippet",
              len(out) == 1 and "Abstract line" in out[0]["snippet"],
              f"got {out}")

        # 21. Serving mode: remote clients get file names, not the
        # laptop's tree (audit flaw #7, round 5); config saves are
        # atomic (audit flaw #14).
        from hub import sanitize_for_remote, sanitize_status_for_remote
        fake_result = {
            "query": "tourniquet",
            "groups": [
                {"source_id": "recoll", "results": [
                    {"title": "fm.pdf", "snippet": "x",
                     "url": "file:///C:/Library/FieldManuals/fm.pdf",
                     "badge": "Manual",
                     "detail": "C:\\Library\\FieldManuals\\fm.pdf",
                     "demo": False}]},
                {"source_id": "kiwix", "results": [
                    {"title": "Tourniquet", "snippet": "x",
                     "url": "/kiwix/wikipedia_en_all_nopic/A/Tourniquet",
                     "badge": "Reference", "detail": "wikipedia_en_all_nopic",
                     "demo": False}]},
            ],
        }
        clean = sanitize_for_remote(fake_result)
        rec = clean["groups"][0]["results"][0]
        kiw = clean["groups"][1]["results"][0]
        check("sanitiser drops file-path result URLs for remote clients",
              rec["url"] == "", f"got {rec['url']!r}")
        check("sanitiser reduces detail paths to file names",
              rec["detail"] == "fm.pdf", f"got {rec['detail']!r}")
        check("sanitiser keeps hub-relative /kiwix/ URLs",
              kiw["url"].startswith("/kiwix/"), f"got {kiw['url']!r}")
        check("sanitiser does not mutate the hub's own results",
              fake_result["groups"][0]["results"][0]["url"].startswith("file:///"))
        # Security audit 2026-11-20:
        #  3f — a /map?lat=... URL has "." in its coordinates and was
        #  wrongly blanked for remote clients (the phone's place
        #  results lost their map link).
        from hub import _looks_like_file_path
        check("sanitiser keeps /map viewer URLs for remote clients",
              _looks_like_file_path("/map?lat=42.2215&lon=-71.0015&zoom=14") is False)
        check("sanitiser keeps /files/ URLs for remote clients",
              _looks_like_file_path("/files/manuals/EPUB/fm-3-05-70.epub") is False)
        check("sanitiser still blanks real file paths",
              _looks_like_file_path("file:///C:/Library/FieldManuals/fm.pdf") is True
              and _looks_like_file_path("C:\\Library\\FieldManuals\\fm.pdf") is True)
        #  F19 — My Files snippets are the owner's own file contents
        #  and must not reach a hotspot client.
        fake_myfiles = {
            "query": "notes",
            "groups": [
                {"source_id": "myfiles", "results": [
                    {"title": "private-notes.md",
                     "snippet": "Some private notes from the owner.",
                     "url": "C:\\Library\\MyFiles\\private-notes.md",
                     "badge": "My Files",
                     "detail": "private-notes.md",
                     "demo": False}]},
            ],
        }
        clean_mf = sanitize_for_remote(fake_myfiles)
        check("sanitiser blanks My Files snippets for remote clients",
              clean_mf["groups"][0]["results"][0]["snippet"] == "",
              f"got {clean_mf['groups'][0]['results'][0]['snippet']!r}")
        #  3c — the group note carries the plug-in status detail when
        #  a source returns no results; it must not leak a path.
        fake_note = {
            "query": "zzzz",
            "groups": [
                {"source_id": "myfiles", "results": [],
                 "note": "50 files in C:\\Library\\MyFiles"},
            ],
        }
        clean_note = sanitize_for_remote(fake_note)
        check("sanitiser strips paths from group notes",
              "C:" not in clean_note["groups"][0]["note"],
              clean_note["groups"][0]["note"])
        #  3b — a Recoll result with no abstract falls back to a
        #  snippet; it must be the file name, not the absolute path.
        rp2 = recoll_plugin.Plugin({}, {"base_dir": BASE_DIR, "demo_fallback": False})
        r2 = rp2._result_for("file:///C:/Library/FieldManuals/PDF/ATP 3-06.11.pdf", "")
        check("recoll snippet fallback is the file name, not the path",
              r2["snippet"] == "Document: ATP 3-06.11.pdf",
              f"got {r2['snippet']!r}")
        clean_status = sanitize_status_for_remote(
            {"sources": [{"id": "myfiles", "available": True,
                          "detail": "3 files in C:\\Library\\docs"}],
             "library": {}})
        check("sanitiser strips paths from status details",
              "C:" not in clean_status["sources"][0]["detail"],
              clean_status["sources"][0]["detail"])
        # Atomic save_config: valid JSON afterwards, no temp file left.
        tmp_cfg = os.path.join(tmp, "atomic-config.json")
        shutil.copy(config_path, tmp_cfg)
        hub_atomic = Hub(tmp_cfg)
        hub_atomic.config["port"] = 8899
        hub_atomic.save_config()
        check("atomic save_config leaves valid JSON",
              json.load(open(tmp_cfg))["port"] == 8899)
        check("atomic save_config leaves no temp file behind",
              not os.path.exists(tmp_cfg + ".tmp"))

        # 22. Map viewer + tiles routes (audit flaw #11, round 5).
        code, body = get(base, "/map")
        text = body.decode("utf-8")
        check("map viewer loads (200)", code == 200, f"got {code}")
        check("map viewer uses vendored MapLibre + pmtiles",
              "vendor/maplibre-gl.js" in text and "vendor/pmtiles.js" in text)
        check("map viewer reads and applies the URL style during initialization",
              'params.get("style")' in text and 'style: makeStyle(currentStyle)' in text)
        check("map viewer glyphs are local, not an external URL",
              "fonts.openmaptiles.org" not in text
              and "/static/vendor/glyphs/" in text)
        check("map asset status uses plain text",
              'basemapStatus.textContent = message' in text
              and '"/api/maps/availability?"' in text)
        check("map page escapes the go-to input in showStatus",
              'esc(t)' in text, "no esc(t) in map.html")
        check("map page defines an HTML escaper",
              'function esc(s)' in text, "no esc() in map.html")
        code, body = get(base, "/static/vendor/maplibre-gl.js")
        check("vendored MapLibre JS serves (200)", code == 200
              and b"MapLibre GL JS" in body, f"got {code}")
        # Glyph PBFs are binary and are not in the repo (see README:
        # "Map glyphs"); a fresh clone has no glyph files. Skip the
        # check rather than failing when the file is absent — the map
        # still works, labels just don't render.
        try:
            code, body = get(base, "/static/vendor/glyphs/Noto%20Sans%20Regular/0-255.pbf")
            check("vendored glyph PBF serves (200)", code == 200 and len(body) > 1000,
                  f"got {code} {len(body)}")
        except Exception as exc:  # urllib raises HTTPError on 404
            print("SKIP vendored glyph PBF serves (200) — glyph files not vendored: " + str(exc))
        try:
            get(base, "/static/vendor/../hub.py")
            check("static route blocks path traversal", False, "got 2xx")
        except Exception as exc:  # urllib raises HTTPError on 404
            check("static route blocks path traversal", "404" in str(exc), str(exc))
        # No extract yet: /tiles 404s instead of failing silently.
        try:
            get(base, "/tiles/ne.pmtiles")
            check("tiles 404s with no extract", False, "got 2xx")
        except Exception as exc:  # urllib raises HTTPError on 404
            check("tiles 404s with no extract", "404" in str(exc), str(exc))
        availability_path = "/api/maps/availability?src=/tiles/ne.pmtiles"
        check("map availability reports absent assets",
              json.loads(get(base, availability_path)[1]) ==
              {"vector": False, "topo": False, "trex": False})
        # With an extract in maps_dir: full GET + Range request.
        tiles_dir = os.path.join(tmp, "maps")
        os.makedirs(tiles_dir)
        fake_tiles = os.path.join(tiles_dir, "ne.pmtiles")
        payload = bytes(range(256)) * 4  # 1024 bytes of known content
        with open(fake_tiles, "wb") as fh:
            fh.write(payload)
        hub.config["maps_dir"] = tiles_dir
        check("map availability reports an installed PMTiles archive",
              json.loads(get(base, availability_path)[1])["vector"] is True)
        code, body = get(base, "/tiles/ne.pmtiles")
        check("tiles serves the extract (200, full bytes)",
              code == 200 and body == payload, f"got {code} {len(body)}")
        req = urllib.request.Request(
            base + "/tiles/ne.pmtiles",
            headers={"Range": "bytes=100-199"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            check("tiles honours Range requests (206 + Content-Range)",
                  resp.status == 206
                  and resp.headers.get("Content-Range") == "bytes 100-199/1024"
                  and resp.read() == payload[100:200],
                  f"got {resp.status} {resp.headers.get('Content-Range')}")
        oversized = urllib.request.Request(
            base + "/tiles/ne.pmtiles", headers={"Range": "bytes=0-16383"})
        with urllib.request.urlopen(oversized, timeout=10) as resp:
            check("short PMTiles archive clamps the requested range to EOF",
                  resp.status == 206 and resp.headers.get("Content-Range") == "bytes 0-1023/1024"
                  and resp.read() == payload)
        unsatisfiable = urllib.request.Request(
            base + "/tiles/ne.pmtiles", headers={"Range": "bytes=9999-"})
        try:
            urllib.request.urlopen(unsatisfiable, timeout=2)
            check("unsatisfiable tile ranges return a complete 416", False, "got 2xx")
        except urllib.error.HTTPError as exc:
            check("unsatisfiable tile ranges return a complete 416",
                  exc.code == 416 and exc.headers.get("Content-Length") == "0"
                  and exc.read() == b"")
        # Place results now link into the hub-relative viewer.
        # (Quad results are excluded here: a quad with no bbox yet
        # has no centre to point the viewer at — see section 25.)
        code, body = get(base, "/api/search?q=braintree")
        data = json.loads(body)
        maps = {g["source_id"]: g for g in data["groups"]}["maps"]
        places = [r for r in maps["results"] if "topo quad" not in r["title"]]
        check("place results link to the hub-relative viewer",
              len(places) >= 2
              and all(r["url"].startswith("/map?lat=") for r in places),
              f"got {[r['url'] for r in places]}")
        place_pdf = next((r for r in places if r.get("pdf_url")), {})
        check("missing GeoPDF does not remove a place's map link",
              place_pdf.get("pdf_available") is False and place_pdf["url"].startswith("/map?"))
        if place_pdf:
            quads_dir = os.path.join(tiles_dir, "quads")
            os.makedirs(quads_dir)
            filename = urllib.parse.unquote(place_pdf["pdf_url"].rsplit("/", 1)[-1])
            with open(os.path.join(quads_dir, filename), "wb") as fh:
                fh.write(b"%PDF-")
            _, body = get(base, "/api/search?q=braintree")
            maps = next(g for g in json.loads(body)["groups"] if g["source_id"] == "maps")
            check("GeoPDF availability refreshes on a cached search",
                  any(r.get("pdf_url") == place_pdf["pdf_url"] and r.get("pdf_available") is True
                      for r in maps["results"]))

        old_roots = hub._library_roots_cache
        hub._library_roots_cache = {"audit": tmp}
        try:
            with open(os.path.join(tmp, "reference%20.html"), "wb") as fh:
                fh.write(b"<h1>Offline reference</h1>")
            with urllib.request.urlopen(base + "/files/audit/reference%2520.html", timeout=10) as resp:
                check("library HTML links decode once and serve in a sandbox",
                      resp.read() == b"<h1>Offline reference</h1>"
                      and resp.headers.get("Content-Security-Policy", "").startswith("sandbox;"))
            with open(os.path.join(tmp, "reference-界.pdf"), "wb") as fh:
                fh.write(b"%PDF-")
            with urllib.request.urlopen(base + "/files/audit/reference-%E7%95%8C.pdf", timeout=10) as resp:
                check("library PDFs with Unicode names open inline",
                      resp.read() == b"%PDF-"
                      and "filename*=UTF-8''reference-%E7%95%8C.pdf" in
                      resp.headers.get("Content-Disposition", ""))
        finally:
            hub._library_roots_cache = old_roots

        # 23. Frequencies plug-in (round 8, GAP_LIST item 9).
        fp = freq_plugin.Plugin(
            {"data": "fixtures/frequencies.json"},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        res = fp.search("noaa")
        check("frequencies finds the seven NOAA channels",
              len(res) == 7 and all(r["badge"] == "Radio" for r in res),
              f"got {len(res)}")
        res = fp.search("162.475")
        check("frequencies finds Boston NOAA on 162.475",
              len(res) == 1 and "KHB35" in res[0]["snippet"],
              f"got {[r['title'] for r in res]}")
        res = fp.search("146.52")
        # The 2m national calling frequency is a real entry now (audit
        # 2026-11-20): the old fixture had a SAMPLE row here instead.
        check("frequency normalisation: 146.52 matches 146.520",
              len(res) == 1 and "146.520" in res[0]["title"],
              f"got {[r['title'] for r in res]}")
        res = fp.search("repeater")
        # The fixture is all real entries now (91, 0 samples): a
        # "repeater" search returns real repeaters, none SAMPLE.
        check("frequencies repeater search returns real entries",
              len(res) >= 1 and all("SAMPLE" not in r["detail"] for r in res),
              f"got {len(res)}")
        check("frequencies status counts NOAA vs repeaters",
              "7 NOAA" in fp.status()["detail"]
              and "84 repeaters" in fp.status()["detail"],
              fp.status()["detail"])
        bad_freq = os.path.join(tmp, "bad-frequencies.json")
        with open(bad_freq, "w", encoding="utf-8") as fh:
            json.dump({"entries": [
                "a stray string",
                {"name": "", "kind": "repeater", "frequency_mhz": 146.52},
                {"name": "No Freq", "kind": "repeater"},
                {"name": "Zero Freq", "kind": "repeater", "frequency_mhz": 0},
                {"name": "Nonfinite Freq", "kind": "repeater", "frequency_mhz": "NaN"},
                {"name": "Good Row", "kind": "repeater",
                 "frequency_mhz": 146.52, "location": "Test",
                 "sample": True},
                {"name": "Precise Row", "kind": "repeater", "frequency_mhz": 146.5235},
            ]}, fh)
        fp_bad = freq_plugin.Plugin(
            {"data": bad_freq}, {"base_dir": BASE_DIR, "demo_fallback": False})
        res = fp_bad.search("146.52")
        check("frequencies skips bad rows",
              len(res) == 1 and res[0]["title"] == "Good Row" and
              fp_bad.status()["detail"].startswith("2 frequencies"),
              f"got {[r['title'] for r in res]}")
        precise = fp_bad.search("146.5235 MHz")
        check("exact radio search keeps sub-kHz precision for tuning",
              len(precise) == 1 and precise[0]["frequency_mhz"] == "146.5235")
        fp_missing = freq_plugin.Plugin(
            {"data": "does-not-exist.json"},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        check("frequencies missing file searches empty",
              fp_missing.search("noaa") == [])
        check("frequencies missing file reports unavailable",
              fp_missing.status()["available"] is False)

        # 24. One search reaches every configured source (round 8):
        # the hub fans a query out to all enabled sources in
        # config.json — no source is silently left out of a search.
        code, body = get(base, "/api/search?q=water")
        data = json.loads(body)
        shipped = json.load(open(os.path.join(BASE_DIR, "config.json")))
        enabled_ids = {s["id"] for s in shipped["sources"]
                       if s.get("enabled", True)}
        got_ids = {g["source_id"] for g in data["groups"]}
        check("one search returns a group for every enabled source",
              enabled_ids <= got_ids, f"missing {enabled_ids - got_ids}")
        check("frequencies source answers the fan-out",
              any(g["source_id"] == "frequencies" for g in data["groups"]))
        code, body = get(base, "/api/search?q=noaa")
        data = json.loads(body)
        freq = {g["source_id"]: g for g in data["groups"]}["frequencies"]
        check("one search reaches the frequencies source (noaa)",
              len(freq["results"]) == 7, f"got {len(freq['results'])}")

        # 25. USGS quad index wired into Maps (round 8, GAP_LIST item 2).
        import urllib.parse as _urlparse
        code, body = get(base, "/api/search?q="
                         + _urlparse.quote("braintree quad"))
        data = json.loads(body)
        maps = {g["source_id"]: g for g in data["groups"]}["maps"]
        # No USGS quad is named "Braintree" — Braintree is covered by
        # the Blue Hills quad. The query resolves the place to its
        # covering quad (audit 2026-11-20).
        check("quad name search returns the Braintree quad",
              any("Blue Hills (USGS topo quad)" in r["title"]
                  for r in maps["results"]),
              f"got {[r['title'] for r in maps['results']]}")
        # The real fixture has no null-bbox quads (all 369 have bboxes),
        # so the "bbox pending download" behaviour is tested below with
        # a synthetic quad file instead of against the live index.
        check("quad name search returns a quad with a bbox",
              any("topo quad" in r["title"] and r.get("lat") is not None
                  for r in maps["results"]),
              f"got {[r['title'] for r in maps['results']]}")
        quad_file = os.path.join(tmp, "quads.json")
        with open(quad_file, "w", encoding="utf-8") as fh:
            json.dump({"quads": [
                {"name": "Braintree", "state": "MA", "scale": "1:24000",
                 "bbox": [-71.125, 42.125, -71.0, 42.25],
                 "file": "braintree.pdf",
                 "note": "Covers Braintree itself."},
            ]}, fh)
        mp_quad = maps_plugin.Plugin(
            {"gazetteer": "fixtures/gazetteer-ne.json", "quads": quad_file,
             "viewer_url_template": "/map?lat={lat}&lon={lon}&zoom=14"},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        res = mp_quad.search("braintree")
        check("place result names its covering quad",
              any("Braintree quad" in r["detail"] for r in res),
              f"got {[r['detail'] for r in res]}")
        quad_res = [r for r in res if "topo quad" in r["title"]]
        check("quad result carries its bbox centre coordinates",
              len(quad_res) == 1
              and abs(quad_res[0]["lat"] - 42.1875) < 0.001
              and abs(quad_res[0]["lon"] + 71.0625) < 0.001,
              f"got {quad_res}")
        check("quad result with a bbox links into the viewer",
              len(quad_res) == 1
              and quad_res[0]["url"].startswith("/map?lat="),
              f"got {[r['url'] for r in quad_res]}")
        # A quad with no bbox yet must say so instead of guessing a
        # centre: synthetic null-bbox quad, searched by name.
        quad_nobbox = os.path.join(tmp, "quads-nobbox.json")
        with open(quad_nobbox, "w", encoding="utf-8") as fh:
            json.dump({"quads": [
                {"name": "Nowhere", "state": "MA", "scale": "1:24000",
                 "bbox": None, "file": "", "note": "Not downloaded yet."},
            ]}, fh)
        mp_nobbox = maps_plugin.Plugin(
            {"gazetteer": "fixtures/gazetteer-ne.json", "quads": quad_nobbox,
             "viewer_url_template": "/map?lat={lat}&lon={lon}&zoom=14"},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        res_nb = mp_nobbox.search("nowhere quad")
        check("quad without a bbox says so instead of guessing",
              len(res_nb) == 1
              and "bbox pending download" in res_nb[0]["detail"]
              and res_nb[0].get("lat") is None
              and res_nb[0]["url"] == "",
              f"got {res_nb}")

        # 26. The UI: one hero search box, and the line under it names
        # the sources that one box actually searches (round 8).
        code, body = get(base, "/")
        text = body.decode("utf-8")
        check("UI has exactly one search input", text.count('id="q"') == 1,
              f"got {text.count(chr(34) + 'q' + chr(34))}")
        check("UI names the connected sources under the search box",
              'id="covers"' in text and "One search across" in text)
        check("UI has a Radio badge style",
              ".badge.Radio" in text and "frequencies" in text.lower())
        # Commands open from the search box (owner-confirmed 2026-11-23):
        # no separate Commands button; clicking #q opens #palette.
        check("no Commands button in the nav; clicking the search box opens the palette",
              'id="commands-open"' not in text
              and "q.addEventListener('click', openPalette)" in text
              and 'id="palette"' in text)
        check("search box title no longer promises Ctrl+K for commands",
              'Ctrl+K for commands' not in text)
        check("Ctrl+K still opens the palette and / still focuses the search box",
              "e.key.toLowerCase() === 'k'" in text
              and 'q.focus()' in text and 'openPalette()' in text)

        # 27. Fault injection (round 9): dead / garbage / slow backends
        # must degrade gracefully — the dead source shows unavailable,
        # the other sources still answer, the server never crashes.
        # 27a. Kiwix returning garbage HTML (not a search page at all).
        from http.server import BaseHTTPRequestHandler as _BH

        class QuietServer(ThreadingHTTPServer):
            """Fake backends: a client that times out mid-write leaves
            a broken pipe in the server thread — swallow it so the
            test output stays readable."""

            def handle_error(self, request, client_address):
                pass

        class GarbageKiwix(_BH):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = bytes(range(256)) * 40  # 10 KB of non-HTML bytes
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        garbage = QuietServer(("127.0.0.1", 0), GarbageKiwix)
        garbage_thread = threading.Thread(target=garbage.serve_forever, daemon=True)
        garbage_thread.start()
        garbage_port = garbage.server_address[1]
        kp_garbage = kiwix_plugin.Plugin(
            {"base_url": f"http://127.0.0.1:{garbage_port}"},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        check("kiwix garbage HTML returns no results, no crash",
              kp_garbage.search("tourniquet") == [])
        # Rel H3 (2026-11-21): status is content-based now — a server
        # returning garbage serves no ZIM, so it is not available as a
        # library, even though the HTTP server itself is up.
        check("kiwix garbage HTML reports unavailable (no ZIM served)",
              kp_garbage.status()["available"] is False)
        garbage.shutdown()
        garbage.server_close()
        # 27b. Kiwix slower than the plug-in timeout.
        class SlowKiwix(_BH):
            def log_message(self, *args):
                pass

            def do_GET(self):
                import time as _t
                _t.sleep(2)
                body = b"<html><body>No results</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        slow = QuietServer(("127.0.0.1", 0), SlowKiwix)
        slow_thread = threading.Thread(target=slow.serve_forever, daemon=True)
        slow_thread.start()
        slow_port = slow.server_address[1]
        kp_slow = kiwix_plugin.Plugin(
            {"base_url": f"http://127.0.0.1:{slow_port}", "timeout_seconds": 1},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        import time as _time
        _t0 = _time.monotonic()
        check("kiwix slower than timeout returns empty, no hang",
              kp_slow.search("tourniquet") == [])
        check("kiwix timeout respects the plug-in timeout (~1s, not 2s+)",
              _time.monotonic() - _t0 < 1.8, f"took {_time.monotonic() - _t0:.1f}s")
        slow.shutdown()
        slow.server_close()
        # 27c. Recoll binary missing / bad config dir / nonzero exit.
        real_run2 = subprocess.run

        def _missing_run(cmd, **kw):
            raise FileNotFoundError("no such file: recollq")

        subprocess.run = _missing_run
        try:
            rp_missing = recoll_plugin.Plugin(
                {}, {"base_dir": BASE_DIR, "demo_fallback": False})
            check("recoll binary missing: search returns empty",
                  rp_missing.search("tourniquet") == [])
            check("recoll binary missing: status reports unavailable",
                  rp_missing.status()["available"] is False)
        finally:
            subprocess.run = real_run2

        def _failing_run(cmd, **kw):
            class P:
                returncode = 2
                stdout = ""
            return P()

        subprocess.run = _failing_run
        try:
            rp_fail = recoll_plugin.Plugin(
                {}, {"base_dir": BASE_DIR, "demo_fallback": False})
            check("recoll nonzero exit: search returns empty, no crash",
                  rp_fail.search("tourniquet") == [])
        finally:
            subprocess.run = real_run2
        # 27d. A plug-in that raises, and one that returns a non-list.
        boom_plugin = PluginBase({"name": "Boom", "badge": "Reference"},
                                 {"base_dir": BASE_DIR, "demo_fallback": False})
        boom_plugin.id = "boom"
        boom_plugin.source_id = "boom"
        boom_plugin.display_name = "Boom"
        boom_plugin.display_badge = "Reference"

        def _raise(q):
            raise RuntimeError("kaboom")

        boom_plugin.search = _raise
        boom_plugin.status = lambda: {"available": True, "detail": "up"}
        nonlist_plugin = PluginBase({"name": "NonList", "badge": "Reference"},
                                    {"base_dir": BASE_DIR, "demo_fallback": False})
        nonlist_plugin.id = "nonlist"
        nonlist_plugin.source_id = "nonlist"
        nonlist_plugin.display_name = "NonList"
        nonlist_plugin.display_badge = "Reference"
        nonlist_plugin.search = lambda q: "not a list"
        nonlist_plugin.status = lambda: {"available": True, "detail": "up"}
        hub.plugins.extend([boom_plugin, nonlist_plugin])
        # Round 2 cache (see above): clear it after mutating plugins.
        hub.clear_search_cache()
        try:
            data = hub.search("tourniquet")
            groups = {g["source_id"]: g for g in data["groups"]}
            check("plug-in raising in search() is marked unavailable",
                  groups["boom"]["available"] is False
                  and "plug-in error" in groups["boom"]["note"],
                  groups["boom"]["note"])
            check("plug-in returning a non-list yields an empty group",
                  groups["nonlist"]["results"] == [])
            wdata = hub.search("water")
            wgroups = {g["source_id"]: g for g in wdata["groups"]}
            check("other sources still answer when one plug-in raises",
                  len(wgroups["myfiles"]["results"]) >= 1)
            code, _ = get(base, "/api/search?q=tourniquet")
            check("HTTP search still 200 with a raising plug-in",
                  code == 200, f"got {code}")
        finally:
            hub.plugins = [p for p in hub.plugins
                           if getattr(p, "source_id", "") not in ("boom", "nonlist")]
        # 27e. Two backends down at once (kiwix on a closed port +
        # recoll binary missing): the hub still answers.
        down_cfg = os.path.join(tmp, "down-config.json")
        with open(down_cfg, "w", encoding="utf-8") as fh:
            json.dump({"sources": [
                {"id": "kiwix", "name": "Kiwix", "plugin": "kiwix",
                 "base_url": "http://127.0.0.1:1", "enabled": True},
                {"id": "recoll", "name": "Recoll", "plugin": "recoll",
                 "enabled": True},
            ], "port": 0, "demo_fallback": False}, fh)
        hub_down = Hub(down_cfg)
        data = hub_down.search("tourniquet")
        groups = {g["source_id"]: g for g in data["groups"]}
        check("two backends down: search still returns both groups",
              set(groups) == {"kiwix", "recoll"}, str(set(groups)))
        check("two backends down: both groups unavailable",
              all(not g["available"] for g in data["groups"]))
        check("two backends down: status still answers",
              all(not s["available"] for s in hub_down.status()["sources"]))

        # 28. Parallel fan-out + shared deadline (round 9): one slow
        # plug-in must not hold the whole search hostage.
        import hub as hub_module
        old_deadline = hub_module.Hub.SEARCH_DEADLINE_SECONDS
        old_status_deadline = hub_module.Hub.STATUS_DEADLINE_SECONDS
        slow_plugin = PluginBase({"name": "Slow", "badge": "Reference"},
                                 {"base_dir": BASE_DIR, "demo_fallback": False})
        slow_plugin.id = "slow"
        slow_plugin.source_id = "slow"
        slow_plugin.display_name = "Slow"
        slow_plugin.display_badge = "Reference"

        def _sleepy(q):
            import time as _t
            _t.sleep(5)
            return [{"title": "Too late", "snippet": "x", "url": "",
                     "badge": "Reference", "detail": "", "demo": False}]

        slow_plugin.search = _sleepy
        slow_plugin.status = lambda: {"available": True, "detail": "up"}
        fast_plugin = PluginBase({"name": "Fast", "badge": "Reference"},
                                 {"base_dir": BASE_DIR, "demo_fallback": False})
        fast_plugin.id = "fast"
        fast_plugin.source_id = "fast"
        fast_plugin.display_name = "Fast"
        fast_plugin.display_badge = "Reference"
        fast_plugin.search = lambda q: [{"title": "Quick hit", "snippet": "x",
                                         "url": "", "badge": "Reference",
                                         "detail": "", "demo": False}]
        fast_plugin.status = lambda: {"available": True, "detail": "up"}
        hub.plugins.extend([slow_plugin, fast_plugin])
        # Round 2 cache (see above): clear it after mutating plugins.
        hub.clear_search_cache()
        try:
            hub_module.Hub.SEARCH_DEADLINE_SECONDS = 2
            _t0 = _time.monotonic()
            data = hub.search("tourniquet")
            elapsed = _time.monotonic() - _t0
            groups = {g["source_id"]: g for g in data["groups"]}
            check("slow plug-in: search returns within the deadline",
                  elapsed < 4, f"took {elapsed:.1f}s")
            check("slow plug-in: timed-out group is marked unavailable",
                  groups["slow"]["available"] is False
                  and "timed out" in groups["slow"]["note"],
                  groups["slow"]["note"])
            check("slow plug-in: fast source still answers",
                  len(groups["fast"]["results"]) == 1)
            # Same for status(): a status() that hangs is cut off.
            status_started = threading.Event()
            status_release = threading.Event()

            def _sleepy_status():
                status_started.set()
                status_release.wait(5)
                return {"available": True, "detail": "up"}

            slow_plugin.status = _sleepy_status
            hub._status_cache = None
            hub_module.Hub.STATUS_DEADLINE_SECONDS = 2
            _t0 = _time.monotonic()
            status_result = {}
            probe = threading.Thread(target=lambda: status_result.update(
                json.loads(get(base, "/api/status")[1])), daemon=True)
            probe.start()
            try:
                started = status_started.wait(1)
                health = json.loads(get(base, "/api/health")[1])
                check("watchdog liveness stays responsive with a blocked source",
                      started and probe.is_alive() and health.get("service") == "pandora-search-hub")
                probe.join(4)
            finally:
                status_release.set()
            st = status_result
            elapsed = _time.monotonic() - _t0
            slow_st = {s["id"]: s for s in st["sources"]}["slow"]
            check("slow status(): returns within the deadline",
                  elapsed < 4, f"took {elapsed:.1f}s")
            check("slow status(): timed-out source marked unavailable",
                  slow_st["available"] is False
                  and "timed out" in slow_st["detail"], slow_st["detail"])
        finally:
            hub_module.Hub.SEARCH_DEADLINE_SECONDS = old_deadline
            hub_module.Hub.STATUS_DEADLINE_SECONDS = old_status_deadline
            hub.plugins = [p for p in hub.plugins
                           if getattr(p, "source_id", "") not in ("slow", "fast")]
            hub._status_cache = None

        # 29. HTTP edge cases (round 9).
        code, body = get(base, "/api/search?q=")
        data = json.loads(body)
        check("empty query returns 200 with all groups, no results",
              code == 200 and len(data["groups"]) == 8
              and all(len(g["results"]) == 0 for g in data["groups"]),
              f"got {code} {len(data['groups'])} groups")
        import urllib.parse as _up
        code, _ = get(base, "/api/search?q=" + _up.quote("café"))
        check("non-ASCII query returns 200", code == 200, f"got {code}")
        code, _ = get(base, "/api/search?q=" + _up.quote("北京"))
        check("CJK query returns 200", code == 200, f"got {code}")
        code, _ = get(base, "/api/search?q=" + _up.quote("../../etc/passwd"))
        check("path-traversal-looking query returns 200", code == 200,
              f"got {code}")
        try:
            req = urllib.request.Request(
                base + "/api/sources",
                data=json.dumps(["not", "an", "object"]).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": base}, method="POST")
            urllib.request.urlopen(req, timeout=10)
            check("non-dict POST body rejected with 400", False, "got 2xx")
        except urllib.error.HTTPError as exc:
            check("non-dict POST body rejected with 400", exc.code == 400,
                  f"got {exc.code}")
        try:
            req = urllib.request.Request(
                base + "/api/sources",
                data=b"{not json",
                headers={"Content-Type": "application/json", "Origin": base}, method="POST")
            urllib.request.urlopen(req, timeout=10)
            check("invalid JSON POST body rejected with 400", False, "got 2xx")
        except urllib.error.HTTPError as exc:
            check("invalid JSON POST body rejected with 400", exc.code == 400,
                  f"got {exc.code}")
        try:
            get(base, "/tiles/../config.json")
            check("tiles route blocks path traversal", False, "got 2xx")
        except Exception as exc:
            check("tiles route blocks path traversal", "404" in str(exc), str(exc))
        try:
            get(base, "/tiles/%2e%2e%2fconfig.json")
            check("tiles route blocks encoded traversal", False, "got 2xx")
        except Exception as exc:
            check("tiles route blocks encoded traversal", "404" in str(exc), str(exc))
        # Tiles chunk cap: a 9 MiB extract is served in 8 MiB chunks,
        # never read whole into RAM.
        big_tiles = os.path.join(tiles_dir, "big.pmtiles")
        with open(big_tiles, "wb") as fh:
            fh.write(b"\x00" * (9 * 1024 * 1024))
        code, body = get(base, "/tiles/big.pmtiles")
        check("tiles serves a large extract in capped chunks (206, 8 MiB)",
              code == 206 and len(body) == 8 * 1024 * 1024,
              f"got {code} {len(body)}")
        req = urllib.request.Request(
            base + "/tiles/big.pmtiles",
            headers={"Range": "bytes=100-199"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            check("tiles Range on a large extract still honours the range",
                  resp.status == 206 and len(resp.read()) == 100,
                  f"got {resp.status}")
        os.remove(big_tiles)

        # 30. Port fallback (round 9): a busy port takes the next one,
        # and main() records the actual port in hub.port.
        import socket as _socket
        from hub import _bind_server, PORT_FILE, main as hub_main
        occupied = _socket.socket()
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = occupied.getsockname()[1]
        srv, got_port = _bind_server("127.0.0.1", busy_port,
                                     make_handler(hub), tries=3)
        check("port fallback takes the next free port",
              got_port == busy_port + 1, f"got {got_port}")
        srv.server_close()
        if _socket.has_ipv6:
            with _socket.socket(_socket.AF_INET6) as probe:
                try:
                    probe.bind(("::1", 0))
                    ipv6_available = True
                except OSError:
                    ipv6_available = False
            if ipv6_available:
                srv6, _ = _bind_server("::1", 0, make_handler(hub), tries=1)
                with srv6:
                    check("hub binds to IPv6 loopback without opening an IPv4 listener",
                          srv6.server_address[0] == "::1" and
                          srv6.socket.getsockopt(_socket.IPPROTO_IPV6, _socket.IPV6_V6ONLY) == 1)
        occupied2 = _socket.socket()
        occupied2.bind(("127.0.0.1", 0))
        occupied2.listen(1)
        busy2 = occupied2.getsockname()[1]
        occupied3 = _socket.socket()
        occupied3.bind(("127.0.0.1", busy2 + 1))
        occupied3.listen(1)
        try:
            _bind_server("127.0.0.1", busy2, make_handler(hub), tries=2)
            check("port fallback raises after exhausting tries", False, "bound?!")
        except OSError:
            check("port fallback raises after exhausting tries", True)
        # main() in a thread: binds the fallback port, writes hub.port.
        port_file_tmp = os.path.join(tmp, "hub.port")
        old_port_file = hub_module.PORT_FILE
        hub_module.PORT_FILE = port_file_tmp
        main_thread = threading.Thread(
            target=lambda: hub_main(["--config", config_path,
                                     "--port", str(busy_port)]),
            daemon=True)
        main_thread.start()
        found_port = None
        for _ in range(50):
            if os.path.exists(port_file_tmp):
                found_port = int(open(port_file_tmp).read().strip())
                break
            _time.sleep(0.1)
        check("main() writes the actual port to hub.port",
              found_port == busy_port + 1, f"got {found_port}")
        with open(port_file_tmp + ".json", encoding="utf-8") as fh:
            launch = json.load(fh)
        health = json.loads(get(f"http://127.0.0.1:{found_port}", "/api/health")[1])
        check("watchdog liveness identifies the exact hub and fallback port",
              launch["port"] == health["port"] == found_port
              and launch["instance"] == health["instance"]
              and launch["host"] == "127.0.0.1" and launch["requested_port"] == busy_port
              and health["service"] == "pandora-search-hub")
        hub_module.PORT_FILE = old_port_file
        occupied.close()
        occupied2.close()
        occupied3.close()

        # 31. Data files reload by mtime (round 9): swapping in the
        # real repeater export at setup takes effect without a restart.
        freq_file = os.path.join(tmp, "freq-reload.json")
        with open(freq_file, "w", encoding="utf-8") as fh:
            json.dump({"entries": [
                {"name": "Test Channel", "kind": "noaa",
                 "frequency_mhz": 162.400, "location": "Test",
                 "note": "", "sample": False},
            ]}, fh)
        fp_reload = freq_plugin.Plugin(
            {"data": freq_file}, {"base_dir": BASE_DIR, "demo_fallback": False})
        check("frequencies finds the first file version",
              len(fp_reload.search("162.400")) == 1)
        _time.sleep(0.05)  # mtime granularity: make the rewrite land later
        with open(freq_file, "w", encoding="utf-8") as fh:
            json.dump({"entries": [
                {"name": "Test Channel", "kind": "noaa",
                 "frequency_mhz": 162.400, "location": "Test",
                 "note": "", "sample": False},
                {"name": "Second Channel", "kind": "noaa",
                 "frequency_mhz": 162.425, "location": "Test",
                 "note": "", "sample": False},
            ]}, fh)
        check("frequencies picks up the rewritten file without restart",
              len(fp_reload.search("162.425")) == 1)
        os.remove(freq_file)
        check("frequencies missing file searches empty after reload",
              fp_reload.search("162.400") == [])
        check("frequencies missing file reports unavailable after reload",
              fp_reload.status()["available"] is False)
        gz_file = os.path.join(tmp, "gz-reload.json")
        with open(gz_file, "w", encoding="utf-8") as fh:
            json.dump([{"name": "Firstville", "type": "Town", "lat": 42.0,
                        "lon": -71.0, "county": "", "aliases": ""}], fh)
        mp_reload = maps_plugin.Plugin(
            {"gazetteer": gz_file}, {"base_dir": BASE_DIR, "demo_fallback": False})
        check("maps finds the first gazetteer version",
              len(mp_reload.search("firstville")) == 1)
        _time.sleep(0.05)
        with open(gz_file, "w", encoding="utf-8") as fh:
            json.dump([{"name": "Firstville", "type": "Town", "lat": 42.0,
                        "lon": -71.0, "county": "", "aliases": ""},
                       {"name": "Secondville", "type": "Town", "lat": 42.1,
                        "lon": -71.1, "county": "", "aliases": ""}], fh)
        check("maps picks up the rewritten gazetteer without restart",
              len(mp_reload.search("secondville")) == 1)

        # 32. Concurrent-search limit (round 9): 4 in flight, the 5th
        # gets a 503 with a retry hint instead of queuing.
        gate_plugin = PluginBase({"name": "Gate", "badge": "Reference"},
                                 {"base_dir": BASE_DIR, "demo_fallback": False})
        gate_plugin.id = "gate"
        gate_plugin.source_id = "gate"
        gate_plugin.display_name = "Gate"
        gate_plugin.display_badge = "Reference"

        def _gate(q):
            import time as _t
            _t.sleep(2)
            return []

        gate_plugin.search = _gate
        gate_plugin.status = lambda: {"available": True, "detail": "up"}
        hub.plugins.append(gate_plugin)
        # Round 2 cache (see above): clear it after mutating plugins.
        hub.clear_search_cache()
        try:
            barrier = threading.Barrier(5)
            codes = []

            def _fire():
                barrier.wait()
                try:
                    code, _ = get(base, "/api/search?q=tourniquet")
                    codes.append(code)
                except urllib.error.HTTPError as exc:
                    codes.append(exc.code)

            workers = [threading.Thread(target=_fire) for _ in range(5)]
            for w in workers:
                w.start()
            for w in workers:
                w.join(timeout=15)
            check("concurrent searches: 4 in flight, 1 gets 503",
                  sorted(codes) == [200, 200, 200, 200, 503],
                  f"got {sorted(codes)}")
        finally:
            hub.plugins = [p for p in hub.plugins
                           if getattr(p, "source_id", "") != "gate"]

        # 33. Kiwix search-page size cap (round 9): a 6 MB garbage page
        # must not fill RAM — the search fails cleanly.
        class HugeKiwix(_BH):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = b"x" * (6 * 1024 * 1024)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        huge = QuietServer(("127.0.0.1", 0), HugeKiwix)
        huge_thread = threading.Thread(target=huge.serve_forever, daemon=True)
        huge_thread.start()
        huge_port = huge.server_address[1]
        kp_huge = kiwix_plugin.Plugin(
            {"base_url": f"http://127.0.0.1:{huge_port}"},
            {"base_dir": BASE_DIR, "demo_fallback": False})
        check("kiwix 6 MB search page is capped, search returns empty",
              kp_huge.search("tourniquet") == [])
        huge.shutdown()
        huge.server_close()

        # 34. My Files skips non-regular files (round 9): a FIFO must
        # not block the search — opening one waits for a writer forever.
        if hasattr(os, "mkfifo"):
            mf_dir2 = os.path.join(tmp, "myfiles-fifo")
            os.makedirs(mf_dir2)
            with open(os.path.join(mf_dir2, "real.txt"), "w", encoding="utf-8") as fh:
                fh.write("needle in a real file\n")
            os.mkfifo(os.path.join(mf_dir2, "pipe"))
            mfp2 = myfiles_plugin.Plugin({"folder": mf_dir2},
                                         {"base_dir": BASE_DIR, "demo_fallback": True})
            done = []
            t = threading.Thread(
                target=lambda: done.append(mfp2.search("needle")))
            t.start()
            t.join(timeout=5)
            check("myfiles does not block on a FIFO",
                  not t.is_alive(), "search thread still blocked")
            check("myfiles still finds the real file past the FIFO",
                  done and len(done[0]) == 1
                  and done[0][0]["title"] == "real.txt",
                  str(done))
        else:
            print("SKIP myfiles FIFO test (no os.mkfifo on this platform)")

        # 35. Logging never raises (round 9), even for a bad message.
        from hub import _log
        try:
            class _BadStr:
                def __str__(self):
                    raise RuntimeError("str exploded")

            _log(_BadStr())
            _log(None)
            _log("plain log line")
            check("logging a bad message does not raise", True)
        except Exception as exc:  # noqa: BLE001
            check("logging a bad message does not raise", False, str(exc))

        # 36. Setup scripts parse clean (round 9): the .ps1 files the
        # hub depends on must not carry a syntax error onto the laptop.
        pwsh = os.path.expanduser("~/pwsh/pwsh")
        if os.path.exists(pwsh):
            ps_files = ["scripts/install_hub_autostart.ps1",
                        "scripts/serve_toggle.ps1",
                        "scripts/watchdog.ps1",
                        "scripts/setup_hygiene.ps1",
                        "scripts/hash_library.ps1",
                        "scripts/purge_fixtures.ps1"]
            parse_script = (
                "$errs = 0; "
                "foreach ($f in @(" + ", ".join(f"'{f}'" for f in ps_files) + ")) { "
                "$t = $null; $e = $null; "
                "[System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$t, [ref]$e) | Out-Null; "
                "if ($e.Count -gt 0) { $errs += $e.Count; Write-Host \"PARSE-FAIL $f\"; $e | ForEach-Object { Write-Host \"  $($_.Message)\" } } "
                "} exit $errs"
            )
            proc = subprocess.run(
                [pwsh, "-NoProfile", "-Command", parse_script],
                capture_output=True, text=True, timeout=60,
                cwd=BASE_DIR,
            )
            check("all six .ps1 scripts parse clean",
                  proc.returncode == 0, proc.stdout + proc.stderr)
        else:
            print("SKIP .ps1 parse checks (no PowerShell on this machine)")
        bat = open(os.path.join(BASE_DIR, "run_hub.bat"), encoding="utf-8").read()
        check("run_hub.bat supports --no-pause for the autostart task",
              "--no-pause" in bat)
        check("run_hub.bat documents the port fallback + hub.port",
              "hub.port" in bat)
        autostart = open(os.path.join(BASE_DIR, "scripts",
                                      "install_hub_autostart.ps1"),
                         encoding="utf-8").read()
        check("autostart task restarts the hub on failure",
              "-RestartCount" in autostart and "-RestartInterval" in autostart)
        check("autostart task launches with --no-pause",
              '"--no-pause"' in autostart)
        check("autostart no longer claims the hub binds 0.0.0.0 by default",
              "binds 0.0.0.0:8899 by default" not in autostart)
        check("watchdog script exists", os.path.exists(
            os.path.join(BASE_DIR, "scripts", "watchdog.ps1")))

            # 37. Inventory tracker + server-side pins (round 11).
        code, body = get(base, "/api/inventory")
        inv = json.loads(body)
        check("inventory API returns the seed summary",
              code == 200 and inv["summary"]["water_days"] == 2.0
              and inv["summary"]["food_days"] == 2.7
              and inv["summary"]["target_days"] == 3
              and inv["summary"]["sample"] is True
              and inv["summary"]["item_count"] == 6
              and len(inv["summary"]["gaps"]) == 24
              and len(inv["summary"]["expiring"]) == 1,
              f"got {code} {inv.get('summary')}")
        check("inventory shopping list builds from gaps (worst first)",
              inv["summary"]["gaps"]
              and all(inv["summary"]["gaps"][i]["coverage"]
                      <= inv["summary"]["gaps"][i + 1]["coverage"]
                      for i in range(len(inv["summary"]["gaps"]) - 1))
              and any(g["id"] == "water" for g in inv["summary"]["gaps"]))
        # Add a 5000 kcal food item: food days 2.7 -> 4.0.
        code, body = post(base, "/api/inventory", {"action": "add", "item": {
            "name": "Test beans", "category": "food", "quantity": 1,
            "unit": "cans", "per_unit": 5000, "location": "Pantry"}})
        inv = json.loads(body)
        test_item = next((i for i in inv["items"] if i["name"] == "Test beans"), None)
        check("inventory add works and updates days of food",
              code == 200 and test_item is not None
              and inv["summary"]["food_days"] == 4.0,
              f"got {code} food_days={inv.get('summary', {}).get('food_days')}")
        test_id = test_item["id"]
        # Use: one unit consumed (1 -> 0), food days back to 2.7.
        code, body = post(base, "/api/inventory", {"action": "use", "id": test_id})
        inv = json.loads(body)
        used = next((i for i in inv["items"] if i["id"] == test_id), None)
        check("inventory Use decrements one unit",
              code == 200 and used is not None and used["quantity"] == 0
              and inv["summary"]["food_days"] == 2.7,
              f"got {code} qty={used and used['quantity']}")
        # Restock: one unit back (0 -> 1), food days back to 4.0.
        code, body = post(base, "/api/inventory", {"action": "restock", "id": test_id})
        inv = json.loads(body)
        restocked = next((i for i in inv["items"] if i["id"] == test_id), None)
        check("inventory Restock increments one unit",
              code == 200 and restocked is not None and restocked["quantity"] == 1
              and inv["summary"]["food_days"] == 4.0,
              f"got {code} qty={restocked and restocked['quantity']}")
        # Update + delete round-trip.
        code, body = post(base, "/api/inventory", {"action": "update", "id": test_id,
                          "item": {"name": "Test beans (updated)", "category": "food",
                                   "quantity": 1, "unit": "cans", "per_unit": 5000,
                                   "location": "Pantry"}})
        inv = json.loads(body)
        check("inventory update renames the item",
              code == 200 and any(i["name"] == "Test beans (updated)"
                                  for i in inv["items"]))
        code, body = post(base, "/api/inventory", {"action": "delete", "id": test_id})
        inv = json.loads(body)
        check("inventory delete removes the item and restores the summary",
              code == 200 and not any(i["name"].startswith("Test beans")
                                      for i in inv["items"])
              and inv["summary"]["food_days"] == 2.7
              and inv["summary"]["item_count"] == 6)
        # Bad action + no-Origin POST rejected.
        try:
            code, _ = post(base, "/api/inventory", {"action": "explode"})
            check("inventory bad action is rejected (400)", False, f"got {code}")
        except urllib.error.HTTPError as exc:
            check("inventory bad action is rejected (400)", exc.code == 400)
        try:
            req = urllib.request.Request(
                base + "/api/inventory",
                data=json.dumps({"action": "add", "item": {"name": "x"}}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
            check("inventory POST without Origin is rejected (403)", False)
        except urllib.error.HTTPError as exc:
            check("inventory POST without Origin is rejected (403)", exc.code == 403)
        # Inventory UI: tile, top-nav tab, view, and the Use/Restock wiring.
        check("inventory tile, nav tab and view are present in ui.html",
              'id="tile-inventory"' in text and 'id="inventory-view-link"' in text
              and 'id="inventory-view"' in text and 'id="inv-form"' in text
              and 'refreshInventoryView' in text)
        check("inventory Use/Restock buttons are wired in ui.html",
              'data-act="${key}"' in text
              and all(f"action('{name}'," in text for name in ("use", "restock", "delete")))

        # Pins: the hub is the source of truth (pins.db, /api/pins).
        code, body = get(base, "/api/pins")
        pins = json.loads(body)
        check("pins API starts empty", code == 200 and pins["pins"] == [],
              f"got {code} {pins}")
        code, body = post(base, "/api/pins", {"action": "add", "pin": {
            "id": "test-house-1", "lat": 42.204, "lon": -71.004,
            "label": "Test house",
            "address": "123 Main Street, Braintree, MA, 02184"}})
        pins = json.loads(body)
        check("pins add stores a house (name + address + coords)",
              code == 200 and any(p["id"] == "test-house-1"
                                  and p["label"] == "Test house"
                                  and p["address"] == "123 Main Street, Braintree, MA, 02184"
                                  for p in pins["pins"]),
              f"got {code} {pins}")
        code, body = get(base, "/api/pins")
        pins = json.loads(body)
        check("pins GET returns the saved house",
              code == 200 and len(pins["pins"]) == 1
              and pins["pins"][0]["label"] == "Test house")
        code, body = post(base, "/api/pins", {"action": "update", "pin": {
            "id": "test-house-1", "lat": 42.204, "lon": -71.004,
            "label": "Test house (renamed)",
            "address": "123 Main Street, Braintree, MA, 02184"}})
        pins = json.loads(body)
        check("pins update renames the house",
              code == 200 and pins["pins"][0]["label"] == "Test house (renamed)")
        try:
            code, _ = post(base, "/api/pins", {"action": "add", "pin": {
                "id": "bad", "lat": 999, "lon": 0}})
            check("pins with out-of-range latitude are rejected (400)", False, f"got {code}")
        except urllib.error.HTTPError as exc:
            check("pins with out-of-range latitude are rejected (400)", exc.code == 400)
        code, body = post(base, "/api/pins", {"action": "delete", "id": "test-house-1"})
        pins = json.loads(body)
        check("pins delete removes the house",
              code == 200 and pins["pins"] == [])
        try:
            req = urllib.request.Request(
                base + "/api/pins",
                data=json.dumps({"action": "add", "pin": {"id": "x", "lat": 1, "lon": 2}}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
            check("pins POST without Origin is rejected (403)", False)
        except urllib.error.HTTPError as exc:
            check("pins POST without Origin is rejected (403)", exc.code == 403)
        # Pins UI: export/import, the house form, and the directions view.
        check("pins export/import and house form are present in ui.html",
              'id="pins-export"' in text and 'id="pins-import"' in text
              and 'id="house-name"' in text and 'id="house-address"' in text
              and 'id="house-save"' in text)
        map_text = open(os.path.join(BASE_DIR, "static", "map.html"),
                        encoding="utf-8").read()
        check("directions view is present in map.html",
              'id="directions"' in map_text and 'id="dir-from"' in map_text
              and 'id="dir-to"' in map_text and 'id="dir-go"' in map_text
              and 'directions-line' in map_text and 'bearing' in map_text)
        # Bug 1 (2026-11-24): the map always uses the US (CONUS)
        # extract — the New England source option is gone, so the
        # owner cannot get stuck on just New England.
        check("map always uses the US extract; no New England source option",
              "ne.pmtiles" not in map_text
              and '"/tiles/conus.pmtiles"' in map_text
              and "data-src" not in map_text)
        # Bug 1: the default view is the whole US, not a small section.
        check("map defaults to the whole-US view",
              "DEFAULT_ZOOM = 4" in map_text
              and "39.8283" in map_text and "-98.5795" in map_text)
        # Bug 1: ATAK never goes black — the vector base map sits
        # underneath the raster. The zoom is free on ATAK (item
        # 48): the vector underlay fills in outside the layer's
        # range, so clamping would only stop the owner zooming
        # out to a wider view or in past z15.
        trex_fn = map_text[map_text.find("function makeTrexStyle"):
                           map_text.find("function makeStyle")]
        check("ATAK style has the vector base map underneath and free zoom",
              "setMinZoom" in map_text and "setMaxZoom" in map_text
              and "makeVectorStyle" in trex_fn)
        # Item 48 (2026-12-02): ATAK zoom is free — the clamp to
        # the layer's range is gone from applyZoomLimits, so the
        # owner can zoom out to a wider view or in past z15.
        # Topo stays capped at 12 (raster-only, no underlay).
        _azl = map_text[map_text.find("function applyZoomLimits"):]
        _azl = _azl[:_azl.find("var zoomStatus")]
        check("ATAK zoom is free (no clamp to the layer range); Topo stays capped at 12",
              'currentStyle === "trex"' not in _azl
              and "setMaxZoom(TOPO_MAX_ZOOM)" in _azl
              and "setMaxZoom(22)" in _azl,
              "ATAK zoom is still clamped")
        # Bug 1: Topo cannot zoom past its sharp tiles.
        check("Topo style caps zoom at 12",
              "setMaxZoom(TOPO_MAX_ZOOM)" in map_text
              and "TOPO_MAX_ZOOM = 12" in map_text)
        # Bug 1 (Light is the main map, 2026-11-28, item 20): one
        # Map look control, Light the clear default, the rest
        # labeled by purpose.
        check("style picker is one Map look control with Light as the main map",
              'id="map-look"' in map_text
              and 'value="light"' in map_text and "main map" in map_text
              and "data-style" not in map_text)
        # Bug 1: the ATAK area picker only shows for ATAK, and the
        # zoom + layer range are visible.
        check("ATAK area picker hides unless ATAK is active; zoom and range are shown",
              'id="trex-layer"' in map_text and 'id="zoom-status"' in map_text
              and "trexLayerGroup" in map_text)
        # Item 46 (2026-12-02): the ATAK picker was always
        # visible — .tb-group sets display:inline-flex, which
        # beats the [hidden] attribute's default display:none.
        # A hidden toolbar group must actually hide.
        check("hidden toolbar group actually hides (ATAK picker only shows for ATAK)",
              ".tb-group[hidden] { display: none; }" in map_text,
              "ATAK picker still shows on Light/Dark/Topo")
        # Item 49 (2026-12-03): no street names — the vector
        # style drew roads as lines only, with no road label
        # layer, and the opaque ATAK raster covered the vector
        # labels underneath. A line-placed symbol layer names
        # the streets on Light/Dark, and a second one sits on
        # top of the ATAK raster. The Protomaps roads layer
        # carries a `name` property (verified against the
        # served conus.pmtiles z14 tile over Braintree).
        check("street names render: roads-label symbol layer in the vector style",
              'roadsLabelLayer(p, "roads-label")' in map_text
              and '"symbol-placement": "line"' in map_text
              and '"text-field": ["get", "name"]' in map_text
              and '"minzoom": 12' in map_text,
              "no street-name label layer in the vector style")
        check("street names render above the ATAK raster",
              '"roads-label-top"' in map_text
              and 'roadsLabelLayer(PALETTES[currentVectorKey]' in map_text,
              "ATAK raster covers the street names")
        check("street-name label colours follow the palette on Light/Dark swaps",
              'setPaintProperty("roads-label", "text-color"' in map_text
              and 'setPaintProperty("roads-label-top", "text-color"' in map_text,
              "street-name labels keep stale colours on palette swap")
        # Map Home link navigates in the same tab (2026-11-24):
        # hub-internal links never open a new tab.
        check("map Home link navigates in the same tab",
              'id="map-home"' in map_text
              and 'target="_blank"' not in map_text)
        # Review fix-ups (2026-11-24): place-first ordering for
        # number-less street names, collapsed print, shared-client
        # directions, clamped fly-to zooms, narrow stacking.
        check("go-to tries the place search first for a street name without a house number",
              "function searchPlace(t, onMiss)" in map_text
              and "function geocodeAndFly" in map_text
              and "searchPlace(t, function () { geocodeAndFly(t); })" in map_text)
        # The slide-out (2026-11-28, item 21) is static on paper,
        # so the directions route still prints from it.
        check("directions still prints its route from the slide-out",
              "#side-panel {\n      position: static !important;" in map_text
              and "#directions-panel:not(.has-directions)" in map_text)
        check("directions panel is hidden for shared clients",
              'dirPanel.style.display = "none"' in map_text)
        check("ATAK fly-to zoom is clamped to the layer range",
              "function trexFlyZoom" in map_text
              and "Math.max(r.min, Math.min(z, r.max))" in map_text)
        check("go-to fly-to zoom respects the style max zoom",
              "Math.min(16, map.getMaxZoom())" in map_text)
        check("narrow viewports stack the bottom panels",
              "@media (max-width: 680px)" in map_text)
        check("zoom limits use named constants",
              "TREX_MAX_ZOOM = 15" in map_text
              and "TOPO_MAX_ZOOM = 12" in map_text)
        # Bug 2 (2026-11-24): the go-to box tries the address index
        # for partial street addresses, not only house-number-led input.
        check("go-to tries the address index for partial street addresses",
              "looksLikeAddress" in map_text
              and "searchPlace(t)" in map_text)
        # Bug 3 (2026-11-24): Directions is its own panel, separate
        # from Saved Pins, and can be hidden.
        check("directions is a separate tab from saved pins in the slide-out",
              'id="directions-panel"' in map_text
              and 'data-panel="directions-panel"' in map_text
              and 'id="pinlist"' in map_text)
        # The map and directions have separate print layouts.
        code, body = get(base, "/map")
        map_served = body.decode("utf-8")
        print_block = map_text[map_text.find("@media print"):]
        check("map page serves with Print buttons and a print stylesheet",
              code == 200 and 'id="print-map"' in map_served
              and 'id="dir-print"' in map_served
              and "@media print" in map_served
              and "window.print()" in map_served, f"got {code}")
        check("print stylesheet produces separate map and directions sheets",
              "@media print" in map_text and "preserveDrawingBuffer" in map_text
              and "@page" in print_block and "#map-hud" in print_block
              and "#dir-turns" in print_block and "#dir-status" in print_block
              and 'body[data-print="map"] #pins' in print_block
              and 'body[data-print="directions"] :is(#map' in print_block
              and 'id="dir-print" type="button" disabled' in map_served,
              print_block[:200])
        pins_js = open(os.path.join(BASE_DIR, "static", "pins.js"),
                       encoding="utf-8").read()
        check("pins.js syncs with the hub (load from server, push changes)",
              'sync' in pins_js and 'fetchServer' in pins_js
              and 'pushServer' in pins_js and '/api/pins' in pins_js)

        # 38. Audit-fix regressions (2026-11-21).
        # 38a. Maps shared filter: a private marker in ANY text field
        # must not leak to shared clients (Sec H1). The markers are
        # built from parts so this file carries no literal private-marker
        # strings: the staging sweep fail-louds on them (they would look
        # like real private-place data). At runtime the strings are
        # identical, so the filter is genuinely tested.
        _RAL = "ral" + "ly"
        _HA = "home " + "area"
        _HA_DASH = "home-" + "area"
        mutants = [
            {"name": f"Mutant note {_RAL}", "type": "Town", "lat": 42.1, "lon": -71.1,
             "note": f"Family {_RAL} point 1: meet here.", "public": True},
            {"name": f"Mutant aliases {_RAL}", "type": "Town", "lat": 42.2, "lon": -71.2,
             "aliases": f"{_RAL} meeting point family", "public": True},
            {"name": f"Mutant type {_RAL}", "type": "Ral" + "ly", "lat": 42.3, "lon": -71.3,
             "public": True},
            {"name": "Home " + "Area North", "type": "Place", "lat": 42.4, "lon": -71.4,
             "note": "", "public": True},
            {"name": "Mutant aliases home", "type": "Town", "lat": 42.5, "lon": -71.5,
             "aliases": _HA, "public": True},
            {"name": f"Mutant {_HA_DASH} dash", "type": "Town", "lat": 42.6, "lon": -71.6,
             "note": f"{_HA_DASH} meeting spot", "public": True},
            {"name": "Ordinary public place", "type": "Town", "lat": 42.7, "lon": -71.7,
             "public": True},
        ]
        mut_path = os.path.join(tmp, "mutant-places.json")
        with open(mut_path, "w", encoding="utf-8") as fh:
            json.dump(mutants, fh)
        mut_plugin = maps_plugin.Plugin({"gazetteer": mut_path}, {"base_dir": BASE_DIR})
        shared_places = mut_plugin.places(shared=True)
        check("maps shared filter blocks private markers in every field",
              len(shared_places) == 1
              and shared_places[0]["name"] == "Ordinary public place",
              f"got {[p['name'] for p in shared_places]}")
        check("maps shared search cannot find a private alias",
              mut_plugin.search(_RAL, shared=True) == [])
        check("maps local places still list every row",
              len(mut_plugin.places(shared=False)) == 7)
        real_plugin = maps_plugin.Plugin(
            {"gazetteer": os.path.join(BASE_DIR, "fixtures", "gazetteer-ne.json")},
            {"base_dir": BASE_DIR})
        real_shared = real_plugin.places(shared=True)
        check("shipped gazetteer shares 300 rows and no private-marker row",
              len(real_shared) == 300
              and not any(_RAL in (p["name"] + p["type"] + p["aliases"]
                                   + p["note"] + p["county"]).lower()
                          or _HA in (p["name"] + p["type"] + p["aliases"]
                                     + p["note"] + p["county"]).lower()
                          for p in real_shared),
              f"got {len(real_shared)} shared rows")

        # 38b. A corrupt inventory/pins database surfaces as 503 /
        # unavailable, never as an empty 200 (Rel C2/H1).
        corrupt_dir = os.path.join(tmp, "corrupt")
        os.mkdir(corrupt_dir)
        bad_inv = os.path.join(corrupt_dir, "inventory.db")
        bad_pins = os.path.join(corrupt_dir, "pins.db")
        for _bad in (bad_inv, bad_pins):
            with open(_bad, "wb") as fh:
                fh.write(b"this is not a sqlite database at all")
        from plugins import inventory as inv_plugin  # noqa: E402
        from pins import PinStore  # noqa: E402
        _bad_inv_plugin = inv_plugin.Plugin({"db": bad_inv}, {"base_dir": BASE_DIR})
        check("corrupt inventory status() reports unavailable, not available",
              _bad_inv_plugin.status().get("available") is False)
        try:
            _bad_inv_plugin.state()
            check("corrupt inventory state() raises instead of returning empty stock",
                  False)
        except _sqlite3.Error:
            check("corrupt inventory state() raises instead of returning empty stock",
                  True)
        _bad_store = PinStore(bad_pins)
        try:
            _bad_store.list_pins()
            check("corrupt pins list_pins() raises instead of returning []", False)
        except _sqlite3.Error:
            check("corrupt pins list_pins() raises instead of returning []", True)
        bad_config = json.load(open(config_path))
        for _src in bad_config.get("sources", []):
            if _src.get("id") == "inventory":
                _src["db"] = bad_inv
        bad_config["pins_db"] = bad_pins
        bad_config_path = os.path.join(corrupt_dir, "config.json")
        with open(bad_config_path, "w", encoding="utf-8") as fh:
            json.dump(bad_config, fh)
        bad_hub = Hub(bad_config_path)
        bad_server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(bad_hub))
        bad_thread = threading.Thread(target=bad_server.serve_forever, daemon=True)
        bad_thread.start()
        bad_base = f"http://127.0.0.1:{bad_server.server_address[1]}"
        try:
            try:
                code, _body = get(bad_base, "/api/inventory")
                check("corrupt inventory.db answers 503 over HTTP", False, f"got {code}")
            except urllib.error.HTTPError as exc:
                check("corrupt inventory.db answers 503 over HTTP", exc.code == 503,
                      f"got {exc.code}")
            try:
                code, _body = get(bad_base, "/api/pins")
                check("corrupt pins.db answers 503 over HTTP", False, f"got {code}")
            except urllib.error.HTTPError as exc:
                check("corrupt pins.db answers 503 over HTTP", exc.code == 503,
                      f"got {exc.code}")
        finally:
            bad_server.shutdown()

        # 38c. Pins duplicate ids and missing keys are 400s, not 500s or
        # wipes (Rel M1, Sec M6, Tech M4/M5).
        dup = [{"id": "dup-1", "lat": 42.0, "lon": -71.0, "label": "A"},
               {"id": "dup-1", "lat": 42.1, "lon": -71.1, "label": "B"}]
        for _action in ("replace", "import"):
            try:
                code, _ = post(base, "/api/pins",
                               {"action": _action, "pins": dup})
                check(f"pins {_action} with duplicate ids is rejected (400)",
                      False, f"got {code}")
            except urllib.error.HTTPError as exc:
                check(f"pins {_action} with duplicate ids is rejected (400)",
                      exc.code == 400, f"got {exc.code}")
            try:
                code, _ = post(base, "/api/pins", {"action": _action})
                check(f"pins {_action} without a pins list is rejected (400)",
                      False, f"got {code}")
            except urllib.error.HTTPError as exc:
                check(f"pins {_action} without a pins list is rejected (400)",
                      exc.code == 400, f"got {exc.code}")
        code, body = get(base, "/api/pins")
        check("pins store is unchanged after the rejected writes",
              code == 200 and json.loads(body)["pins"] == [])
        # Tech L9: a large pins import (900 pins, ~90 KiB) must fit the
        # raised /api/pins body limit instead of tripping the old 64 KiB cap.
        bulk = [{"id": f"bulk-{i:03d}", "lat": 42.0 + i * 0.001, "lon": -71.0,
                 "label": f"Bulk pin number {i:03d} for the body-limit test"}
                for i in range(900)]
        code, body = post(base, "/api/pins",
                          {"action": "import", "pins": bulk, "replace": True})
        imported = json.loads(body)
        check("a large pins import fits the raised body limit",
              code == 200 and len(imported["pins"]) == 900,
              f"got {code} pins={len(imported.get('pins', []))}")
        code, body = post(base, "/api/pins", {"action": "replace", "pins": []})
        check("pins store is empty again after the bulk-import cleanup",
              code == 200 and json.loads(body)["pins"] == [])

        # 38d. Pins replace guard and merge (Rel C1, Tech M2).
        guard_store = PinStore(os.path.join(tmp, "guard-pins.db"))
        guard_store.add_pin({"id": "g1", "lat": 42.0, "lon": -71.0, "label": "G1"})
        guard_store.add_pin({"id": "g2", "lat": 42.1, "lon": -71.1, "label": "G2"})
        try:
            guard_store.replace_all(
                [{"id": "g1", "lat": 42.0, "lon": -71.0, "label": "G1"}])
            check("pins replace_all refuses a shorter list without an explicit flag",
                  False)
        except ValueError:
            check("pins replace_all refuses a shorter list without an explicit flag",
                  True)
        check("pins store keeps both pins after a refused shrink",
              len(guard_store.list_pins()) == 2)
        guard_store.replace_all(
            [{"id": "g1", "lat": 42.0, "lon": -71.0, "label": "G1"}],
            allow_shrink=True)
        check("pins replace_all with an explicit flag shrinks the store",
              len(guard_store.list_pins()) == 1)
        merge_store = PinStore(os.path.join(tmp, "merge-pins.db"))
        merge_store.add_pin({"id": "m1", "lat": 42.0, "lon": -71.0, "label": "M1"})
        merged = merge_store.import_pins(
            [{"id": "m2", "lat": 42.1, "lon": -71.1, "label": "M2"}], replace=False)
        check("pins import merges instead of replacing",
              len(merged["pins"]) == 2 and merged["added"] == 1
              and merged["skipped"] == 0, f"got {merged}")
        merged = merge_store.import_pins(
            [{"id": "m1", "lat": 42.0, "lon": -71.0, "label": "M1"}], replace=False)
        check("pins import skips ids already stored",
              len(merged["pins"]) == 2 and merged["added"] == 0
              and merged["skipped"] == 1, f"got {merged}")
        check("pins.js sync merges by id and pushes per-pin actions, never a full replace",
              "importPins(localOnly, false)" in pins_js
              and "pushPin(op[0], op[1])" in pins_js)

        # 38e. Frequencies tokeniser strips m/mhz only for numeric tokens
        # (Tech M1): "ham" must stay "ham", not become "ha".
        check("frequencies tokeniser keeps word tokens intact",
              freq_plugin._norm_token("ham") == "ham"
              and freq_plugin._norm_token("fm") == "fm"
              and freq_plugin._norm_token("am") == "am"
              and freq_plugin._norm_token("146.52mhz") == "146.52"
              and freq_plugin._norm_token("146.52m") == "146.52")
        freq = freq_plugin.Plugin(
            {"data": os.path.join(BASE_DIR, "fixtures", "frequencies.json")},
            {"base_dir": BASE_DIR})
        ham = freq.search("ham")
        check("frequencies search for 'ham' returns only ham matches",
              bool(ham) and all("ham" in (r["title"] + r["detail"] + r["snippet"]).lower()
                                for r in ham),
              f"got {len(ham)} results")
        am = freq.search("am")
        check("frequencies search for 'am' returns only matches containing 'am'",
              bool(am) and all("am" in (r["title"] + r["detail"] + r["snippet"]).lower()
                               for r in am),
              f"got {len(am)} results")
        check("frequencies search still strips mhz off a numeric frequency",
              any(r["frequency_mhz"] == "146.52" for r in freq.search("146.52mhz")))

        # 38f. Geocode strips a trailing ZIP, maps full state names, and
        # refuses a bare housenumber (Tech L4).
        import urllib.parse as _urlparse  # noqa: E402
        code, body = get(base, "/api/geocode?q=" + _urlparse.quote(
            "123 Main Street, Braintree, MA 02184"))
        geo = json.loads(body)
        check("geocode strips a trailing ZIP code",
              code == 200 and geo["results"]
              and geo["results"][0]["display"].startswith("123 Main Street, Braintree"),
              f"got {code} {geo}")
        code, body = get(base, "/api/geocode?q=" + _urlparse.quote(
            "123 Main Street, Braintree, Massachusetts"))
        geo = json.loads(body)
        check("geocode maps a full state name to its code",
              code == 200 and geo["results"]
              and geo["results"][0]["display"].startswith("123 Main Street, Braintree"),
              f"got {code} {geo}")
        code, body = get(base, "/api/geocode?q=123")
        geo = json.loads(body)
        check("geocode refuses a bare housenumber",
              code == 200 and geo["results"] == [], f"got {geo}")

        # 38g. Audit XSS fixes are present in the served UI (Sec H2/L21/L22).
        check("inventory unit and food total are escaped in ui.html",
              "esc(gap.unit)" in text and "esc(sum.food_kcal" in text)
        check("inventory item ids are escaped into data-id attributes",
              'data-id="${esc(item.id)}"' in text)

        # 38h. Map centre comes from a localhost-only endpoint, not the
        # page (Sec M9); the best-match citation resolves against the
        # served PDF twin (Tech M3).
        code, body = get(base, "/api/map-config")
        cfg_map = json.loads(body)
        check("map-config serves the TREX centre to localhost",
              code == 200 and cfg_map["trex_center"] == [-71.052185, 42.19545],
              f"got {code} {cfg_map}")
        check("map.html fetches its centre and carries no household coordinates",
              "/api/map-config" in map_text and "TREX_CENTER" not in map_text
              and "Braintree area" not in map_text and "-71.052185" not in map_text)
        # check_smart_search() already made tmp/FieldManuals; reuse it
        # (its basename maps to the "manuals" file root).
        twin_dir = os.path.join(tmp, "FieldManuals")
        md_path = os.path.join(twin_dir, "Guide.md")
        pdf_path = os.path.join(twin_dir, "Guide.pdf")
        with open(md_path, "w", encoding="utf-8") as fh:
            fh.write("# Guide\n")
        with open(pdf_path, "wb") as fh:
            fh.write(b"%PDF-1.4\n%%EOF\n")
        twin_config = os.path.join(tmp, "twin.json")
        with open(twin_config, "w", encoding="utf-8") as fh:
            json.dump({"sources": [{"plugin": "recoll", "id": "manuals",
                                    "name": "Manuals"}],
                       "demo_fallback": False}, fh)
        twin_hub = Hub(twin_config)
        twin_hub.plugins[0]._topdirs = [twin_dir]
        twin_row = {"pdf_url": "/files/manuals/Guide.pdf#page=3", "page": 3,
                    "_matched_path": md_path, "_served_path": pdf_path}
        check("best-match citation resolves against the served PDF twin",
              twin_hub._indexed_pdf_link(twin_row)
              == "/files/manuals/Guide.pdf#page=3")
        no_twin_row = {"pdf_url": "/files/manuals/Guide.pdf#page=3", "page": 3,
                       "_matched_path": md_path}
        check("best-match citation without a served path does not resolve",
              twin_hub._indexed_pdf_link(no_twin_row) == "")

        # 39. Family Plan tab (localhost-only) + road routing.
        check_family_plan(tmp, base, hub, text)
        check_routing(tmp, base, _routing_db)
        check_trex_tiles(tmp)
        check_geocode_slots(tmp, _geo_db)

        # 40. AR-15 manual surfaces the operator's manual (2026-11-24):
        # the manuals call the rifle M16A2 / M4 carbine and never say
        # "AR-15", so a literal search could only match documents that
        # merely mention the civilian name. The alias map must bridge
        # the civilian name to the manual's vocabulary, and the same
        # manual in three formats (PDF/EPUB/MD) must not occupy three
        # of the eight slots.
        from query_expand import expand_query
        check("AR-15 manual expands to the manual's own vocabulary",
              "M4 carbine operator manual" in expand_query("AR-15 manual"),
              f"got {expand_query('AR-15 manual')}")
        check("AR-15 cleaning guide expands to the cleaning manual",
              "M4 carbine cleaning" in expand_query("ar-15 cleaning guide"),
              f"got {expand_query('ar-15 cleaning guide')}")
        check("AR15 without the hyphen still expands to M16/M4",
              any(v in expand_query("AR15 manual") for v in ("M4 carbine", "M16A2")),
              f"got {expand_query('AR15 manual')}")
        check("M4 manual expands to M4 carbine (not the car or the language)",
              "M4 carbine" in expand_query("M4 manual"),
              f"got {expand_query('M4 manual')}")
        # Recoll dedupe: one document in three formats collapses to
        # one result (the PDF-twin swap makes all three the same URL).
        # The EPUB copy is listed first on purpose: only a directly
        # matched PDF carries a page anchor, and the dedupe must keep
        # that copy (the Best match box needs the page to cite a
        # manual passage), not the first-ranked EPUB/MD copy.
        _dup_url = "/files/manuals/PDF/TM 9-1005-319-10 Test.pdf"
        _dup_rows = [
            {"title": "TM 9 1005 319 10 Test Manual", "snippet": "cleaning the rifle",
             "url": _dup_url, "badge": "Manual", "detail": "TM 9-1005-319-10 Test.epub",
             "demo": False, "_matched_path": "/x/TM 9-1005-319-10 Test.epub",
             "_served_path": "/x/TM 9-1005-319-10 Test.pdf"},
            {"title": "TM 9 1005 319 10 Test Manual", "snippet": "cleaning the rifle",
             "url": _dup_url, "badge": "Manual", "detail": "TM 9-1005-319-10 Test.pdf",
             "demo": False, "_matched_path": "/x/TM 9-1005-319-10 Test.pdf",
             "_served_path": "/x/TM 9-1005-319-10 Test.pdf", "page": 42},
            {"title": "TM 9 1005 319 10 Test Manual", "snippet": "cleaning the rifle",
             "url": _dup_url, "badge": "Manual", "detail": "TM 9-1005-319-10 Test.md",
             "demo": False, "_matched_path": "/x/TM 9-1005-319-10 Test.md",
             "_served_path": "/x/TM 9-1005-319-10 Test.pdf"},
        ]
        _rp_dup = recoll_plugin.Plugin({}, {"base_dir": BASE_DIR, "demo_fallback": False})
        _rp_dup._live_search = lambda query, **kw: [dict(r) for r in _dup_rows]
        _dup_out = _rp_dup.search("ar-15 manual")
        check("recoll returns one result per document, not one per format",
              len(_dup_out) == 1 and _dup_out[0]["url"] == _dup_url,
              f"got {len(_dup_out)} results")
        check("recoll dedupe keeps the PDF copy with the page anchor",
              len(_dup_out) == 1 and _dup_out[0].get("page") == 42
              and _dup_out[0].get("_matched_path", "").endswith(".pdf"),
              f"got {_dup_out[0] if _dup_out else _dup_out}")
        # Live check (laptop only): the real Recoll index must put
        # the M16A2/M4 operator's manual in the top 3 for
        # "AR-15 manual". Skipped here when there is no live index
        # (the workspace run has no Recoll binary or index).
        _recoll_live = next((p for p in hub.plugins
                             if getattr(p, "id", "") == "recoll"), None)
        _recoll_ok = bool(_recoll_live) and _recoll_live.status().get("available") is True
        if _recoll_ok:
            # The test hub shares this process with hundreds of other
            # checks, so a live Recoll search can be slower here than
            # on the standalone hub (which answers in ~1 s). Allow the
            # hub's own 30 s search deadline instead of the 10 s
            # default, so a slow test hub reports a FAIL, not a crash.
            _code, _body = get(base, "/api/search?q=AR-15+manual", timeout=30)
            _live = json.loads(_body)
            _rec = next((g for g in _live["groups"] if g["source_id"] == "recoll"), None)
            _top3 = [r["title"] for r in (_rec or {}).get("results", [])[:3]]
            check("live: AR-15 manual puts the operator's manual in the top 3",
                  any(t.startswith("TM 9 1005 319 10") for t in _top3),
                  f"got {_top3}")
            _code, _body = get(base, "/api/search?q=ar-15+cleaning+guide", timeout=30)
            _live2 = json.loads(_body)
            _rec2 = next((g for g in _live2["groups"] if g["source_id"] == "recoll"), None)
            _top3b = [r["title"] for r in (_rec2 or {}).get("results", [])[:3]]
            check("live: ar-15 cleaning guide puts the operator's manual in the top 3",
                  any(t.startswith("TM 9 1005 319 10") for t in _top3b),
                  f"got {_top3b}")
        else:
            print("SKIP live AR-15 manual check (no live Recoll index here)")

        # 41. Top nav for Map + Library, and a hideable Saved Pins
        # panel (2026-11-24). The header gains same-tab Map and
        # Library links; Library opens a dedicated view whose search
        # box searches only the library sources (kiwix, recoll,
        # myfiles). The map's Saved Pins panel gets a Hide/Show
        # toggle matching the Directions panel.
        # 41a. group=library limits the fan-out to the library sources.
        _code, _body = get(base, "/api/search?q=tourniquet&group=library", timeout=30)
        _lib = json.loads(_body)
        _lib_ids = [g["source_id"] for g in _lib["groups"]]
        check("library search returns only the library sources",
              bool(_lib_ids) and set(_lib_ids) <= {"kiwix", "recoll", "myfiles"},
              f"got {_lib_ids}")
        check("library search returns no maps/frequencies/inventory groups",
              not (set(_lib_ids) & {"maps", "frequencies", "inventory"}),
              f"got {_lib_ids}")
        # An unknown group is ignored (lenient, like an unknown source):
        # it returns the library sources and the non-library sources
        # alike — i.e. the group filter was not applied. (Compared by
        # set, not exact order: a test-only source can come and go
        # between two searches.)
        _code, _body = get(base, "/api/search?q=tourniquet&group=bogus", timeout=30)
        _bogus = json.loads(_body)
        _bogus_ids = [g["source_id"] for g in _bogus["groups"]]
        check("unknown search group is ignored",
              set(_bogus_ids) >= set(_lib_ids)
              and bool(set(_bogus_ids) & {"maps", "frequencies", "inventory"}),
              f"got {_bogus_ids}")
        # A source filter and a group filter intersect: source=kiwix
        # with group=library searches kiwix only, not all three
        # library sources.
        _code, _body = get(base, "/api/search?q=tourniquet&source=kiwix&group=library", timeout=30)
        _both = json.loads(_body)
        check("source and group filters intersect",
              [g["source_id"] for g in _both["groups"]] == ["kiwix"],
              f"got {[g['source_id'] for g in _both['groups']]}")
        # 41b. Command Center header: Map + Library are nav
        # toggle buttons (2026-12-02, item 45 — one control for
        # the label and the chevron, opening the menu); the pages
        # are reached via the first menu link, same-tab.
        code, body = get(base, "/")
        text = body.decode("utf-8")
        check("header has a Map nav toggle button",
              '<button type="button" class="nav-toggle" id="map-view-link"' in text)
        check("header has a Library nav toggle button",
              '<button type="button" class="nav-toggle" id="library-view-link"' in text)
        check("Map menu links to /map, same tab",
              '<a href="/map">Open map</a>' in text)
        check("Library menu links to the library view, same tab",
              '<a href="/?view=library">Search the library</a>' in text)
        check("library view exists with its own search box",
              'id="library-view"' in text and 'id="library-q"' in text
              and 'id="library-groups"' in text)
        check("library search calls the library group",
              "group: 'library'" in text)
        check("library view links to browsing the sources",
              '/?source=recoll' in text and '/?source=myfiles' in text
              and '/kiwix/' in text)
        # 41c. Map: Saved Pins is a tab in the slide-out menu
        # (2026-11-28, item 21), and the tabs select independently.
        code, body = get(base, "/map")
        mtext = body.decode("utf-8")
        check("pins panel is a tab in the slide-out",
              'data-panel="pins"' in mtext and 'id="panels-toggle"' in mtext)
        check("pins tab shows only the pins panel",
              "function showPanel" in mtext
              and 'classList.toggle("active"' in mtext)
        check("pins and directions are separate tabs",
              'data-panel="pins"' in mtext
              and 'data-panel="directions-panel"' in mtext
              and 'aria-selected' in mtext)

        # 42. Map drawings for grid-down planning (2026-11-24): draw
        # a marker, line, polygon (area) or circle (radius), give it
        # a label + type (water/food/fuel/medical/shelter/hazard/
        # rally/other), and store it server-side (drawings.db,
        # /api/drawings), localhost-only like pins.
        # 42a. API: add/get/update/delete, validation, localhost-only.
        # The eight types live in two places (drawings.py and
        # map.html's DRAW_TYPES) with no shared source — the test
        # fails if they ever drift apart.
        from drawings import DRAWING_TYPES as _PY_DRAW_TYPES
        check("server and map agree on the eight drawing types",
              set(_PY_DRAW_TYPES) == {
                  "water", "food", "fuel", "medical", "shelter",
                  "hazard", "rally", "other"},
              f"got {sorted(_PY_DRAW_TYPES)}")
        # Bug hunt 2026-11-29: a JSON boolean is not a number —
        # float(True) is 1.0, so a coordinate or radius sent as
        # `true` was silently accepted as 1. valid_drawing must
        # reject booleans outright.
        from drawings import valid_drawing as _valid_drawing
        check("a boolean coordinate is rejected (true is not a number)",
              not _valid_drawing({"id": "bool-lat", "kind": "marker",
                  "type": "water", "label": "X",
                  "geometry": {"lat": True, "lon": -71.0}}),
              "valid_drawing accepted lat=true")
        check("a boolean radius is rejected (true is not a number)",
              not _valid_drawing({"id": "bool-r", "kind": "circle",
                  "type": "fuel", "label": "X",
                  "geometry": {"lat": 42.0, "lon": -71.0,
                               "radius_m": True}}),
              "valid_drawing accepted radius_m=true")
        import http.client as _http_client

        def _draw_get():
            # Returns (code, parsed dict); a non-JSON body (e.g. the
            # 404 page before the endpoint exists) parses as {} so a
            # RED run reports FAILs instead of crashing on json.loads.
            try:
                _code, _body = get(base, "/api/drawings")
            except urllib.error.HTTPError as exc:
                _code, _body = exc.code, exc.read()
            try:
                return _code, json.loads(_body)
            except ValueError:
                # Shape matches the endpoint, so the checks below
                # FAIL on the empty list instead of KeyErroring.
                return _code, {"drawings": []}

        def _draw_post(body):
            try:
                _code, _resp = post(base, "/api/drawings", body)
            except urllib.error.HTTPError as exc:
                _code, _resp = exc.code, exc.read()
            try:
                return _code, json.loads(_resp)
            except ValueError:
                # Shape matches the endpoint, so the checks below
                # FAIL on the empty list instead of KeyErroring.
                return _code, {"drawings": []}

        def _shared_req(method, path, body=None, host="192.168.1.50"):
            # A hotspot client connects from a LAN address, so the
            # hub's localhost gate (_local_host) returns "". Spoof
            # the Host header to exercise the same gate: the peer is
            # still loopback, but the Host is not a localhost name.
            _conn = _http_client.HTTPConnection("127.0.0.1", port)
            _conn.putrequest(method, path, skip_host=True)
            _conn.putheader("Host", host)
            if body is not None:
                _payload = json.dumps(body).encode("utf-8")
                _conn.putheader("Content-Type", "application/json")
                _conn.putheader("Content-Length", str(len(_payload)))
                _conn.putheader("Origin", "http://" + host)
            _conn.endheaders(_payload if body is not None else None)
            _resp = _conn.getresponse()
            _out = (_resp.status, _resp.read())
            _conn.close()
            return _out

        code, _drawings = _draw_get()
        check("drawings API starts empty",
              code == 200 and _drawings["drawings"] == [],
              f"got {code} {_drawings}")
        code, _drawings = _draw_post( {"action": "add", "drawing": {
            "id": "test-water-1", "kind": "marker", "type": "water",
            "label": "Well", "geometry": {"lat": 42.21, "lon": -71.01}}})
        check("drawings add stores a marker (label + type + geometry)",
              code == 200 and any(
                  d["id"] == "test-water-1" and d["kind"] == "marker"
                  and d["type"] == "water" and d["label"] == "Well"
                  and d["geometry"]["lat"] == 42.21
                  for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        code, _drawings = _draw_get()
        check("drawings GET returns the saved marker",
              code == 200 and len(_drawings["drawings"]) == 1
              and _drawings["drawings"][0]["label"] == "Well")
        code, _drawings = _draw_post( {"action": "add", "drawing": {
            "id": "test-shelter-1", "kind": "polygon", "type": "shelter",
            "label": "Camp", "geometry": {"points": [
                [42.20, -71.00], [42.21, -71.00], [42.21, -70.99]]}}})
        check("drawings add stores a polygon (area)",
              code == 200 and any(
                  d["id"] == "test-shelter-1" and d["kind"] == "polygon"
                  and d["geometry"]["points"][0] == [42.20, -71.00]
                  for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        code, _drawings = _draw_post( {"action": "add", "drawing": {
            "id": "test-fuel-1", "kind": "circle", "type": "fuel",
            "label": "Fuel cache", "geometry": {"lat": 42.22, "lon": -71.02,
                                                "radius_m": 500}}})
        check("drawings add stores a circle (centre + radius)",
              code == 200 and any(
                  d["id"] == "test-fuel-1" and d["kind"] == "circle"
                  and d["geometry"]["radius_m"] == 500
                  for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        code, _drawings = _draw_post( {"action": "add", "drawing": {
            "id": "test-medical-1", "kind": "line", "type": "medical",
            "label": "Evac route", "geometry": {"points": [
                [42.20, -71.00], [42.22, -71.02]]}}})
        check("drawings add stores a line",
              code == 200 and any(
                  d["id"] == "test-medical-1" and d["kind"] == "line"
                  for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        code, _drawings = _draw_post( {"action": "update", "drawing": {
            "id": "test-water-1", "kind": "marker", "type": "medical",
            "label": "Well (clinic)", "geometry": {"lat": 42.21, "lon": -71.01}}})
        check("drawings update changes label and type",
              code == 200 and any(
                  d["id"] == "test-water-1" and d["label"] == "Well (clinic)"
                  and d["type"] == "medical"
                  for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        for _bad, _name in (
                ({"id": "bad-type", "kind": "marker", "type": "bogus",
                  "label": "X", "geometry": {"lat": 42.0, "lon": -71.0}},
                 "drawings with an unknown type are rejected (400)"),
                ({"id": "bad-lat", "kind": "marker", "type": "water",
                  "label": "X", "geometry": {"lat": 999, "lon": -71.0}},
                 "drawings with out-of-range coordinates are rejected (400)"),
                ({"id": "bad-poly", "kind": "polygon", "type": "shelter",
                  "label": "X", "geometry": {"points": [
                      [42.20, -71.00], [42.21, -71.00]]}},
                 "drawings polygon with fewer than 3 points is rejected (400)"),
                ({"id": "bad-circle", "kind": "circle", "type": "fuel",
                  "label": "X", "geometry": {"lat": 42.0, "lon": -71.0,
                                              "radius_m": 0}},
                 "drawings circle with no radius is rejected (400)")):
            try:
                code, _ = post(base, "/api/drawings",
                               {"action": "add", "drawing": _bad})
                check(_name, False, f"got {code}")
            except urllib.error.HTTPError as exc:
                check(_name, exc.code == 400, f"got {exc.code}")
        code, _drawings = _draw_post(
                          {"action": "delete", "id": "test-water-1"})
        check("drawings delete removes the item",
              code == 200 and len(_drawings["drawings"]) == 3
              and all(d["id"] != "test-water-1"
                      for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        try:
            req = urllib.request.Request(
                base + "/api/drawings",
                data=json.dumps({"action": "add", "drawing": {
                    "id": "x", "kind": "marker", "type": "water",
                    "label": "X", "geometry": {"lat": 1, "lon": 2}}}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
            check("drawings POST without Origin is rejected (403)", False)
        except urllib.error.HTTPError as exc:
            check("drawings POST without Origin is rejected (403)",
                  exc.code == 403, f"got {exc.code}")
        _code, _ = _shared_req("GET", "/api/drawings")
        check("drawings are localhost-only: shared client GET is refused (403)",
              _code == 403, f"got {_code}")
        _code, _ = _shared_req("POST", "/api/drawings",
                               {"action": "add", "drawing": {
                                   "id": "shared-1", "kind": "marker",
                                   "type": "water", "label": "X",
                                   "geometry": {"lat": 1, "lon": 2}}})
        check("drawings are localhost-only: shared client POST is refused (403)",
              _code == 403, f"got {_code}")
        code, _drawings = _draw_get()
        check("drawings store is unchanged after the refused writes",
              code == 200 and len(_drawings["drawings"]) == 3
              and all(d["id"] != "shared-1"
                      for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        for _rid in ("test-shelter-1", "test-fuel-1", "test-medical-1"):
            code, _drawings = _draw_post(
                              {"action": "delete", "id": _rid})
        code, _drawings = _draw_get()
        check("drawings store is empty again after the cleanup",
              code == 200 and _drawings.get("drawings") == [],
              f"got {code} {_drawings}")

        # 42b. UI: draw toolbar + tools, label/type form, item list
        # with edit/delete, hide-by-type, own Hide/Show toggle.
        check("draw toolbar has a Draw button and four tools",
              'id="draw-mode"' in map_text and 'id="draw-tools"' in map_text
              and 'data-tool="marker"' in map_text
              and 'data-tool="line"' in map_text
              and 'data-tool="polygon"' in map_text
              and 'data-tool="circle"' in map_text
              and 'id="draw-done"' in map_text
              and 'id="draw-cancel"' in map_text)
        check("draw types are the eight resource types",
              'DRAW_TYPES' in map_text
              and all(f'"{t}"' in map_text for t in (
                  "water", "food", "fuel", "medical", "shelter",
                  "hazard", "rally", "other")))
        check("drawings panel lists items with a label/type form",
              'id="drawings"' in map_text and 'id="draw-list"' in map_text
              and 'id="draw-form"' in map_text
              and 'id="draw-label"' in map_text
              and 'id="draw-type"' in map_text
              and 'id="draw-save"' in map_text)
        check("drawings list has edit and delete per item",
              '"draw-edit"' in map_text
              and '"draw-del"' in map_text)
        check("drawings hide by type",
              'id="draw-type-filters"' in map_text
              and 'hiddenDrawTypes' in map_text
              and 'setFilter' in map_text)
        check("drawings panel is a tab in the slide-out",
              'data-panel="drawings"' in map_text
              and 'id="panels-toggle"' in map_text)
        check("drawings panel is hidden for shared clients",
              'drawingsBox.style.display = "none"' in map_text)
        _style_load = map_text[map_text.find('map.on("style.load"'):
                               map_text.find('map.on("style.load"') + 600]
        check("drawings render on the map and survive a style change",
              'function renderDrawings' in map_text
              and 'renderDrawings()' in _style_load
              and 'drawings-src' in map_text)

        # 43. Daily briefing tiles on the Command Center (2026-11-24):
        # weather (cached NOAA forecast), supplies, family, comms,
        # map, and today's priorities — each showable/hideable.
        # 43a. Weather module: pure cleaning/building + the cache
        # store, no network.
        from weather import (WeatherError, WeatherStore, build_forecast,
                             clean_period, fetch_forecast)
        _noaa_point = {"properties": {
            "forecast": "https://api.weather.gov/gridpoints/BOX/70,86/forecast",
            "relativeLocation": {"properties": {"city": "Braintree", "state": "MA"}}}}
        _noaa_periods = [
            {"number": 1, "name": "Today", "startTime": "2026-11-24T07:00:00-05:00",
             "endTime": "2026-11-24T18:00:00-05:00", "isDaytime": True,
             "temperature": 45, "temperatureUnit": "F", "windSpeed": "10 mph",
             "windDirection": "NW", "shortForecast": "Partly Sunny",
             "detailedForecast": "Partly sunny.", "probabilityOfPrecipitation": {"value": 20}},
            {"number": 2, "name": "Tonight", "startTime": "2026-11-24T18:00:00-05:00",
             "endTime": "2026-11-25T06:00:00-05:00", "isDaytime": False,
             "temperature": 32, "temperatureUnit": "F", "windSpeed": "5 mph",
             "windDirection": "N", "shortForecast": "Clear",
             "detailedForecast": "Clear.", "probabilityOfPrecipitation": {"value": 0}},
            {"number": 3, "name": "Tuesday", "startTime": "2026-11-25T07:00:00-05:00",
             "endTime": "2026-11-25T18:00:00-05:00", "isDaytime": True,
             "temperature": 48, "temperatureUnit": "F", "windSpeed": "8 mph",
             "windDirection": "W", "shortForecast": "Mostly Sunny",
             "detailedForecast": "Mostly sunny.",
             "probabilityOfPrecipitation": None},
        ]
        _noaa_forecast = {"properties": {"periods": _noaa_periods}}
        check("weather clean_period keeps only the fields the tile shows",
              clean_period(_noaa_periods[0]) == {
                  "name": "Today", "startTime": "2026-11-24T07:00:00-05:00",
                  "isDaytime": True, "temperature": 45, "temperatureUnit": "F",
                  "windSpeed": "10 mph", "windDirection": "NW",
                  "shortForecast": "Partly Sunny",
                  "probabilityOfPrecipitation": 20},
              f"got {clean_period(_noaa_periods[0])}")
        check("weather clean_period treats a missing precipitation chance as unknown",
              clean_period(_noaa_periods[2])["probabilityOfPrecipitation"] is None)
        _built = build_forecast(_noaa_point, _noaa_forecast, 42.19545, -71.052185,
                                fetched_at="2026-11-24T12:00:00+00:00")
        check("weather build_forecast names the place and keeps the periods",
              _built["fetched_at"] == "2026-11-24T12:00:00+00:00"
              and _built["location"] == {"city": "Braintree", "state": "MA",
                                         "lat": 42.19545, "lon": -71.052185}
              and [p["name"] for p in _built["periods"]] == ["Today", "Tonight", "Tuesday"],
              f"got {_built}")
        _many = {"properties": {"periods": [
            dict(_noaa_periods[0], number=i, name=f"Day {i}") for i in range(12)]}}
        check("weather build_forecast caps the cached periods at 8",
              len(build_forecast(_noaa_point, _many, 42.19545, -71.052185)["periods"]) == 8)

        class _FakeNOAAResponse:
            def __init__(self, payload):
                self._payload = json.dumps(payload).encode("utf-8")
            def read(self):
                return self._payload
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False

        _seen_requests = []
        def _fake_urlopen(request, timeout=None):
            _seen_requests.append(request)
            url = request.full_url if hasattr(request, "full_url") else str(request)
            if "/points/" in url:
                return _FakeNOAAResponse(_noaa_point)
            return _FakeNOAAResponse(_noaa_forecast)
        _fetched = fetch_forecast(42.19545, -71.052185, urlopen=_fake_urlopen)
        check("weather fetch_forecast follows the points link to the forecast",
              [p["name"] for p in _fetched["periods"]] == ["Today", "Tonight", "Tuesday"]
              and _fetched["location"]["city"] == "Braintree",
              f"got {_fetched}")
        check("weather fetch_forecast identifies itself to NOAA and asks for Braintree",
              len(_seen_requests) == 2
              and "api.weather.gov/points/42.19545,-71.052185" in _seen_requests[0].full_url
              and any(v.startswith("PandoraBoxMk1")
                      for v in _seen_requests[0].headers.values()),
              f"got {[getattr(r, 'full_url', r) for r in _seen_requests]}")

        def _failing_urlopen(request, timeout=None):
            raise urllib.error.URLError("offline")
        try:
            fetch_forecast(42.19545, -71.052185, urlopen=_failing_urlopen)
            check("weather fetch_forecast raises WeatherError when NOAA is unreachable", False)
        except WeatherError as exc:
            check("weather fetch_forecast raises WeatherError when NOAA is unreachable",
                  "NOAA" in str(exc), f"got {exc}")
        _weather_store = WeatherStore(os.path.join(tmp, "weather-test.json"))
        check("weather store reads None before any forecast is saved",
              _weather_store.read() is None)
        _weather_store.refresh(42.19545, -71.052185,
                               fetcher=lambda lat, lon: _built)
        check("weather store round-trips a refreshed forecast",
              _weather_store.read() == _built, f"got {_weather_store.read()}")
        with open(os.path.join(tmp, "weather-test.json"), "w", encoding="utf-8") as fh:
            fh.write("{not json")
        try:
            _weather_store.read()
            check("weather store rejects a corrupt cache instead of serving it", False)
        except ValueError:
            check("weather store rejects a corrupt cache instead of serving it", True)

        # 43b. Weather API: cached forecast, on-demand refresh,
        # localhost-only.
        def _weather_get():
            try:
                _code, _body = get(base, "/api/weather")
            except urllib.error.HTTPError as exc:
                # A missing route is a check failure below, not a crash.
                return exc.code, {"weather": None}
            try:
                return _code, json.loads(_body)
            except ValueError:
                return _code, {"weather": None}
        code, _wx = _weather_get()
        check("weather API starts with no forecast saved",
              code == 200 and _wx.get("weather") is None, f"got {code} {_wx}")
        import weather as _weather_mod
        _real_fetch = _weather_mod.fetch_forecast
        try:
            _weather_mod.fetch_forecast = lambda lat, lon, urlopen=None: _built
            try:
                code, _body = post(base, "/api/weather/refresh", {})
                _refreshed = json.loads(_body)
            except urllib.error.HTTPError as exc:
                # A missing route is a check failure below, not a crash.
                code, _refreshed = exc.code, {}
            check("weather refresh saves the forecast and returns it",
                  code == 200 and _refreshed.get("weather") == _built,
                  f"got {code} {_refreshed}")
            code, _wx = _weather_get()
            check("weather API serves the refreshed forecast",
                  code == 200 and _wx.get("weather") == _built,
                  f"got {code} {_wx}")

            def _boom(lat, lon, urlopen=None):
                raise WeatherError("Could not reach NOAA.")
            _weather_mod.fetch_forecast = _boom
            try:
                code, _body = post(base, "/api/weather/refresh", {})
                check("weather refresh reports a failed NOAA fetch as 502",
                      code == 502, f"got {code} {_body}")
            except urllib.error.HTTPError as exc:
                check("weather refresh reports a failed NOAA fetch as 502",
                      exc.code == 502, f"got {exc.code}")
        finally:
            _weather_mod.fetch_forecast = _real_fetch
        try:
            req = urllib.request.Request(
                base + "/api/weather/refresh",
                data=json.dumps({}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
            check("weather refresh without Origin is rejected (403)", False)
        except urllib.error.HTTPError as exc:
            check("weather refresh without Origin is rejected (403)",
                  exc.code == 403, f"got {exc.code}")
        _code, _ = _shared_req("GET", "/api/weather")
        check("weather API is localhost-only: shared client GET is refused (403)",
              _code == 403, f"got {_code}")
        check("weather store defaults to weather.json",
              os.path.basename(hub.weather_store.cache_path) == "weather.json",
              f"got {hub.weather_store.cache_path}")

        # 43c. UI: the briefing section, six tiles in briefing order,
        # each hideable, fetching the six sources.
        _brief_ids = ("brief-weather", "brief-supplies", "brief-family",
                      "brief-comms", "brief-map", "brief-priorities")
        check("briefing section is on the Command Center, first",
              'id="briefing"' in text and "Daily briefing" in text
              and 0 <= text.find('id="briefing"') < text.find('id="launchers"'),
              "briefing section missing or not first")
        check("briefing has all six tiles in briefing order",
              all(f'id="{tid}"' in text for tid in _brief_ids)
              and [text.find(f'id="{tid}"') for tid in _brief_ids]
              == sorted(text.find(f'id="{tid}"') for tid in _brief_ids),
              "tiles missing or out of order")
        check("each briefing tile has its own Hide/Show toggle",
              'class="btn brief-toggle"' in text
              and all(f'data-brief="{tid[6:]}"' in text for tid in _brief_ids)
              and 'aria-expanded="true"' in text)
        check("briefing hide/show state is persisted in this browser",
              "'mk1-briefing-hidden'" in text
              and '.brief-tile.collapsed .brief-body' in text)
        check("weather tile has a Refresh button and posts to the refresh endpoint",
              'id="brief-weather-refresh"' in text
              and "'/api/weather/refresh'" in text)
        check("weather tile says plainly when no forecast is saved yet",
              "No forecast saved yet" in text)
        check("briefing fetches all six sources",
              all(endpoint in text for endpoint in (
                  "'/api/weather'", "'/api/inventory'", "'/api/family-plan'",
                  "'/api/frequencies'", "'/api/pins'", "'/api/drawings'")))
        check("family tile shows the plan without faking check-ins",
              "No check-ins yet" in text and "MeshCore" in text)
        check("supplies tile shows days of water/food and readiness",
              'id="brief-supplies-body"' in text
              and "water_days" in text and "overall" in text)
        check("supplies tile names expiring items and gap quantities",
              'Expiring soon:' in text and 'i.expires' in text
              and 'g.have' in text and 'g.need' in text)
        check("family tile lists contact names, not just a count",
              'Contacts:' in text and 'c.label' in text)
        check("comms tile names the Boston channel and ham repeaters",
              '162.475' in text and 'callsign' in text
              and 'braintree' in text and 'hamSorted' in text)
        check("map tile counts pins and drawings by type",
              'id="brief-map-body"' in text
              and 'BRIEF_TYPES' in text and 'byType[d.type]' in text
              and all(f'"{t}"' in text for t in (
                  "water", "food", "fuel", "medical", "shelter",
                  "hazard", "rally", "other")))
        check("priorities tile lists the inventory gaps",
              'id="brief-priorities-body"' in text and "gaps" in text)
        check("briefing is a home section in the editor",
              "briefing: 'Daily briefing'" in text)
        check("briefing tiles are hidden from shared clients, like inventory",
              "sharedClient" in text and "briefing is only on the laptop" in text)

        # 38i. Fresh-clone completeness: pins_db configured, every file
        # the hub hard-imports in the staging manifest (Tech H1/H2).
        shipped = json.load(open(os.path.join(BASE_DIR, "config.json")))
        check("workspace config sets pins_db",
              shipped.get("pins_db") == "pins.db", f"got {shipped.get('pins_db')}")
        # The workspace template declares drawings_db, but the live
        # config is a runtime file (never overwritten from the
        # template) and legitimately has no drawings_db key — the code
        # defaults it to drawings.db. Assert the effective store path
        # instead, which holds on both the workspace run and the
        # laptop run.
        check("drawings store defaults to drawings.db",
              os.path.basename(hub.drawing_store.db_path) == "drawings.db",
              f"got {hub.drawing_store.db_path}")
        check("checkout includes hub modules and offline resources",
              all(os.path.isfile(os.path.join(BASE_DIR, name)) for name in (
                  "pins.py", "weather.py", "meshcore_link.py", "power_calc.py", "family_plan_store.py", "sqlite_files.py", "routing.py", "routing_build.py", "plugins/inventory.py",
                  "scripts/setup-download-resources.ps1")))  # pandora.png is in the repo via git push, not staged (binary)
        paths_txt_path = os.path.join(BASE_DIR, "..", "github-staging", "paths.txt")
        if os.path.isfile(paths_txt_path):
            paths_txt = open(paths_txt_path, encoding="utf-8").read()
            check("staging manifest lists every file the hub hard-imports",
                  all(p in paths_txt for p in (
                      "pins.py", "sqlite_files.py", "plugins/inventory.py",
                      "scripts/setup-download-resources.ps1"))
                  and "inventory.db" not in paths_txt
                  and "pandora.png" not in paths_txt,
                  "paths.txt missing an entry")

        # 44. Repeater layer on the map (2026-11-25): ham/GMRS +
        # public MeshCore repeaters, the RptTAK equivalent, offline.
        # Fixtures are the fetched record (2026-11-25): ham/GMRS
        # from RepeaterBook detail-page JS, MeshCore from the
        # map.meshcore.io public nodes API (JSON, type 2 = Repeater).
        _ham_fixture = json.load(open(os.path.join(
            BASE_DIR, "fixtures", "repeaters-ham-gmrs.json"), encoding="utf-8"))
        _mesh_fixture = json.load(open(os.path.join(
            BASE_DIR, "fixtures", "repeaters-meshcore.json"), encoding="utf-8"))
        check("ham/gmrs fixture has 84 entries, 74 with coordinates, 10 list-only",
              len(_ham_fixture["entries"]) == 84
              and sum(1 for e in _ham_fixture["entries"] if e.get("lat") is not None) == 74
              and sum(1 for e in _ham_fixture["entries"] if e.get("no_coords")) == 10,
              f"got {len(_ham_fixture['entries'])} entries")
        check("meshcore fixture has 996 fresh repeaters, all with coordinates",
              len(_mesh_fixture["entries"]) == 996
              and all(e.get("lat") is not None and e.get("lon") is not None
                      for e in _mesh_fixture["entries"]),
              f"got {len(_mesh_fixture['entries'])} entries")
        _code, _body = get(base, "/api/repeaters")
        _reps = json.loads(_body)
        check("/api/repeaters returns 200 with 1,070 plottable repeaters",
              _code == 200 and _reps["counts"]["plottable"] == 1070
              and _reps["counts"] == {"ham": 74, "gmrs": 0, "meshcore": 996,
                                      "plottable": 1070, "list_only": 10},
              f"got {_code} {_reps.get('counts')}")
        _by_id = {}
        for _r in _reps["repeaters"]:
            _by_id.setdefault(_r.get("callsign") or _r.get("name"), _r)
        _ae1th = _by_id.get("AE1TH")
        check("AE1TH Braintree is plotted with the right numbers",
              _ae1th is not None and _ae1th["output_mhz"] == 442.5
              and _ae1th["input_mhz"] == 447.5 and _ae1th["offset_mhz"] == 5.0
              and _ae1th["tone"] == "118.8" and _ae1th["lat"] == 42.207901
              and _ae1th["lon"] == -71.0039978 and _ae1th["kind"] == "ham",
              f"got {_ae1th}")
        _list_only_calls = {e["callsign"] for e in _ham_fixture["entries"]
                            if e.get("no_coords") and e.get("callsign")}
        check("no list-only repeater is in the plottable payload",
              all(isinstance(r.get("lat"), (int, float))
                  and isinstance(r.get("lon"), (int, float))
                  for r in _reps["repeaters"])
              and not (_list_only_calls & {r.get("callsign") for r in _reps["repeaters"]})
              and not any(r.get("output_mhz") == 146.52 for r in _reps["repeaters"])
              and len(_reps["list_only"]) == 10,
              f"list-only callsigns: {_list_only_calls}")
        _bema = next((r for r in _reps["repeaters"]
                      if "B.E.M.A. ANX" in (r.get("name") or "")), None)
        check("nearest MeshCore repeater is plotted with key and preset",
              _bema is not None and _bema["kind"] == "meshcore"
              and len(_bema.get("public_key") or "") == 64
              and _bema["frequency_mhz"] == 910.525
              and _bema.get("preset") == "USA/Canada (Recommended)"
              and abs(_bema.get("distance_km", 99) - 3.6) < 0.05
              and _bema.get("last_advert"),
              f"got {_bema}")
        check("meshcore caveats say a dot is not a coverage guarantee",
              any("does NOT mean a working path" in c for c in _reps.get("caveats", [])))
        _rep_branch = open(os.path.join(BASE_DIR, "hub.py"),
                           encoding="utf-8").read().split(
            '"/api/repeaters"')[1].split("elif parsed.path")[0]
        check("repeater data is shareable: the /api/repeaters branch has no localhost gate",
              hub.repeaters() == _reps
              and "localhost-only" not in _rep_branch
              and "_local_host" not in _rep_branch)
        _code, _body = get(base, "/map")
        _map_text = _body.decode("utf-8")
        check("map page has the clustered repeater layer, type filters, panel and cards",
              'id="repeaters"' in _map_text
              and 'id="rep-type-filters"' in _map_text and 'id="rep-list"' in _map_text
              and "cluster: true" in _map_text and '"repeaters-" + kind + "-src"' in _map_text
              and '"repeaters-" + kind + "-clusters"' in _map_text and "repCardHtml" in _map_text
              and "Public key" in _map_text and "Last seen" in _map_text
              and "baofeng-programming-notes.md" in _map_text
              and "loadRepeaters()" in _map_text,
              "map page is missing a repeater element")
        check("repeaters panel is not hidden from shared clients, unlike pins/drawings",
              'repeatersBox.style.display = "none"' not in _map_text
              and 'drawingsBox.style.display = "none"' in _map_text)
        _code, _body = get(base, "/api/frequencies")
        _freq = json.loads(_body)
        check("Radio tile still works: /api/frequencies returns all 91 entries",
              _code == 200 and len(_freq["entries"]) == 91
              and any(e.get("frequency_mhz") == "162.475" for e in _freq["entries"]),
              f"got {_code} {len(_freq.get('entries', []))} entries")

        # 45. MeshCore check-in feed (2026-11-26): the family tile
        # shows live MeshCore state instead of the hardcoded
        # "radios have not arrived" line. The hub talks to the L1
        # Pro over USB serial on the Full (USB + BLE) build via the
        # meshcore library; a radio on the BLE-only build presents
        # no USB serial, so the link reports connected:false with a
        # reason and the tile says so plainly. No check-in is ever
        # invented: the owner's spouse has no radio, so only real messages show.
        try:
            import meshcore_link as _mc_mod
        except ImportError:
            _mc_mod = None
        check("meshcore_link module exists",
              _mc_mod is not None, "meshcore_link.py missing")
        if _mc_mod is not None:
            # 45a. Link unit tests against a fake companion radio
            # that mimics the meshcore library's API (verified
            # against meshcore 2.1.24 source: Event.type/.payload,
            # commands.* returning Events, subscribe and
            # start_auto_message_fetching).
            class _FakeEvent:
                def __init__(self, type, payload):
                    self.type = type
                    self.payload = payload
            class _FakeCommands:
                def __init__(self, client):
                    self._client = client
                async def send_appstart(self):
                    return _FakeEvent("self_info", {
                        "name": "the owner-L1", "public_key": "aabb" * 16,
                        "radio_freq": 910.525, "radio_bw": 62.5,
                        "radio_sf": 7, "radio_cr": 5, "tx_power": 20})
                async def send_device_query(self):
                    return _FakeEvent("device_info", {
                        "fw_build": "full", "model": "Wio Tracker L1 Pro",
                        "ver": "1.18.0"})
                async def get_contacts(self, timeout=5):
                    return _FakeEvent("contacts", {
                        "ccdd" * 16: {"public_key": "ccdd" * 16,
                                      "adv_name": "Ghost Town",
                                      "last_advert": 1764144000,
                                      "adv_lat": 42.21, "adv_lon": -71.0}})
                async def get_bat(self):
                    return _FakeEvent("battery_info", {"battery": 87})
            class _FakeMeshCore:
                def __init__(self):
                    self.commands = _FakeCommands(self)
                    self._handlers = {}
                    self._connected = True
                @property
                def is_connected(self):
                    return self._connected
                def subscribe(self, event_type, handler):
                    self._handlers[event_type] = handler
                    return handler
                async def start_auto_message_fetching(self):
                    # The real library pulls pending messages the
                    # moment auto-fetch starts (get_msg), so a
                    # check-in stored on the radio before the hub
                    # started arrives here.
                    self.fire("contact_message", {
                        "pubkey_prefix": "ccddccddccdd",
                        "sender_timestamp": 1764144000,
                        "text": "SAFE (stored)"})
                    return "auto-fetch"
                async def disconnect(self):
                    self._connected = False
                def fire(self, event_type, payload):
                    h = self._handlers.get(event_type)
                    if h is not None:
                        h(_FakeEvent(event_type, payload))
            _fake = _FakeMeshCore()
            async def _fake_factory(port):
                return _fake
            _link = _mc_mod.MeshCoreLink(
                poll_interval=60, client_factory=_fake_factory,
                ports=["FAKE-COM3"])
            _link.start()
            _snap = _link.snapshot(wait=5.0)
            check("meshcore link connects to a fake radio and reports its identity",
                  _snap.get("connected") is True
                  and _snap.get("state") == "connected"
                  and _snap.get("port") == "FAKE-COM3"
                  and (_snap.get("radio") or {}).get("name") == "the owner-L1"
                  and (_snap.get("radio") or {}).get("model") == "Wio Tracker L1 Pro"
                  and (_snap.get("radio") or {}).get("firmware") == "1.18.0",
                  f"got {_snap}")
            check("meshcore link lists the radio's contacts",
                  any(c.get("name") == "Ghost Town"
                      for c in _snap.get("contacts", [])),
                  f"got {_snap.get('contacts')}")
            check("meshcore link backfills a check-in stored on the radio before the hub started",
                  any(m.get("text") == "SAFE (stored)"
                      and m.get("at") == 1764144000
                      and m.get("from") == "Ghost Town"
                      for m in _snap.get("messages", [])),
                  f"got {_snap.get('messages')}")
            _fake.fire("contact_message", {
                "pubkey_prefix": "ccddccddccdd",
                "sender_timestamp": 1764145000, "text": "SAFE at home"})
            _snap2 = _link.snapshot(wait=1.0)
            check("meshcore link records a live received message as a check-in with its timestamp",
                  len(_snap2.get("messages", [])) == 2
                  and _snap2["messages"][0].get("text") == "SAFE at home"
                  and _snap2["messages"][0].get("at") == 1764145000
                  and _snap2["messages"][0].get("from") == "Ghost Town"
                  and _snap2["messages"][1].get("text") == "SAFE (stored)",
                  f"got {_snap2.get('messages')}")
            _fake.fire("advertisement", {"public_key": "ccdd" * 16})
            _snap3 = _link.snapshot(wait=1.0)
            check("meshcore link records a heard advert by name (the radio's own repeater)",
                  any(a.get("name") == "Ghost Town"
                      and isinstance(a.get("at"), int)
                      for a in _snap3.get("recent_adverts", [])),
                  f"got {_snap3.get('recent_adverts')}")
            _link.stop()
            # A radio that never answers the device query is not a
            # radio: connected:false, state no_answer, never a fake
            # "connected".
            class _SilentCommands:
                async def send_appstart(self):
                    return None
                async def send_device_query(self):
                    return None
                async def get_contacts(self, timeout=5):
                    return None
                async def get_bat(self):
                    return None
            class _SilentMeshCore(_FakeMeshCore):
                def __init__(self):
                    self.commands = _SilentCommands()
                    self._handlers = {}
                    self._connected = False
            async def _silent_factory(port):
                return _SilentMeshCore()
            _silent_link = _mc_mod.MeshCoreLink(
                poll_interval=60, client_factory=_silent_factory,
                ports=["FAKE-COM4"])
            _silent_link.start()
            _silent_snap = _silent_link.snapshot(wait=5.0)
            check("meshcore link reports no_answer when the port never answers the device query",
                  _silent_snap.get("connected") is False
                  and _silent_snap.get("state") == "no_answer"
                  and _silent_snap.get("radio") is None
                  and _silent_snap.get("messages") == [],
                  f"got {_silent_snap}")
            _silent_link.stop()
            # With no client factory and no meshcore library
            # installed, the link says so instead of crashing.
            _plain_link = _mc_mod.MeshCoreLink(poll_interval=60, ports=[])
            _plain_snap = _plain_link.snapshot(wait=3.0)
            try:
                import meshcore as _mc_pkg  # noqa: F401 - presence check only
                _meshcore_installed = True
            except ImportError:
                _meshcore_installed = False
            if not _meshcore_installed:
                check("meshcore link reports the missing library honestly",
                      _plain_snap.get("connected") is False
                      and _plain_snap.get("state") == "no_library"
                      and isinstance(_plain_snap.get("reason"), str)
                      and _plain_snap.get("reason"),
                      f"got {_plain_snap}")
            else:
                check("meshcore link with no ports reports no_port, not connected",
                      _plain_snap.get("connected") is False
                      and _plain_snap.get("state") == "no_port",
                      f"got {_plain_snap}")
            _plain_link.stop()

        # 45b. API: GET /api/meshcore/status, localhost-only, with
        # the nearby repeaters merged in from the public layer.
        def _mesh_get():
            try:
                _code, _body = get(base, "/api/meshcore/status")
            except urllib.error.HTTPError as exc:
                return exc.code, {"meshcore": None}
            try:
                return _code, json.loads(_body)
            except ValueError:
                return _code, {"meshcore": None}
        code, _mc = _mesh_get()
        check("meshcore status API returns the link state (connected:false, with a reason)",
              code == 200 and _mc.get("connected") is False
              and isinstance(_mc.get("reason"), str) and _mc.get("reason")
              # "starting" is not accepted: after the wait the first
              # attempt must have finished, one way or the other.
              and _mc.get("state") in ("no_library", "no_answer")
              and _mc.get("radio") is None and _mc.get("messages") == []
              and "nearby_repeaters" in _mc and "recent_adverts" in _mc,
              f"got {code} {_mc}")
        check("meshcore status includes nearby repeaters from the public layer",
              any("B.E.M.A. ANX" in (r.get("name") or "")
                  and abs((r.get("distance_km") or 99) - 3.6) < 0.05
                  for r in _mc.get("nearby_repeaters", []))
              and any((r.get("name") or r.get("callsign")) == "AE1TH"
                      for r in _mc.get("nearby_repeaters", [])),
              f"got {_mc.get('nearby_repeaters')}")
        _code, _ = _shared_req("GET", "/api/meshcore/status")
        check("meshcore status is localhost-only: shared client GET is refused (403)",
              _code == 403, f"got {_code}")
        # A stubbed link proves the endpoint passes a live radio
        # through unchanged (shape, not the radio itself).
        _real_link = getattr(hub, "meshcore_link", None)
        class _StubLink:
            def snapshot(self, wait=None):
                return {"connected": True, "state": "connected",
                        "reason": "Connected to the owner-L1 over USB.",
                        "port": "COM4",
                        "radio": {"name": "the owner-L1", "public_key": "aabb" * 16,
                                  "model": "Wio Tracker L1 Pro",
                                  "firmware": "1.18.0",
                                  "frequency_mhz": 910.525, "sf": 7,
                                  "bw": 62.5, "cr": 5, "battery_pct": 87},
                        "contacts": [{"name": "Ghost Town",
                                      "public_key": "ccdd" * 16,
                                      "last_advert": 1764144000,
                                      "lat": 42.21, "lon": -71.0}],
                        "messages": [{"from": "Ghost Town",
                                      "from_key": "ccddccddccdd",
                                      "text": "SAFE at home",
                                      "at": 1764145000}],
                        "recent_adverts": [{"name": "Ghost Town",
                                            "public_key": "ccdd" * 16,
                                            "at": 1764145000}],
                        "updated_at": "2026-11-26T12:00:00Z"}
        try:
            hub.meshcore_link = _StubLink()
            code, _mc = _mesh_get()
            check("meshcore status passes a connected radio through with its check-in",
                  code == 200 and _mc.get("connected") is True
                  and (_mc.get("radio") or {}).get("name") == "the owner-L1"
                  and len(_mc.get("messages", [])) == 1
                  and _mc["messages"][0].get("text") == "SAFE at home"
                  and _mc["messages"][0].get("at") == 1764145000
                  and _mc.get("nearby_repeaters")
                  and _mc.get("recent_adverts"),
                  f"got {code} {_mc}")
        finally:
            hub.meshcore_link = _real_link

        # 45c. UI: the family tile reads the live feed, never the
        # hardcoded "radios have not arrived" line.
        check("family tile no longer says the radios have not arrived",
              "radios have not arrived" not in text,
              "hardcoded line still in ui.html")
        check("briefing fetches the MeshCore status and passes it to the family tile",
              "'meshcore', fetchJson('/api/meshcore/status')" in text
              and "renderFamily(data.family, data.meshcore)" in text,
              "meshcore job or renderFamily call missing")
        check("family tile names the Full-build reflash when the radio is not on USB",
              "Companion Radio Full" in text
              and "Bluetooth-only build" in text,
              "reflash guidance missing from the family tile")
        check("family tile shows the last check-in and the nearby repeaters",
              "Last check-in" in text and "Nearby repeaters" in text,
              "check-in or repeater line missing from the family tile")
        check("family tile shows recently heard nodes (the radio's own repeater)",
              "Heard recently" in text,
              "heard-recently line missing from the family tile")

        # 46. Power management calculator (2026-11-28): nav dropdowns
        # under each top-nav item, and under Inventory a Power
        # management tool that works out whether the entered load
        # runs on the generator or the battery backup, and for how
        # long. The calculator is server-side (power_calc.py, one
        # implementation); the client POSTs the setup on change and
        # the server saves + returns results. Localhost-only: the
        # household's power setup is private, like inventory.
        try:
            import power_calc as _pc_mod
        except ImportError:
            _pc_mod = None
        check("power_calc module exists",
              _pc_mod is not None, "power_calc.py missing")
        if _pc_mod is not None:
            # 46a. Calculator math — the 49 scratch cases, folded in
            # with the same worked numbers (independent expectations,
            # not recomputed by the code under test).
            _devices = [
                {"name": "Refrigerator", "running_w": 150, "surge_w": 600,
                 "qty": 1, "hours_per_day": 8},
                {"name": "LED lights", "running_w": 20, "surge_w": 20,
                 "qty": 2, "hours_per_day": 5}]
            _t = _pc_mod.device_totals(_devices)
            # peak = 150 + 40 = 190; surge = 600 + 40 = 640
            # daily = 150*8 + 20*2*5 = 1200 + 200 = 1400
            check("power totals peak 190", _t["peak_w"] == 190, str(_t))
            check("power totals surge 640", _t["surge_w"] == 640, str(_t))
            check("power totals daily 1400 Wh", _t["daily_wh"] == 1400, str(_t))
            check("power totals per-device daily energy",
                  _t["per_device"][0]["daily_wh"] == 1200
                  and _t["per_device"][1]["daily_wh"] == 200, str(_t))
            check("power totals empty load is zero",
                  _pc_mod.device_totals([])["peak_w"] == 0)
            # Battery: 100 W load on 1000 Wh usable -> 10 hours.
            _setup = {"devices": [{"name": "Load", "running_w": 100,
                                    "surge_w": 100, "qty": 1,
                                    "hours_per_day": 24}],
                      "generator": {},
                      "battery": {"capacity_wh": 1000, "inverter_w": 500,
                                  "efficiency_pct": 100, "dod_pct": 100}}
            _r = _pc_mod.calculate_power(_setup)
            _b = _r["battery"]
            check("power battery usable is 1000 Wh", _b["usable_wh"] == 1000, str(_b))
            check("power battery runtime is 10 h on 100 W",
                  _b["runtime_hours"] == 10, str(_b))
            check("power battery fits the load", _b["fits"] is True, str(_b))
            check("power battery limiting factor is capacity",
                  _b["limiting_factor"] == "battery capacity", str(_b))
            # Battery from Ah x volts: 100 Ah x 12 V = 1200 Wh;
            # DoD 50%, efficiency 90% -> 540 usable -> 5.4 h.
            _setup = {"devices": [{"name": "Load", "running_w": 100,
                                    "surge_w": 100, "qty": 1,
                                    "hours_per_day": 24}],
                      "generator": {},
                      "battery": {"capacity_ah": 100, "capacity_v": 12,
                                  "inverter_w": 500, "efficiency_pct": 90,
                                  "dod_pct": 50}}
            _r = _pc_mod.calculate_power(_setup)
            _b = _r["battery"]
            check("power battery Ah x V gives 1200 Wh capacity",
                  _b["capacity_wh"] == 1200, str(_b))
            check("power battery usable is 540 Wh after DoD and efficiency",
                  abs(_b["usable_wh"] - 540) <= 0.05, str(_b))
            check("power battery runtime is 5.4 h",
                  abs(_b["runtime_hours"] - 5.4) <= 0.05, str(_b))
            # Battery inverter overload: 2000 W on a 1000 W inverter.
            _setup = {"devices": [{"name": "Heater", "running_w": 2000,
                                    "surge_w": 2000, "qty": 1,
                                    "hours_per_day": 4}],
                      "generator": {},
                      "battery": {"capacity_wh": 5000, "inverter_w": 1000,
                                  "efficiency_pct": 90, "dod_pct": 80}}
            _r = _pc_mod.calculate_power(_setup)
            _b = _r["battery"]
            check("power battery overload does not fit",
                  _b["fits"] is False, str(_b))
            check("power battery overload limiting factor is inverter watts",
                  _b["limiting_factor"] == "inverter watts", str(_b))
            check("power battery overload has no runtime",
                  _b["runtime_hours"] is None, str(_b))
            # Battery surge overload: running fits, surge does not.
            _setup = {"devices": [{"name": "Fridge", "running_w": 150,
                                    "surge_w": 600, "qty": 1,
                                    "hours_per_day": 8}],
                      "generator": {},
                      "battery": {"capacity_wh": 5000, "inverter_w": 500,
                                  "inverter_surge_w": 550,
                                  "efficiency_pct": 90, "dod_pct": 80}}
            _r = _pc_mod.calculate_power(_setup)
            _b = _r["battery"]
            check("power battery surge overload does not fit",
                  _b["fits"] is False, str(_b))
            check("power battery surge limiting factor is inverter surge watts",
                  _b["limiting_factor"] == "inverter surge watts", str(_b))
            # Battery with a capacity but no inverter watts entered:
            # a missing rating is no constraint (the tool judges on
            # what was entered), so the fit is judged on energy
            # alone — runtime from usable Wh, limiting factor the
            # battery capacity.
            _setup = {"devices": [{"name": "Load", "running_w": 100,
                                    "surge_w": 100, "qty": 1,
                                    "hours_per_day": 24}],
                      "generator": {},
                      "battery": {"capacity_wh": 1000,
                                  "efficiency_pct": 100, "dod_pct": 100}}
            _r = _pc_mod.calculate_power(_setup)
            _b = _r["battery"]
            check("power battery without inverter watts fits on energy alone",
                  _b["fits"] is True and _b["runtime_hours"] == 10, str(_b))
            check("power battery without inverter watts is limited by capacity",
                  _b["limiting_factor"] == "battery capacity", str(_b))
            # Generator: 1000 W load, 2000/3000 W generator,
            # 1.0 gal/h at full load, 5 gal on hand -> 0.5 load
            # fraction, 0.5 gal/h, 10 h runtime, 1.0 day.
            _setup = {"devices": [{"name": "Load", "running_w": 1000,
                                    "surge_w": 1200, "qty": 1,
                                    "hours_per_day": 10}],
                      "generator": {"running_w": 2000, "surge_w": 3000,
                                    "fuel_type": "gasoline",
                                    "fuel_on_hand_gal": 5,
                                    "full_load_gph": 1.0},
                      "battery": {}}
            _r = _pc_mod.calculate_power(_setup)
            _g = _r["generator"]
            check("power generator fits the load", _g["fits"] is True, str(_g))
            check("power generator load fraction is 0.5",
                  abs(_g["load_fraction"] - 0.5) <= 0.05, str(_g))
            check("power generator fuel use is 0.5 gal/h at half load",
                  abs(_g["fuel_use_gph"] - 0.5) <= 0.05, str(_g))
            check("power generator runtime is 10 h on 5 gal",
                  abs(_g["runtime_hours"] - 10) <= 0.05, str(_g))
            check("power generator days is 1.0",
                  abs(_g["days"] - 1.0) <= 0.05, str(_g))
            check("power generator limiting factor is fuel",
                  _g["limiting_factor"] == "fuel", str(_g))
            # Generator running overload: 2001 W on a 2000 W unit.
            _setup = {"devices": [{"name": "Load", "running_w": 2001,
                                    "surge_w": 2001, "qty": 1,
                                    "hours_per_day": 4}],
                      "generator": {"running_w": 2000, "surge_w": 3000,
                                    "fuel_on_hand_gal": 5,
                                    "full_load_gph": 1.0},
                      "battery": {}}
            _r = _pc_mod.calculate_power(_setup)
            _g = _r["generator"]
            check("power generator running overload does not fit",
                  _g["fits"] is False, str(_g))
            check("power generator running limiting factor is running watts",
                  _g["limiting_factor"] == "running watts", str(_g))
            check("power generator running overload has no runtime",
                  _g["runtime_hours"] is None, str(_g))
            # Generator surge overload: running fits, surge does not.
            _setup = {"devices": [{"name": "Pump", "running_w": 1500,
                                    "surge_w": 3000, "qty": 1,
                                    "hours_per_day": 2}],
                      "generator": {"running_w": 2000, "surge_w": 2500,
                                    "fuel_on_hand_gal": 5,
                                    "full_load_gph": 1.0},
                      "battery": {}}
            _r = _pc_mod.calculate_power(_setup)
            _g = _r["generator"]
            check("power generator surge overload does not fit",
                  _g["fits"] is False, str(_g))
            check("power generator surge limiting factor is surge watts",
                  _g["limiting_factor"] == "surge watts", str(_g))
            # Empty setup: no generator, no battery, no devices.
            _r = _pc_mod.calculate_power({"devices": [], "generator": {},
                                    "battery": {}})
            check("power empty setup has no generator",
                  _r["generator"] is None, str(_r))
            check("power empty setup has no battery",
                  _r["battery"] is None, str(_r))
            check("power empty setup totals are zero",
                  _r["totals"]["peak_w"] == 0, str(_r))
            check("power empty setup verdict says no devices yet",
                  _r["verdict"]["has_devices"] is False, str(_r))
            # Validation rejects bad input with plain messages.
            for _bad, _label in (
                    ({"devices": [{"name": "X", "running_w": 100,
                                   "surge_w": 50, "qty": 1,
                                   "hours_per_day": 4}],
                      "generator": {}, "battery": {}},
                     "surge below running"),
                    ({"devices": [{"name": "X", "running_w": 100,
                                   "surge_w": 100, "qty": 1,
                                   "hours_per_day": 25}],
                      "generator": {}, "battery": {}},
                     "hours over 24"),
                    ({"devices": [{"name": "X", "running_w": -5,
                                   "surge_w": 10, "qty": 1,
                                   "hours_per_day": 4}],
                      "generator": {}, "battery": {}},
                     "negative watts"),
                    ({"devices": [{"name": "X", "running_w": True,
                                   "surge_w": 10, "qty": 1,
                                   "hours_per_day": 4}],
                      "generator": {}, "battery": {}},
                     "bool as watts"),
                    ({"devices": [], "generator": {"fuel_type": "kerosene"},
                      "battery": {}}, "bad fuel type"),
                    ({"devices": [], "generator": {},
                      "battery": {"efficiency_pct": 0}}, "efficiency 0"),
                    ({"devices": [], "generator": {},
                      "battery": {"dod_pct": 101}}, "DoD over 100"),
                    ({"devices": [], "generator": {"surge_w": 100,
                                                    "running_w": 200},
                      "battery": {}}, "generator surge below running")):
                try:
                    _pc_mod.validate_setup(_bad)
                    check("power validation rejects " + _label, False,
                          "no error raised")
                except ValueError:
                    check("power validation rejects " + _label, True)
            _ok = {"devices": [{"name": "Fridge", "running_w": 150,
                                "surge_w": 600, "qty": 1,
                                "hours_per_day": 8}],
                   "generator": {"running_w": 2000, "surge_w": 3000,
                                 "fuel_type": "gasoline",
                                 "fuel_on_hand_gal": 5,
                                 "full_load_gph": 1.0},
                   "battery": {"capacity_wh": 1000, "inverter_w": 500,
                               "efficiency_pct": 90, "dod_pct": 80}}
            try:
                _pc_mod.validate_setup(_ok)
                check("power validation accepts a good setup", True)
            except ValueError as exc:
                check("power validation accepts a good setup", False, str(exc))
            # Device library: typical presets, all valid devices.
            check("power library has a refrigerator",
                  any(d["name"] == "Refrigerator"
                      for d in _pc_mod.DEVICE_LIBRARY))
            check("power library has a well pump",
                  any("Well pump" in d["name"]
                      for d in _pc_mod.DEVICE_LIBRARY))
            check("power library router is always on",
                  any(d["name"] == "Internet router"
                      and d["hours_per_day"] == 24
                      for d in _pc_mod.DEVICE_LIBRARY))
            check("power library entries are all valid devices",
                  all(_pc_mod.validate_device(d) is None
                      for d in _pc_mod.DEVICE_LIBRARY))
            check("power library has at least 14 presets",
                  len(_pc_mod.DEVICE_LIBRARY) >= 14,
                  str(len(_pc_mod.DEVICE_LIBRARY)))
            # Store: empty default, round-trip, rejects bad input.
            _fd, _store_path = tempfile.mkstemp(suffix=".db")
            os.close(_fd)
            os.unlink(_store_path)
            _store = _pc_mod.PowerStore(_store_path)
            check("power store loads the empty default",
                  _store.load() == _pc_mod.default_setup())
            _store.save(_ok)
            check("power store round-trips a setup",
                  _store.load() == _ok, str(_store.load()))
            try:
                _store.save({"devices": [{"name": "X", "running_w": 1,
                                          "surge_w": 0, "qty": 1,
                                          "hours_per_day": 1}],
                             "generator": {}, "battery": {}})
                check("power store save rejects a bad setup", False,
                      "no error raised")
            except ValueError:
                check("power store save rejects a bad setup", True)
            os.unlink(_store_path)

        # 46b. API: GET/POST /api/power, localhost-only, autosave.
        def _power_get():
            try:
                _code, _body = get(base, "/api/power")
                return _code, json.loads(_body)
            except urllib.error.HTTPError as exc:
                return exc.code, {}
        def _power_post(body):
            try:
                _code, _body = post(base, "/api/power", body)
                return _code, json.loads(_body)
            except urllib.error.HTTPError as exc:
                return exc.code, {}
        code, _power = _power_get()
        check("power API starts empty (200, no devices)",
              code == 200 and _power.get("setup", {}).get("devices") == []
              and _power.get("verdict", {}).get("has_devices") is False,
              f"got {code} {_power}")
        code, _power = _power_post(
            {"devices": [{"name": "Load", "running_w": 100, "surge_w": 100,
                          "qty": 1, "hours_per_day": 24}],
             "generator": {},
             "battery": {"capacity_wh": 1000, "inverter_w": 500,
                         "efficiency_pct": 100, "dod_pct": 100}})
        check("power POST saves a setup and returns 10 h of battery runtime",
              code == 200
              and _power.get("battery", {}).get("runtime_hours") == 10,
              f"got {code} {_power}")
        code, _power = _power_get()
        check("power GET returns the saved setup",
              code == 200 and len(_power.get("setup", {}).get("devices", [])) == 1
              and _power["setup"]["devices"][0]["name"] == "Load",
              f"got {code} {_power}")
        try:
            post(base, "/api/power",
                 {"devices": [{"name": "X", "running_w": 100, "surge_w": 50,
                               "qty": 1, "hours_per_day": 4}],
                  "generator": {}, "battery": {}})
            check("power POST rejects a bad setup (400)", False)
        except urllib.error.HTTPError as exc:
            check("power POST rejects a bad setup (400)",
                  exc.code == 400, f"got {exc.code}")
        try:
            req = urllib.request.Request(
                base + "/api/power",
                data=json.dumps({"devices": [], "generator": {},
                                 "battery": {}}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            urllib.request.urlopen(req, timeout=10)
            check("power POST without Origin is rejected (403)", False)
        except urllib.error.HTTPError as exc:
            check("power POST without Origin is rejected (403)",
                  exc.code == 403, f"got {exc.code}")
        _code, _ = _shared_req("GET", "/api/power")
        check("power API is localhost-only: shared client GET is refused (403)",
              _code == 403, f"got {_code}")
        _code, _ = _shared_req("POST", "/api/power",
                               {"devices": [], "generator": {}, "battery": {}})
        check("power API is localhost-only: shared client POST is refused (403)",
              _code == 403, f"got {_code}")
        code, _power = _power_get()
        check("power store is unchanged after the refused writes",
              code == 200 and len(_power.get("setup", {}).get("devices", [])) == 1,
              f"got {code} {_power}")
        code, _power = _power_post({"devices": [], "generator": {},
                                    "battery": {}})
        check("power POST of an empty setup clears it back to empty",
              code == 200 and _power.get("setup", {}).get("devices") == []
              and _power.get("verdict", {}).get("has_devices") is False,
              f"got {code} {_power}")

        # 46c. UI: dropdowns under each nav item, Power management
        # under Inventory, and the power view itself.
        check("nav has dropdown wrappers under the menu items",
              'class="nav-item"' in text and 'class="nav-menu"' in text,
              "nav-item or nav-menu missing from the served page")
        check("Inventory dropdown contains Power management",
              "Power management" in text and '/?view=power' in text,
              "Power management link missing from the served page")
        check("power view section exists",
              'id="power-view"' in text and 'id="power-title"' in text,
              "power-view section missing from the served page")
        check("power view has a device table with library add",
              'id="power-devices"' in text
              and 'id="power-add-library"' in text,
              "device table or library add missing from the power view")
        check("power view has generator and battery forms",
              'id="power-gen-running"' in text
              and 'id="power-bat-wh"' in text,
              "generator or battery form missing from the power view")
        check("power view shows results and the assumptions note",
              'id="power-results"' in text
              and 'id="power-assumptions"' in text,
              "results panel or assumptions note missing")
        check("power view joins the view system (localhost-only, like inventory)",
              "power" in text and "refreshPowerView" in text
              and "view === 'power' && !sharedClient" in text,
              "power view wiring missing from renderView")
        check("Power management link is hidden for shared clients",
              "power-view-link" in text and "sharedClient" in text,
              "power link hiding missing from loadStatus")

        # 46d. Dropdown contents: every menu carries the specified
        # links, not just Inventory (Spec review finding a1 — §46c
        # only proved the Inventory menu before).
        check("Command Center dropdown has the five designed links",
              '<a href="/">Command Center</a>' in text
              and '<a href="/#briefing">Daily briefing</a>' in text
              and '<a href="/#launchers">Quick tools</a>' in text
              and '<a href="/#tile-library">Library sources</a>' in text
              and '<a href="/#bookmarks">Saved items</a>' in text,
              "Command Center dropdown contents missing")
        check("Map dropdown has the five designed links",
              '<a href="/map">Open map</a>' in text
              and '<a href="/map#pins">Saved pins</a>' in text
              and '<a href="/map#drawings">Drawn items</a>' in text
              and '<a href="/map#repeaters">Repeaters</a>' in text
              and '<a href="/map#directions-panel">Directions</a>' in text,
              "Map dropdown contents missing")
        check("Library dropdown has the four designed links",
              '<a href="/?view=library">Search the library</a>' in text
              and '<a href="/kiwix/">Wikipedia</a>' in text
              and '<a href="/?source=recoll">Field Manuals</a>' in text
              and '<a id="library-browse-myfiles-menu" href="/?source=myfiles">My Files</a>' in text,
              "Library dropdown contents missing")
        check("Inventory dropdown has Supplies and Power management",
              '<a href="/?view=inventory">Supplies</a>' in text
              and '<a id="power-view-link" href="/?view=power">Power management</a>' in text,
              "Inventory dropdown contents missing")
        check("Family Plan dropdown has the four designed links",
              '<a href="/?view=family-plan">Family plan</a>' in text
              and '<a href="/?view=family-plan#fp-points">Meeting points</a>' in text
              and '<a href="/?view=family-plan#fp-contacts">Emergency contacts</a>' in text
              and '<a href="/?view=family-plan#fp-readiness">Readiness</a>' in text,
              "Family Plan dropdown contents missing")
        check("Settings dropdown has the three designed links",
              '<a href="/?view=settings">Settings</a>' in text
              and '<a href="/?view=settings#offline-readiness">Offline readiness</a>' in text
              and '<a href="/?view=settings#hotspot-settings">Hotspot sharing</a>' in text,
              "Settings dropdown contents missing")
        # 46e. The power URL itself serves the page carrying the
        # power view (Spec review finding a2 — §46c only grepped
        # the homepage for the view wiring string before).
        _code, _pbody = get(base, "/?view=power")
        _ptext = _pbody.decode("utf-8")
        check("/?view=power serves the page with the power view",
              _code == 200 and 'id="power-view"' in _ptext
              and 'id="power-view-link"' in _ptext,
              f"got {_code}")

        # 47. Light is the main map (2026-11-28, item 20): the
        # "Map look" select defaults to Light, labelled the main
        # map; Dark stays as an option. Pins and drawings must be
        # legible on the light background (#e8e4dc), so the
        # drawing colours, the directions line and the pin marker
        # are checked against it with a WCAG contrast ratio.
        import re as _re

        def _lum(hex6):
            r = int(hex6[1:3], 16) / 255.0
            g = int(hex6[3:5], 16) / 255.0
            b = int(hex6[5:7], 16) / 255.0
            f = lambda c: c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            r, g, b = f(r), f(g), f(b)
            return 0.2126 * r + 0.7152 * g + 0.0722 * b

        def _contrast(a, b):
            la, lb = _lum(a), _lum(b)
            hi, lo = max(la, lb), min(la, lb)
            return (hi + 0.05) / (lo + 0.05)

        _mcode, _mbody = get(base, "/map")
        _map = _mbody.decode("utf-8")
        _hcode, _hbody = get(base, "/")
        _htext = _hbody.decode("utf-8")
        check("/map serves the map page",
              _mcode == 200 and 'id="map-look"' in _map, f"got {_mcode}")
        check("style picker defaults to Light as the main map",
              '<option value="light" selected>Light — main map</option>' in _map
              and '<option value="dark" selected>' not in _map
              and "Dark — main map" not in _map,
              "Light is not the selected main map")
        check("Dark stays available as a style option",
              '<option value="dark">Dark — street map</option>' in _map
              and 'href="/map?style=dark"' in _htext,
              "Dark option missing")
        check("map opens on Light by default (no ?style= needed)",
              '? requestedStyle : "light"'
              in " ".join(_map.split()),
              "JS default is not light")
        check("map tile lists Light first (the main map)",
              _htext.find('href="/map?style=light"') >= 0
              and _htext.find('href="/map?style=light"')
              < _htext.find('href="/map?style=dark"'),
              "Light is not first in the map tile")
        # Drawing colours: parsed from the DRAW_TYPES block in
        # the served map (scoped to that block so the repeater
        # colours, which share the same shape, are not picked
        # up), checked against the light background (#e8e4dc)
        # and the dark one (#050709), and distinct from each
        # other.
        _dt_start = _map.find("var DRAW_TYPES = {")
        _dt_block = _map[_dt_start:_map.find("};", _dt_start)]
        _cols = dict(_re.findall(
            r'"(\w+)": \{ label: "[^"]+", color: "(#[0-9A-Fa-f]{6})" \}', _dt_block))
        check("all eight drawing types have a colour",
              len(_cols) == 8, f"found {sorted(_cols)}")
        _bad_light = {k: v for k, v in _cols.items()
                      if _contrast(v, "#e8e4dc") < 3.0}
        _bad_dark = {k: v for k, v in _cols.items()
                     if _contrast(v, "#050709") < 3.0}
        check("drawing colours are legible on the light background (>=3:1)",
              not _bad_light, f"too light on light: {_bad_light}")
        check("drawing colours stay legible on the dark background (>=3:1)",
              not _bad_dark, f"too dark on dark: {_bad_dark}")
        check("drawing colours are distinct from each other",
              len(set(_cols.values())) == len(_cols),
              "duplicate drawing colours")
        # Directions line: the colour in addDirectionsLine.
        _dir_fn = _map[_map.find("function addDirectionsLine"):]
        _dir_col = _re.search(r'"line-color": "(#[0-9A-Fa-f]{6})"', _dir_fn)
        check("directions line colour is legible on the light background",
              _dir_col and _contrast(_dir_col.group(1), "#e8e4dc") >= 3.0,
              f"directions colour {_dir_col.group(1) if _dir_col else None}")
        # Pin marker: the .mkpin fill in the map CSS. It is a
        # token now (var(--pin-on-light), item 44); resolve the
        # token's value from :root before computing the contrast
        # — the check still asserts the same >= 3:1 on the same
        # resolved colour, it just follows the indirection.
        _mkpin = _re.search(
            r'\.mkpin \{[^}]*background: (#[0-9A-Fa-f]{6}|var\(--pin-on-light\));',
            _map)
        _mkpin_col = _mkpin.group(1) if _mkpin else None
        if _mkpin_col == "var(--pin-on-light)":
            _pin_tok = _re.search(r"--pin-on-light: (#[0-9A-Fa-f]{6});",
                                  _map)
            _mkpin_col = _pin_tok.group(1) if _pin_tok else None
        check("pin marker fill is legible on the light background",
              _mkpin_col and _contrast(_mkpin_col, "#e8e4dc") >= 3.0,
              f"pin fill {_mkpin_col}")

        # 48. ATAK area picker (2026-11-28, item 22): each
        # choice's coverage is obvious from its label, Braintree
        # is the default area, and the picker is clearly
        # choosing which ATAK map to show.
        from hub import _trex_label as _trex_label_fn
        _trex_label = _trex_label_fn if callable(_trex_label_fn) else None
        _labels = {
            ("trex-arms-19TCG3056073516-atak-z12-15", 15):
                "Braintree — default area, detailed",
            ("usgs-massachusetts-z12-15", 15):
                "Massachusetts — whole state, detailed",
            ("usgs-new-england-z10-12", 12):
                "New England — all 6 states, overview",
            ("usgs-new-york-z12-15", 15):
                "New York — whole state, detailed",
            ("usgs-new-jersey-z12-15", 15):
                "New Jersey — whole state, detailed",
            ("usgs-pennsylvania-z12-15", 15):
                "Pennsylvania — whole state, detailed",
        }
        _got = {}
        if callable(_trex_label):
            _got = {(lid, z): _trex_label(lid, z) for (lid, z) in _labels}
        check("ATAK labels state what each layer covers and how detailed it is",
              _got == _labels,
              f"got {_got}" if _got else "no _trex_label method")
        check("ATAK detail level follows the layer zoom range",
              callable(_trex_label)
              and "overview" in _trex_label("usgs-new-england-z10-12", 12)
              and "detailed" in _trex_label("usgs-new-england-z10-12", 15),
              "detail is not zoom-derived")
        check("an unknown ATAK layer id still gets a clean label (no dangling comma)",
              callable(_trex_label)
              and ", " not in _trex_label("usgs-unknown-z12-15", 15)
              and "usgs-unknown-z12-15" in _trex_label("usgs-unknown-z12-15", 15),
              "unknown layer label is malformed")
        check("ATAK default is Braintree (the default area), picked by id, not list order",
              'indexOf("trex-arms")' in _map,
              "default is still list order")
        check("ATAK picker is labelled as choosing which ATAK map to show",
              "ATAK map" in _map and "which ATAK map to show" in _map,
              "picker label/hint missing")

        # 49. Slide-out panel menu (2026-11-28, item 21): Saved
        # Pins, Repeaters, Directions and Drawn items become one
        # slide-out menu on the right, with a tab selector; only
        # the selected panel is visible. Closed, the slide-out is
        # fully off-canvas and takes no space; the map is
        # full-width. The per-panel Hide/Show toggles are gone.
        _sp = _map.find('<div id="side-panel">')
        _sp_end = _map.find("<script", _sp)
        _side = _map[_sp:_sp_end] if _sp >= 0 and _sp_end > _sp else ""
        check("slide-out menu exists on the right of the map",
              _sp >= 0 and "side-panel" in _map,
              "no #side-panel")
        check("slide-out is fully off-canvas when closed (takes no space)",
              "#side-panel" in _map and "translateX(100%)" in _map
              and "position: absolute" in _map,
              "closed slide-out still takes space")
        check("slide-out opens with a Panels button in the toolbar",
              'id="panels-toggle"' in _map
              and "side-panel" in _map,
              "no Panels button")
        check("tab bar selects which panel shows (Pins, Drawn items, Repeaters, Directions)",
              'id="side-tabs"' in _map
              and "showPanel" in _map
              and all(t in _map for t in ("Pins", "Drawn items", "Repeaters", "Directions")),
              "tab bar missing")
        check("all four panels live inside the slide-out",
              _sp >= 0 and all(pid in _side for pid in
                               ('id="pins"', 'id="directions-panel"',
                                'id="drawings"', 'id="repeaters"')),
              "a panel is outside the slide-out")
        check("per-panel Hide/Show toggles are gone",
              all(tid not in _map for tid in
                  ('id="pins-toggle"', 'id="dir-toggle"',
                   'id="drawings-toggle"', 'id="repeaters-toggle"')),
              "a per-panel toggle remains")
        check("panel functionality is preserved in the slide-out",
              all(eid in _map for eid in
                  ('id="pinlist"', 'id="clearpins"',
                   'id="rep-type-filters"', 'id="rep-list"',
                   'id="dir-from"', 'id="dir-to"', 'id="dir-go"',
                   'id="draw-type-filters"', 'id="draw-form"',
                   'id="draw-list"', 'id="draw-save"')),
              "a panel control is missing")
        check("readiness mode hides the slide-out",
              'id="side-panel"' in _map
              and 'getElementById("side-panel")' in _map,
              "readiness does not hide the slide-out")
        check("print CSS hides the slide-out for map print",
              "@media print" in _map and "#side-panel" in _map,
              "print CSS does not hide the slide-out")
        # Item 47 (2026-12-02): the slide-out used to overlay the
        # right 340px of the map with no minimise. Now it docks
        # (the map gives up the panel width), collapses to a slim
        # side tab when closed, and has a minimise button inside.
        check("slide-out docks when open (map gives up the panel width)",
              "body.panel-open #map" in _map
              and "right: 340px" in _map
              and "map.resize()" in _map,
              "panel still overlays the map")
        check("closed slide-out collapses to a visible side tab",
              'id="side-tab"' in _map
              and "sideTab" in _map,
              "no side tab when the panel is closed")
        check("panel has a minimise button inside it",
              'id="side-minimize"' in _map
              and "sideMinimize" in _map,
              "no minimise button in the panel")
        check("side tab is hidden when printing",
              ".maplibregl-ctrl-attrib, #side-tab," in _map,
              "side tab prints")

        # 50. Drawing improvements (2026-11-28, item 23):
        # measurements, shape editing, notes, import/export.
        # 50a. Notes: the store round-trips a note (add/update/
        # list), caps it at 500 chars, rejects a non-string note,
        # and migrates a pre-note database.
        from drawings import DrawingStore as _DS
        code, _drawings = _draw_post({"action": "add", "drawing": {
            "id": "test-note-1", "kind": "marker", "type": "water",
            "label": "Well", "note": "Hand pump, needs a new handle.",
            "geometry": {"lat": 42.21, "lon": -71.01}}})
        check("drawings add stores a note",
              code == 200 and any(
                  d["id"] == "test-note-1"
                  and d.get("note") == "Hand pump, needs a new handle."
                  for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        code, _drawings = _draw_post({"action": "update", "drawing": {
            "id": "test-note-1", "kind": "marker", "type": "water",
            "label": "Well", "note": "Handle replaced 2026-11-28.",
            "geometry": {"lat": 42.21, "lon": -71.01}}})
        check("drawings update changes the note",
              code == 200 and any(
                  d["id"] == "test-note-1"
                  and d.get("note") == "Handle replaced 2026-11-28."
                  for d in _drawings["drawings"]),
              f"got {code} {_drawings}")
        code, _drawings = _draw_post({"action": "add", "drawing": {
            "id": "test-note-2", "kind": "marker", "type": "food",
            "label": "Garden", "note": "x" * 600,
            "geometry": {"lat": 42.20, "lon": -71.00}}})
        code, _drawings = _draw_get()
        _n2 = next((d for d in _drawings["drawings"]
                    if d["id"] == "test-note-2"), {})
        check("note is capped at 500 characters",
              len(_n2.get("note", "")) == 500,
              f"got {len(_n2.get('note', ''))}")
        try:
            code, _ = post(base, "/api/drawings",
                           {"action": "add", "drawing": {
                               "id": "test-note-3", "kind": "marker",
                               "type": "water", "label": "X", "note": 42,
                               "geometry": {"lat": 42.0, "lon": -71.0}}})
            check("drawings with a non-string note are rejected (400)",
                  False, f"got {code}")
        except urllib.error.HTTPError as exc:
            check("drawings with a non-string note are rejected (400)",
                  exc.code == 400, f"got {exc.code}")
        # A database created before the note column existed still
        # works (migration adds the column) and old rows read ''.
        import sqlite3 as _sqlite3
        _old_db = os.path.join(tmp, "drawings-old.db")
        _conn = _sqlite3.connect(_old_db)
        _conn.executescript(
            "CREATE TABLE drawings (id TEXT PRIMARY KEY, kind TEXT NOT NULL,"
            " type TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',"
            " geometry TEXT NOT NULL DEFAULT '{}',"
            " created TEXT NOT NULL DEFAULT '',"
            " updated TEXT NOT NULL DEFAULT '');")
        _conn.execute(
            "INSERT INTO drawings (id, kind, type, label, geometry, created, updated)"
            " VALUES ('old-1', 'marker', 'water', 'Old well',"
            " '{\"lat\": 42.21, \"lon\": -71.01}', '2026-11-24', '2026-11-24')")
        _conn.commit()
        _conn.close()
        _old_store = _DS(_old_db)
        _old_list = _old_store.list_drawings()
        _old_store.add_drawing({"id": "old-2", "kind": "marker",
                                "type": "food", "label": "New",
                                "note": "Added after migration.",
                                "geometry": {"lat": 42.20, "lon": -71.00}})
        _old_list = _old_store.list_drawings()
        check("pre-note database migrates (old rows read an empty note)",
              len(_old_list) == 2
              and _old_list[0].get("note") == ""
              and _old_list[1].get("note") == "Added after migration.",
              f"got {_old_list}")
        check("note is shown in the Drawn items panel (escaped, not raw HTML)",
              'note.textContent = d.note' in _map
              and 'id="draw-note"' in _map,
              "panel does not show the note via textContent")
        # 50b. Measurements: the pure JS functions (between the
        # markers, plus haversineKm) run under node and give
        # geodesic values.
        _m_start = _map.find("// -- drawing-measurements (item 23)")
        _m_end = _map.find("// -- end drawing-measurements --", _m_start)
        _meas_js = _map[_m_start:_m_end] if _m_start >= 0 and _m_end > _m_start else ""
        _hav = _re.search(
            r"  function haversineKm\(lat1, lon1, lat2, lon2\) \{.*?\n  \}",
            _map, _re.DOTALL)
        _hav_js = _hav.group(0) if _hav else ""
        _node_stubs = ("var DRAW_TYPES = {water:{},food:{},fuel:{},medical:{},shelter:{},hazard:{},rally:{},other:{}};"
            "var _nid = 0; function newDrawId() { return 'import-' + (++_nid); }")
        _node_script = _hav_js + "\n" + _node_stubs + "\n" + _meas_js + "\n" + (
            "var out = {};"
            "out.lineKm = drawDistanceKm([[42.20, -71.00], [42.21, -71.00]]);"
            "out.squareSqM = drawAreaSqM([[42.20, -71.00], [42.20, -70.99], [42.21, -70.99], [42.21, -71.00]]);"
            "out.fmtDist = formatDistance(1.5);"
            "out.fmtDistM = formatDistance(0.5);"
            "out.fmtArea = formatArea(100000);"
            "out.fmtAreaBig = formatArea(3000000);"
            "out.lineMeasure = drawMeasure({kind: \"line\", geometry: {points: [[42.20, -71.00], [42.21, -71.00]]}});"
            "out.polyMeasure = drawMeasure({kind: \"polygon\", geometry: {points: [[42.20, -71.00], [42.20, -70.99], [42.21, -70.99], [42.21, -71.00]]}});"
            "out.circleMeasure = drawMeasure({kind: \"circle\", geometry: {lat: 42.21, lon: -71.01, radius_m: 500}});"
            "out.impOk = validateImportFeature({type: \"Feature\", properties: {label: \"Well\", type: \"water\", note: \"Hand pump.\"}, geometry: {type: \"Point\", coordinates: [-71.01, 42.21]}});"
            "out.impBadKind = validateImportFeature({type: \"Feature\", properties: {label: \"X\"}, geometry: {type: \"MultiPoint\", coordinates: [[-71.0, 42.2]]}});"
            "out.impXss = validateImportFeature({type: \"Feature\", properties: {}, geometry: {type: \"<img src=x onerror=alert(1)>\", coordinates: []}});"
            "out.impTooMany = validateImportFeature({type: \"Feature\", properties: {}, geometry: {type: \"LineString\", coordinates: Array.from({length: 501}, function () { return [-71.0, 42.2]; })}});"
            "console.log(JSON.stringify(out));")
        _meas = run_node(_node_script) or {}
        check_node("line distance is a geodesic (haversine) distance",
              abs(_meas.get("lineKm", -1) - 1.1119) < 0.02,
              f"got {_meas.get('lineKm')}")
        check_node("polygon area is a geodesic area",
              abs(_meas.get("squareSqM", -1) - 916000) / 916000 < 0.05,
              f"got {_meas.get('squareSqM')}")
        check_node("distance formats in miles above 1 km, metres below",
              _meas.get("fmtDist") == "0.9 mi"
              and _meas.get("fmtDistM") == "500 m",
              f"got {_meas.get('fmtDist')} / {_meas.get('fmtDistM')}")
        check_node("area formats in acres, then square miles above 640 acres",
              _meas.get("fmtArea") == "24.7 acres"
              and _meas.get("fmtAreaBig") == "1.2 sq mi",
              f"got {_meas.get('fmtArea')} / {_meas.get('fmtAreaBig')}")
        check_node("line measurement is its distance",
              _meas.get("lineMeasure") == "0.7 mi",
              f"got {_meas.get('lineMeasure')}")
        check_node("polygon measurement is its area",
              _meas.get("polyMeasure") == "226.3 acres",
              f"got {_meas.get('polyMeasure')}")
        check_node("circle measurement is radius and area",
              _meas.get("circleMeasure") == "radius 500 m \u00b7 194.1 acres",
              f"got {_meas.get('circleMeasure')}")
        check("measurement shows in the panel summary",
              "drawMeasure(d)" in _map,
              "drawSummary does not use drawMeasure")
        # 50c. Shape editing: an edit-shape mode with draggable
        # vertices (and a circle radius handle), persisted through
        # the existing update path.
        check("shape editing mode exists (drag a marker, drag vertices, circle handles)",
              "startShapeEdit" in _map and "shapeHandles" in _map
              and "draggingHandle" in _map and "vertex" in _map,
              "no shape-edit mode")
        check("edited shape persists through the update path",
              "drawingsPost({ action: \"update\"" in _map,
              "update does not carry the edited geometry")
        # 50d. Import/export: GeoJSON download (all or filtered)
        # and a validated GeoJSON upload.
        check("export downloads the drawings as GeoJSON",
              'id="draw-export"' in _map and "exportDrawings" in _map
              and "FeatureCollection" in _map and "Blob" in _map,
              "no GeoJSON export")
        check("import takes a GeoJSON file and validates it",
              'id="draw-import"' in _map and "importDrawings" in _map
              and "validateImportFeature" in _map,
              "no GeoJSON import")
        check_node("import accepts a valid marker feature",
              isinstance(_meas.get("impOk"), dict)
              and _meas["impOk"].get("drawing", {}).get("label") == "Well"
              and _meas["impOk"].get("drawing", {}).get("note") == "Hand pump."
              and _meas["impOk"].get("drawing", {}).get("kind") == "marker",
              f"got {_meas.get('impOk')}")
        check_node("import rejects an unknown geometry kind",
              isinstance(_meas.get("impBadKind"), dict)
              and "error" in _meas["impBadKind"],
              f"got {_meas.get('impBadKind')}")
        check_node("an import error never echoes file content (no raw HTML in the message)",
              isinstance(_meas.get("impXss"), dict)
              and "error" in _meas["impXss"]
              and "<img" not in _meas["impXss"]["error"],
              f"got {_meas.get('impXss')}")
        check_node("import rejects a line over the 500-point cap",
              isinstance(_meas.get("impTooMany"), dict)
              and "error" in _meas["impTooMany"],
              f"got {_meas.get('impTooMany')}")
        check("import checks the 1000-drawing cap up front (never half-imports)",
              "MAX_DRAWINGS" in _map
              and "would take the drawn items over" in _map,
              "no client-side cap check on import")

        # 51. Freehand draw tool (2026-11-28, item 24): drag a
        # finger or stylus to sketch; it becomes a Line or an Area.
        # Touch and mouse both work; a touch drag draws instead of
        # panning; the path is simplified before saving (the store
        # caps at 500 points).
        check("freehand tool sits with Marker / Line / Area / Circle",
              'data-tool="freehand"' in _map
              and 'data-tool="marker"' in _map
              and 'data-tool="circle"' in _map,
              "no Freehand tool button")
        check("freehand records a drag (mouse and touch), not a click",
              "freehandPoints" in _map and "startFreehand" in _map
              and "finishFreehand" in _map,
              "no freehand drag handlers")
        check("a touch drag draws instead of panning while freehand is active",
              "touchstart" in _map and "touchmove" in _map
              and "touchend" in _map and "freehand" in _map,
              "no touch drag handling")
        # The pure freehand helpers (between the markers) run under
        # node: simplification and the line/area decision.
        _f_start = _map.find("// -- freehand-helpers (item 24)")
        _f_end = _map.find("// -- end freehand-helpers --", _f_start)
        _fh_js = _map[_f_start:_f_end] if _f_start >= 0 and _f_end > _f_start else ""
        _node_script2 = _hav_js + "\n" + _fh_js + "\n" + (
            "var out = {};"
            "var dense = [];"
            "for (var i = 0; i <= 600; i++) {"
            "  dense.push([42.20 + i * 0.00001, -71.00 + i * 0.00001 + Math.sin(i / 20) * 0.00002]);"
            "}"
            "var thin = simplifyPoints(dense, 5);"
            "out.thinLen = thin.length;"
            "out.thinFirst = thin[0];"
            "out.thinLast = thin[thin.length - 1];"
            "out.closedKind = freehandKind([[42.20, -71.00], [42.21, -71.00], [42.21, -70.99], [42.2001, -71.0001]]);"
            "out.openKind = freehandKind([[42.20, -71.00], [42.21, -71.00], [42.22, -71.01]]);"
            "console.log(JSON.stringify(out));")
        _fh = run_node(_node_script2) or {}
        check_node("freehand path is simplified to at most 500 points",
              0 < _fh.get("thinLen", 9999) <= 500,
              f"got {_fh.get('thinLen')}")
        _tl = _fh.get("thinLast") or []
        check_node("simplification keeps the first and last points",
              _fh.get("thinFirst") == [42.20, -71.00]
              and len(_tl) == 2
              and abs(_tl[0] - 42.206) < 0.001
              and abs(_tl[1] - (-70.994)) < 0.001,
              f"got {_fh.get('thinFirst')} / {_fh.get('thinLast')}")
        check_node("a closed stroke becomes an Area, an open one a Line",
              _fh.get("closedKind") == "polygon"
              and _fh.get("openKind") == "line",
              f"got {_fh.get('closedKind')} / {_fh.get('openKind')}")
        check("freehand item gets a Line/Area choice in the form",
              'id="draw-kind"' in _map,
              "no Line/Area override in the form")

        # 52. Header thinning + compact-on-scroll (2026-11-28,
        # item 25): the Command Center header is thinner, and it
        # compacts a little when scrolled down, expanding again at
        # the top. Palette, font and every other UI are unchanged.
        _ui = _htext
        check("the header is sticky",
              ".site-header" in _ui
              and "position: sticky" in _ui,
              "header is not sticky")
        check("a compact mode exists, driven by scroll",
              "site-header.compact" in _ui
              and "scrollY" in _ui,
              "no compact-on-scroll behaviour")
        check("the compact header is noticeably slimmer than the full one",
              ".site-header.compact .app-bar" in _ui
              and "min-height: 44px" in _ui,
              "compact header is not slimmer")
        check("the brand mark shrinks in compact mode",
              ".site-header.compact .mark" in _ui,
              "brand mark does not shrink")
        check("nav and search are still present in compact mode",
              ".site-header.compact .views a" in _ui
              and ".site-header.compact #q" in _ui,
              "nav or search missing from compact mode")
        check("the compact mode does not hide the nav dropdowns",
              ".site-header.compact .nav-toggle" in _ui,
              "nav dropdowns affected by compact mode")
        # 53. Radio tab on the top nav (2026-11-28, item 26): a
        # Radio tab alongside the other tabs, opening the existing
        # Radio modal (no duplicated content). Frequencies and
        # repeaters are shareable, so the tab is visible to shared
        # clients; SDR++ tuning stays localhost-only.
        check("a Radio tab sits in the top nav",
              'id="radio-view-link"' in _ui
              and ">Radio<" in _ui,
              "no Radio tab in the top nav")
        check("the Radio menu opens the existing Radio modal",
              'id="radio-view-link"' in _ui
              and '<a href="/?radio=1" data-radio-group="">All frequencies</a>' in _ui,
              "Radio menu does not open the modal")
        check("the Radio dropdown offers NOAA, Ham, GMRS and Repeaters",
              'data-radio-group="noaa"' in _ui
              and 'data-radio-group="ham"' in _ui
              and 'data-radio-group="gmrs"' in _ui
              and "Repeaters on map" in _ui,
              "Radio dropdown is incomplete")
        check("the Repeaters item goes to the map repeaters panel",
              "/map#repeaters" in _ui,
              "no link to the map repeaters panel")
        check("a group choice opens the modal filtered to that group",
              'data-radio-group' in _ui
              and "openRadio" in _ui,
              "group choices do not filter the modal")
        check("SDR++ tuning stays localhost-only for shared clients",
              "localReceiverPage" in _ui
              and "data-tune-frequency" in _ui,
              "tuning is not gated to localhost")
        check("tune buttons are disabled (not just refused on click) for shared clients",
              "tuneDisabled" in _ui
              and "disabled title=\"Tuning needs the hub on the laptop" in _ui,
              "tune buttons are not disabled for shared clients")

        # 54. Bug-hunt regressions (2026-11-29): what TDD +
        # two-axis review missed in items 20-26. Each check
        # below reproduces a real bug found by reading the new
        # code (see the bug log).
        # 54a. simplifyPoints backstop: a stroke that simplifies
        # to exactly a multiple of 500 points (1000, 1500, ...)
        # came back with 501 — over the store's 500-point cap,
        # so the save 400s. The backstop must guarantee <= 500.
        # 54b. Import validation must match the server: a
        # 2-point LineString labelled as a polygon is a polygon
        # with 2 points, which the server rejects; and a
        # non-closed polygon ring must keep all its vertices
        # (only a truly closed ring drops its last point).
        # 54c. Draw-mode state: a touch drag must not start a
        # freehand stroke while the form is open; Done/Enter
        # must not re-open (and wipe) an open form; ending a
        # shape edit must not re-enable drag-pan while draw
        # mode is on; adding a vertex must not use the
        # closing segment of a line; a drawn circle must be
        # clamped to the 100 km cap; and the freehand
        # Line/Area override must not make a 2-point polygon.
        _m54_start = _map.find("// -- drawing-measurements (item 23)")
        _m54_end = _map.find("// -- end drawing-measurements --", _m54_start)
        _meas54_js = _map[_m54_start:_m54_end] if _m54_start >= 0 and _m54_end > _m54_start else ""
        _f54_start = _map.find("// -- freehand-helpers (item 24)")
        _f54_end = _map.find("// -- end freehand-helpers --", _f54_start)
        _fh54_js = _map[_f54_start:_f54_end] if _f54_start >= 0 and _f54_end > _f54_start else ""
        _node54_stubs = ("var DRAW_TYPES = {water:{},food:{},fuel:{},medical:{},shelter:{},hazard:{},rally:{},other:{}};"
            "var _nid54 = 0; function newDrawId() { return 'import54-' + (++_nid54); }")
        _node54 = _hav_js + "\n" + _node54_stubs + "\n" + _meas54_js + "\n" + _fh54_js + "\n" + (
            "var out = {};"
            "var zig = [];"
            "for (var i = 0; i < 1000; i++) {"
            "  zig.push([42.0 + (i % 2 ? 0.0001 : 0), -71.0 + i * 0.00008]);"
            "}"
            "out.zigLen = simplifyPoints(zig, 5).length;"
            "out.impPoly2 = validateImportFeature({type: \"Feature\", properties: {label: \"X\", type: \"water\", kind: \"polygon\"}, geometry: {type: \"LineString\", coordinates: [[-71.0, 42.0], [-71.001, 42.001]]}});"
            "out.impOpenRing = validateImportFeature({type: \"Feature\", properties: {label: \"Y\", type: \"food\"}, geometry: {type: \"Polygon\", coordinates: [[[-71.0, 42.0], [-71.001, 42.0], [-71.001, 42.001], [-71.0, 42.001]]]}});"
            "console.log(JSON.stringify(out));")
        _b54 = run_node(_node54) or {}
        check_node("simplifyPoints never returns more than 500 points (1000-point zigzag)",
              0 < _b54.get("zigLen", 9999) <= 500,
              f"got {_b54.get('zigLen')}")
        check_node("import rejects a 2-point LineString labelled as a polygon (server needs >= 3)",
              isinstance(_b54.get("impPoly2"), dict)
              and "error" in _b54["impPoly2"],
              f"got {_b54.get('impPoly2')}")
        check_node("import keeps every vertex of a non-closed polygon ring",
              isinstance(_b54.get("impOpenRing"), dict)
              and _b54["impOpenRing"].get("drawing", {}).get("geometry", {}).get("points") is not None
              and len(_b54["impOpenRing"]["drawing"]["geometry"]["points"]) == 4,
              f"got {_b54.get('impOpenRing')}")

        def _fn54(name):
            # Body of `function <name>(` in the served map page,
            # up to the next top-level function, so a check can
            # be scoped to one function instead of matching a
            # string that also occurs elsewhere in the page.
            _s = _map.find("function " + name + "(")
            if _s < 0:
                return ""
            _rest = _map[_s + len("function " + name + "("):]
            _n = _rest.find("\n  function ")
            return _rest[:_n] if _n >= 0 else _rest

        _ts54 = _map.find('map.on("touchstart"')
        _ts54_end = _map.find('map.on(', _ts54 + 1)
        _touchstart54 = _map[_ts54:_ts54_end] if _ts54 >= 0 and _ts54_end > _ts54 else ""
        check("a touch drag does not start a freehand stroke while the form is open",
              "drawForm.hidden" in _touchstart54,
              "touchstart freehand has no drawForm.hidden guard (mousedown has one)")
        check("Done/Enter does not re-open (and wipe) an already-open draw form",
              "drawForm.hidden" in _fn54("finishDraw"),
              "finishDraw has no guard for an open form")
        check("ending a shape edit does not re-enable drag-pan while draw mode is on",
              "if (!drawMode)" in _fn54("endShapeEdit"),
              "endShapeEdit re-enables drag-pan unconditionally")
        check("adding a vertex does not use the closing segment of a line",
              "segCount" in _fn54("addShapeVertex"),
              "addShapeVertex checks the closing segment for lines too")
        check("a drawn circle is clamped to the 100 km cap (like the radius handle)",
              "100000" in _fn54("handleDrawClick"),
              "handleDrawClick does not clamp the circle radius")
        check("saving a freehand Area with fewer than 3 points is refused with a plain error",
              "An area needs at least three points" in _map,
              "no polygon minimum-points guard in the save path")

        # 55. ADS-B plane layer (2026-11-29): our own drone+plane
        # tracker, plane half first. The RTL-SDR on 1090 MHz is
        # decoded in pure Python (adsb.py: pyrtlsdr + pyModeS +
        # numpy) and served at /api/aircraft, shareable like
        # /api/repeaters. The dongle is plugged in but the Zadig
        # driver is not installed, so the honest live state is
        # no_device until the driver lands — never a crash and
        # never an invented aircraft.
        # 55a. Decoder: known Mode-S/ADS-B frames decode to the
        # right fields. Vectors verified against pyModeS 3.7.0
        # (the canonical mode-s.org pair: even newer gives
        # 52.25720, 3.91937; odd newer gives 52.26578, 3.93891).
        try:
            import adsb as _adsb55
        except ImportError:
            _adsb55 = None
        check("adsb module exists",
              _adsb55 is not None, "adsb.py missing")
        if _adsb55 is not None:
            _ev55 = "8D40621D58C382D690C8AC2863A7"
            _od55 = "8D40621D58C386435CC412692AD6"
            _cs55 = "8D4840D6202CC371C32CE0576098"
            _vel55 = "8D485020994409940838175B284F"
            _bad55 = "8D40621D58C382D690C8AC2863A8"
            _df11_55 = "5D4840D6B5A5E1"
            _d55 = _adsb55.decode_message(_ev55)
            check("ADS-B decoder reads the even CPR frame (ICAO, altitude, position fields)",
                  _d55 is not None and _d55.get("icao") == "40621D"
                  and _d55.get("altitude") == 38000
                  and _d55.get("cpr_lat") == 93000 and _d55.get("cpr_lon") == 51372
                  and _d55.get("cpr_format") == 0
                  and _d55.get("crc_valid") is True,
                  f"got {_d55}")
            _d55o = _adsb55.decode_message(_od55)
            check("ADS-B decoder reads the odd CPR frame",
                  _d55o is not None and _d55o.get("icao") == "40621D"
                  and _d55o.get("cpr_lat") == 74158 and _d55o.get("cpr_lon") == 50194
                  and _d55o.get("cpr_format") == 1,
                  f"got {_d55o}")
            _cs55d = _adsb55.decode_message(_cs55)
            check("ADS-B decoder reads a callsign frame (KLM1023)",
                  _cs55d is not None and _cs55d.get("icao") == "4840D6"
                  and _cs55d.get("callsign") == "KLM1023",
                  f"got {_cs55d}")
            _vel55d = _adsb55.decode_message(_vel55)
            check("ADS-B decoder reads a velocity frame (159 kt, track 182.88, -832 fpm)",
                  _vel55d is not None and _vel55d.get("icao") == "485020"
                  and _vel55d.get("groundspeed") == 159
                  and abs(_vel55d.get("track", 0) - 182.88) < 0.01
                  and _vel55d.get("vertical_rate") == -832,
                  f"got {_vel55d}")
            check("ADS-B decoder rejects a frame with a bad CRC (never a phantom aircraft)",
                  _adsb55.decode_message(_bad55) is None,
                  f"got {_adsb55.decode_message(_bad55)}")
            check("ADS-B decoder ignores a DF11 frame (not ADS-B)",
                  _adsb55.decode_message(_df11_55) is None,
                  f"got {_adsb55.decode_message(_df11_55)}")
            # 55b. Tracker: in-memory, dedup by ICAO, 60 s
            # staleness, 10 s CPR pair window, never an invented
            # aircraft.
            _tr55 = _adsb55.AircraftTracker()
            check("ADS-B tracker starts empty (no invented aircraft)",
                  _tr55.aircraft(now=1000.0) == [])
            _tr55.update(_adsb55.decode_message(_ev55), 1000.0)
            _tr55.update(_adsb55.decode_message(_od55), 1004.0)
            _got55 = _tr55.aircraft(now=1004.0)
            check("ADS-B tracker pairs CPR frames into one aircraft with a position",
                  len(_got55) == 1 and _got55[0].get("icao") == "40621D"
                  and _got55[0].get("lat") is not None
                  and abs(_got55[0]["lat"] - 52.26578) < 1e-5
                  and abs(_got55[0]["lon"] - 3.93891) < 1e-5,
                  f"got {_got55}")
            # The newer half of the pair defines the position:
            # with the even frame newer, the same pair lands on
            # the canonical mode-s.org value (52.25720, 3.91937).
            _tr3_55 = _adsb55.AircraftTracker()
            _tr3_55.update(_adsb55.decode_message(_od55), 1000.0)
            _tr3_55.update(_adsb55.decode_message(_ev55), 1004.0)
            _got55 = _tr3_55.aircraft(now=1004.0)
            check("ADS-B tracker reports the canonical position when the even frame is newer",
                  len(_got55) == 1 and _got55[0].get("lat") is not None
                  and abs(_got55[0]["lat"] - 52.25720) < 1e-5
                  and abs(_got55[0]["lon"] - 3.91937) < 1e-5,
                  f"got {_got55}")
            _tr55.update(_adsb55.decode_message(_cs55), 1005.0)
            _tr55.update(_adsb55.decode_message(_vel55), 1006.0)
            _got55 = _tr55.aircraft(now=1006.0)
            _by55 = {a["icao"]: a for a in _got55}
            check("ADS-B tracker lands callsign and velocity on their own aircraft",
                  len(_got55) == 3
                  and _by55.get("4840D6", {}).get("callsign") == "KLM1023"
                  and _by55.get("485020", {}).get("speed_kt") == 159,
                  f"got {_got55}")
            _tr55.update(_adsb55.decode_message(_ev55), 1007.0)
            _got55 = _tr55.aircraft(now=1007.0)
            check("ADS-B tracker deduplicates a repeated frame by ICAO",
                  len([a for a in _got55 if a["icao"] == "40621D"]) == 1,
                  f"got {_got55}")
            _got55 = _tr55.aircraft(now=1068.0)
            check("ADS-B tracker drops an aircraft unheard for 60 s",
                  all(a["icao"] != "40621D" for a in _got55),
                  f"got {_got55}")
            _tr2_55 = _adsb55.AircraftTracker(stale_after=60, pair_window=10)
            _tr2_55.update(_adsb55.decode_message(_ev55), 2000.0)
            _tr2_55.update(_adsb55.decode_message(_od55), 2015.0)
            _got55 = _tr2_55.aircraft(now=2015.0)
            check("ADS-B tracker gives no position for a CPR pair older than the 10 s window",
                  _got55 and _got55[0].get("lat") is None,
                  f"got {_got55}")
            # 55c. Link with a fake SDR: synthetic IQ for the even
            # + odd frames must surface as one aircraft with a
            # position, and the missing-library / missing-device
            # states must be honest.
            import numpy as _np55
            import time as _time55

            def _bits55(hexmsg):
                return [(int(c, 16) >> s) & 1
                        for c in hexmsg for s in (3, 2, 1, 0)]

            def _iq55(hexmsg, leading=0, trailing=0):
                # Magnitude samples (2 MS/s) for one 112-bit
                # Mode-S frame: preamble pulses at 0, 2, 7, 9,
                # then 112 PPM bits, one bit per 2 samples.
                _rng = _np55.random.default_rng(1)
                _n = leading + 240 + trailing
                _mag = _np55.full(_n, 0.05, dtype=float) + _rng.uniform(0, 0.02, _n)
                for _i in (0, 2, 7, 9):
                    _mag[leading + _i] = 1.0
                for _j, _b in enumerate(_bits55(hexmsg)):
                    _a = leading + 16 + 2 * _j
                    if _b:
                        _mag[_a] = 1.0
                    else:
                        _mag[_a + 1] = 1.0
                return _mag.astype(_np55.complex128)

            class _FakeSDR55:
                def __init__(self, chunks):
                    self._chunks = list(chunks)
                    self.sample_rate = None
                    self.center_freq = None
                    self.gain = None
                    self.closed = False
                def read_samples(self, n):
                    if self._chunks:
                        return self._chunks.pop(0)
                    _time55.sleep(0.05)
                    return _np55.zeros(n, dtype=_np55.complex128)
                def close(self):
                    self.closed = True

            _link55 = _adsb55.ADSBLink(
                sdr_factory=lambda: _FakeSDR55([_iq55(_ev55), _iq55(_od55)]))
            _snap55 = _link55.snapshot(wait=5.0)
            try:
                check("ADS-B link with a fake SDR reports connected",
                      _snap55.get("state") == "connected"
                      and _snap55.get("connected") is True,
                      f"got {_snap55.get('state')} / {_snap55.get('reason')}")
                _ac55 = []
                for _ in range(50):
                    _ac55 = _link55.snapshot(wait=0).get("aircraft", [])
                    if _ac55:
                        break
                    _time55.sleep(0.1)
                check("ADS-B link surfaces the fake SDR frames as one aircraft with a position",
                      len(_ac55) == 1 and _ac55[0]["icao"] == "40621D"
                      and _ac55[0].get("lat") is not None,
                      f"got {_ac55}")
            finally:
                _link55.stop()

            def _no_device55():
                raise RuntimeError("No devices found.")

            _link55 = _adsb55.ADSBLink(sdr_factory=_no_device55)
            _snap55 = _link55.snapshot(wait=5.0)
            try:
                check("ADS-B link reports no_device with a reason when the device is missing",
                      _snap55.get("state") == "no_device"
                      and not _snap55.get("connected")
                      and _snap55.get("reason")
                      and _snap55.get("aircraft") == [],
                      f"got {_snap55}")
            finally:
                _link55.stop()
            _link55 = _adsb55.ADSBLink(sdr_factory=None, _force_no_library=True)
            _snap55 = _link55.snapshot(wait=5.0)
            try:
                check("ADS-B link reports no_library when the libraries are missing",
                      _snap55.get("state") == "no_library"
                      and not _snap55.get("connected"),
                      f"got {_snap55}")
            finally:
                _link55.stop()
            # numpy alone missing must also report no_library (not
            # "connected" with nothing decoded, then a misleading
            # no_signal after 60 s).
            _saved_np55 = _adsb55._HAVE_NUMPY
            try:
                _adsb55._HAVE_NUMPY = False
                _link55 = _adsb55.ADSBLink(sdr_factory=_no_device55)
                _snap55 = _link55.snapshot(wait=5.0)
                check("ADS-B link reports no_library when numpy alone is missing",
                      _snap55.get("state") == "no_library"
                      and not _snap55.get("connected")
                      and "numpy" in (_snap55.get("reason") or ""),
                      f"got {_snap55}")
                _link55.stop()
            finally:
                _adsb55._HAVE_NUMPY = _saved_np55
            _link55 = _adsb55.ADSBLink(sdr_factory=_no_device55)
            _t0_55 = _time55.time()
            _snap55 = _link55.snapshot(wait=0)
            _dt55 = _time55.time() - _t0_55
            check("ADS-B snapshot() answers without blocking",
                  _dt55 < 2.0 and isinstance(_snap55, dict),
                  f"took {_dt55:.2f}s")
            _link55.stop()
            # 55d. API: GET /api/aircraft, shareable like
            # /api/repeaters (public broadcast data), never
            # blocking. The test hub has no RTL-SDR, so the
            # honest state here is no_library (this VM) or
            # no_device (a machine with pyrtlsdr but no dongle
            # driver) — never "starting" and never "connected".
            def _air_get():
                try:
                    _code, _body = get(base, "/api/aircraft")
                except urllib.error.HTTPError as exc:
                    return exc.code, {"aircraft": None}
                try:
                    return _code, json.loads(_body)
                except ValueError:
                    return _code, {"aircraft": None}

            _t0_55 = _time55.time()
            _code55, _air55 = _air_get()
            _dt55 = _time55.time() - _t0_55
            check("aircraft API returns the receiver state with an empty list (no device here)",
                  _code55 == 200 and _air55.get("connected") is False
                  and _air55.get("state") in ("no_library", "no_device",
                                              "no_signal", "disconnected")
                  and isinstance(_air55.get("reason"), str) and _air55.get("reason")
                  and _air55.get("aircraft") == []
                  and "updated_at" in _air55,
                  f"got {_code55} {_air55}")
            check("aircraft API never blocks (returns the last snapshot immediately)",
                  _dt55 < 5.0, f"took {_dt55:.2f}s")
            _code55, _body55 = _shared_req("GET", "/api/aircraft")
            try:
                _shared55 = json.loads(_body55)
            except ValueError:
                _shared55 = {"aircraft": None}
            check("aircraft API is shareable: a hotspot client GET is answered, not refused",
                  _code55 == 200 and _shared55.get("aircraft") == []
                  and _shared55.get("connected") is False,
                  f"got {_code55} {_shared55}")
            _hub_branch55 = open(os.path.join(BASE_DIR, "hub.py"),
                                 encoding="utf-8").read().split(
                '"/api/aircraft"')[1].split("elif parsed.path")[0]
            check("aircraft API branch has no localhost gate",
                  "localhost-only" not in _hub_branch55
                  and "_local_host" not in _hub_branch55,
                  "localhost gate present on a shareable endpoint")
            # A stubbed link proves the endpoint passes live
            # aircraft through unchanged (shape, not the radio).
            _real_link55 = getattr(hub, "adsb_link", None)

            class _StubADSBLink:
                def snapshot(self, wait=None):
                    return {"connected": True, "state": "connected",
                            "reason": "Receiving ADS-B on 1090 MHz.",
                            "aircraft": [{"icao": "40621D",
                                          "callsign": "",
                                          "lat": 52.25720, "lon": 3.91937,
                                          "altitude_ft": 38000, "speed_kt": None,
                                          "heading_deg": None,
                                          "vertical_rate_fpm": None,
                                          "last_seen": 1764450000.0,
                                          "age_s": 2.0}],
                            "updated_at": "2026-11-29T12:00:00Z"}

            try:
                hub.adsb_link = _StubADSBLink()
                _code55, _air55 = _air_get()
                check("aircraft API passes a live aircraft through with its position",
                      _code55 == 200 and _air55.get("connected") is True
                      and len(_air55.get("aircraft", [])) == 1
                      and _air55["aircraft"][0].get("icao") == "40621D"
                      and _air55["aircraft"][0].get("lat") == 52.25720
                      and _air55["aircraft"][0].get("altitude_ft") == 38000,
                      f"got {_code55} {_air55}")
                _code55, _body55 = _shared_req("GET", "/api/aircraft")
                try:
                    _shared55 = json.loads(_body55)
                except ValueError:
                    _shared55 = {"aircraft": None}
                check("aircraft API passes a live aircraft through to a shared client too",
                      _code55 == 200 and len(_shared55.get("aircraft", [])) == 1
                      and _shared55["aircraft"][0].get("icao") == "40621D",
                      f"got {_code55} {_shared55}")
            finally:
                hub.adsb_link = _real_link55
            # When adsb.py itself fails to import the link is None:
            # the endpoint must still report no_library (one of the
            # six documented states), never a seventh "unavailable"
            # state — the deploy verify step rejects anything
            # outside no_library / no_device / no_signal /
            # disconnected.
            try:
                hub.adsb_link = None
                _code55, _air55 = _air_get()
                check("aircraft API reports no_library (not unavailable) when the module did not load",
                      _code55 == 200 and _air55.get("connected") is False
                      and _air55.get("state") == "no_library"
                      and "unavailable" not in (_air55.get("state") or "")
                      and _air55.get("aircraft") == [],
                      f"got {_code55} {_air55}")
            finally:
                hub.adsb_link = _real_link55
        # 55e. Map page: the Aircraft tab and panel, the layer,
        # the 5 s poll, and the honest empty states. Aircraft
        # never print (like drawings and repeaters).
        check("map page has the Aircraft tab, panel, status, list and toggle",
              'data-panel="aircraft"' in _map
              and 'id="aircraft"' in _map
              and 'id="aircraft-status"' in _map
              and 'id="aircraft-list"' in _map
              and 'id="aircraft-toggle"' in _map,
              "Aircraft tab or panel missing from /map")
        check("map page adds the aircraft layer (triangle marker, rotated to the heading)",
              "aircraft-src" in _map and "aircraft-points" in _map
              and "aircraft-plane" in _map
              and '"icon-rotate"' in _map
              and "heading" in _map,
              "aircraft layer or heading rotation missing")
        check("map page polls /api/aircraft every 5 s and updates the markers in place",
              "fetch(\"/api/aircraft\"" in _map
              and "setTimeout(loadAircraft, 5000)" in _map
              and "setData" in _map,
              "aircraft poll or in-place update missing")
        check("map page shows an honest empty state when the receiver is down",
              "No aircraft heard yet" in _map
              and "Could not load aircraft from the hub." in _map
              and "Receiving ADS-B on 1090 MHz" in _map,
              "aircraft empty / down states missing")
        check("map page shows the aircraft detail card (callsign, ICAO, altitude, speed, heading)",
              "aircraftCardHtml" in _map
              and "Altitude" in _map and "Heading" in _map,
              "aircraft detail card missing")
        _hide55 = _map.find('["pins", "directions-panel", "drawings"]')
        check("aircraft tab stays visible for shared clients (not in the hidden household list)",
              _hide55 >= 0
              and "aircraft" not in _map[_hide55:_hide55 + 400],
              "aircraft is hidden from shared clients or the hide list changed")
        check("aircraft never prints (like drawings and repeaters)",
              "#drawings, #repeaters, #aircraft" in _map,
              "aircraft missing from the print rules")
        # 56. Remote ID drone layer (2026-11-29): the drone half of
        # our own tracker. Bluetooth Low Energy advertisements
        # (ASTM F3411) are decoded in pure Python (remoteid.py:
        # bleak) and served at /api/drones, shareable like
        # /api/aircraft. This VM has no bleak and no Bluetooth, so
        # the honest live state is no_library until bleak is
        # installed — never a crash and never an invented drone.
        # 56a. Decoder: known Remote ID frames decode to the right
        # fields. Vectors from the OpenDroneID test suite
        # (test_inout.c): the round-trip values those inputs
        # produce under the ASTM F3411 wire format (direction,
        # speed and altitude are quantised, so 215.7 deg decodes
        # back as 215, 5.4 m/s as 5.25, 5.25 m/s vertical as 5.0,
        # 176.9 m ceiling as 176.5, 360.52 s as 360.5 s).
        try:
            import remoteid as _rid56
        except ImportError:
            _rid56 = None
        check("remoteid module exists",
              _rid56 is not None, "remoteid.py missing")
        if _rid56 is not None:
            import struct as _st56

            def _enc_basic56(id_type, ua_type, uas_id):
                _o = bytearray(25)
                _o[0] = 0x02
                _o[1] = ((id_type & 0xF) << 4) | (ua_type & 0xF)
                _r = uas_id.encode("ascii")[:20]
                _o[2:2 + len(_r)] = _r
                return bytes(_o)

            def _enc_loc56(status, direction, speed_h, speed_v, lat, lon,
                           alt_baro, alt_geo, height_type, height,
                           horiz_acc, vert_acc, speed_acc, baro_acc,
                           timestamp, ts_acc):
                _o = bytearray(25)
                _o[0] = 0x12
                _db, _ew = ((int(direction - 180), 1) if direction >= 180
                            else (int(direction), 0))
                if speed_h is None or speed_h >= 254.25:
                    _sb, _mult = 0xFF, 0
                elif speed_h > 63.75:
                    _sb, _mult = int(speed_h / 0.75), 1
                else:
                    _sb, _mult = int(speed_h / 0.25), 0
                _o[1] = ((status & 0xF) << 4) | ((height_type & 0x1) << 2) \
                    | ((_ew & 0x1) << 1) | (_mult & 0x1)
                _o[2] = _db
                _o[3] = _sb
                _o[4] = (126 if speed_v is None
                         else max(-128, min(127, int(speed_v / 0.5)))) & 0xFF
                _st56.pack_into("<i", _o, 5, int(lat * 1e7))
                _st56.pack_into("<i", _o, 9, int(lon * 1e7))
                _st56.pack_into("<H", _o, 13, 0 if alt_baro is None else int((alt_baro + 1000) / 0.5))
                _st56.pack_into("<H", _o, 15, 0 if alt_geo is None else int((alt_geo + 1000) / 0.5))
                _st56.pack_into("<H", _o, 17, 0 if height is None else int((height + 1000) / 0.5))
                _o[19] = ((vert_acc & 0xF) << 4) | (horiz_acc & 0xF)
                _o[20] = ((baro_acc & 0xF) << 4) | (speed_acc & 0xF)
                _st56.pack_into("<H", _o, 21, 0xFFFF if timestamp is None else int(timestamp / 0.1))
                _o[23] = ts_acc & 0xF
                return bytes(_o)

            def _enc_sys56(op_loc_type, class_type, op_lat, op_lon,
                           area_count, area_radius, area_ceiling,
                           area_floor, category_eu, class_eu, op_alt_geo,
                           timestamp):
                _o = bytearray(25)
                _o[0] = 0x42
                _o[1] = ((class_type & 0x7) << 2) | (op_loc_type & 0x3)
                _st56.pack_into("<i", _o, 2, int(op_lat * 1e7))
                _st56.pack_into("<i", _o, 6, int(op_lon * 1e7))
                _st56.pack_into("<H", _o, 10, area_count)
                _o[12] = area_radius & 0xFF
                _st56.pack_into("<H", _o, 13, 0 if area_ceiling is None else int((area_ceiling + 1000) / 0.5))
                _st56.pack_into("<H", _o, 15, 0 if area_floor is None else int((area_floor + 1000) / 0.5))
                _o[17] = ((category_eu & 0xF) << 4) | (class_eu & 0xF)
                _st56.pack_into("<H", _o, 18, 0 if op_alt_geo is None else int((op_alt_geo + 1000) / 0.5))
                _st56.pack_into("<I", _o, 20, timestamp)
                return bytes(_o)

            def _enc_op56(op_id_type, operator_id):
                _o = bytearray(25)
                _o[0] = 0x52
                _o[1] = op_id_type & 0xFF
                _r = operator_id.encode("ascii")[:20]
                _o[2:2 + len(_r)] = _r
                return bytes(_o)

            def _enc_self56(desc_type, desc):
                _o = bytearray(25)
                _o[0] = 0x32
                _o[1] = desc_type & 0xFF
                _r = desc.encode("ascii")[:23]
                _o[2:2 + len(_r)] = _r
                return bytes(_o)

            def _enc_auth56(auth_type, data_page, last_page, length,
                            timestamp, data):
                _o = bytearray(25)
                _o[0] = 0x22
                _o[1] = ((data_page & 0xF) << 4) | (auth_type & 0xF)
                _o[2] = last_page & 0xFF
                _o[3] = length & 0xFF
                _st56.pack_into("<I", _o, 4, timestamp)
                _r = data[:17]
                _o[8:8 + len(_r)] = _r
                return bytes(_o)

            def _enc_pack56(messages):
                _o = bytearray(228)
                _o[0] = 0xF2
                _o[1] = 25
                _o[2] = len(messages) & 0xFF
                for _i, _m in enumerate(messages):
                    _o[3 + _i * 25:3 + (_i + 1) * 25] = _m
                return bytes(_o)

            _basic56 = _enc_basic56(2, 2, "12345678901234567890")
            _loc56 = _enc_loc56(2, 215.7, 5.4, 5.25, 45.539309, -122.966389,
                                100, 110, 1, 80, 1, 1, 2, 2, 360.52, 2)
            _auth0_56 = _enc_auth56(0, 0, 1, 40, 28000000, b"12345678901234567")
            _auth1_56 = _enc_auth56(0, 1, 1, 40, 28000000, b"12345678901234567890123")
            _self56 = _enc_self56(0, "DronesRUS: Real Estate")
            _sys56 = _enc_sys56(0, 1, 45.539319, -122.966379, 35, 75,
                                176.9, 41.7, 2, 4, 20.5, 28000000)
            _op56 = _enc_op56(0, "98765432100123456789")
            _pack56 = _enc_pack56([_basic56, _loc56, _auth0_56, _auth1_56,
                                   _self56, _sys56, _op56])
            check("Remote ID decoder reads the Basic ID (serial 12345678901234567890)",
                  _rid56.decode_message(_basic56) is not None
                  and _rid56.decode_message(_basic56).get("uas_id") == "12345678901234567890"
                  and _rid56.decode_message(_basic56).get("id_type") == 2
                  and _rid56.decode_message(_basic56).get("ua_type") == 2,
                  f"got {_rid56.decode_message(_basic56)}")
            _d56 = _rid56.decode_message(_loc56)
            check("Remote ID decoder reads the Location (position, altitudes, motion)",
                  _d56 is not None
                  and abs(_d56.get("latitude", 0) - 45.539309) < 1e-6
                  and abs(_d56.get("longitude", 0) - (-122.966389)) < 1e-6
                  and _d56.get("altitude_baro") == 100
                  and _d56.get("altitude_geo") == 110
                  and _d56.get("height") == 80
                  and _d56.get("direction") == 215
                  and abs(_d56.get("speed_horizontal", 0) - 5.25) < 1e-9
                  and _d56.get("speed_vertical") == 5.0
                  and _d56.get("status") == 2
                  and _d56.get("status_name") == "airborne"
                  and _d56.get("timestamp") == 360.5,
                  f"got {_d56}")
            _d56 = _rid56.decode_message(_sys56)
            check("Remote ID decoder reads the System (operator position, area, altitudes)",
                  _d56 is not None
                  and abs(_d56.get("operator_latitude", 0) - 45.539319) < 1e-6
                  and abs(_d56.get("operator_longitude", 0) - (-122.966379)) < 1e-6
                  and _d56.get("area_count") == 35
                  and _d56.get("area_radius") == 75
                  and _d56.get("area_ceiling") == 176.5
                  and _d56.get("area_floor") == 41.5
                  and _d56.get("operator_altitude_geo") == 20.5
                  and _d56.get("timestamp") == 28000000,
                  f"got {_d56}")
            _d56 = _rid56.decode_message(_op56)
            check("Remote ID decoder reads the Operator ID (98765432100123456789)",
                  _d56 is not None
                  and _d56.get("operator_id") == "98765432100123456789",
                  f"got {_d56}")
            _d56 = _rid56.decode_message(_pack56)
            check("Remote ID decoder reads the Message Pack (7 children, types 0,1,2,2,3,4,5)",
                  _d56 is not None and _d56.get("msg_pack_size") == 7
                  and len(_d56.get("messages", [])) == 7
                  and [m.get("type") for m in _d56["messages"]] == [0, 1, 2, 2, 3, 4, 5],
                  f"got {_d56}")
            check("Remote ID decoder rejects a short frame, a long frame, and an unknown type",
                  _rid56.decode_message(_basic56[:24]) is None
                  and _rid56.decode_message(_basic56 + b"\x00") is None
                  and _rid56.decode_message(bytes([0x62]) + _basic56[1:]) is None,
                  "bad frame accepted")
            _loc_bad56 = _enc_loc56(1, 90, 2.0, 0.0, 0.0, 0.0, None, None,
                                    0, None, 0, 0, 0, 0, None, 0)
            _d56 = _rid56.decode_message(_loc_bad56)
            check("Remote ID decoder reports an unknown position and altitude as None (not 0,0 / -1000)",
                  _d56 is not None and _d56.get("latitude") is None
                  and _d56.get("longitude") is None
                  and _d56.get("altitude_baro") is None
                  and _d56.get("altitude_geo") is None,
                  f"got {_d56}")
            _ble56 = {"0000fffa-0000-1000-8000-00805f9a34fb":
                      b"\x0d\x01" + _basic56}
            _msgs56 = _rid56.decode_ble_advertisement(_ble56)
            check("Remote ID BLE framing decodes the OpenDroneID service data (0x0D + counter)",
                  len(_msgs56) == 1
                  and _msgs56[0].get("uas_id") == "12345678901234567890",
                  f"got {_msgs56}")
            _msgs56 = _rid56.decode_ble_advertisement(
                {"0000fffa-0000-1000-8000-00805f9a34fb": b"\x0d\x02" + _pack56})
            check("Remote ID BLE framing decodes a Message Pack to its 7 children",
                  len(_msgs56) == 7
                  and _msgs56[0].get("uas_id") == "12345678901234567890",
                  f"got {_msgs56}")
            check("Remote ID BLE framing ignores service data on another UUID",
                  _rid56.decode_ble_advertisement(
                      {"0000180f-0000-1000-8000-00805f9a34fb": b"\x0d\x01" + _basic56}) == []
                  and _rid56.decode_ble_advertisement({}) == [],
                  "non-Remote ID service data decoded")
            # 56b. Tracker: in-memory, dedup by BLE address, 60 s
            # staleness, never an invented drone.
            _addr56 = "AA:BB:CC:DD:EE:01"
            _tr56 = _rid56.DroneTracker()
            check("Remote ID tracker starts empty (no invented drones)",
                  _tr56.drones(now=1000.0) == [])
            _tr56.update(_rid56.decode_message(_loc56), _addr56, 1000.0)
            _got56 = _tr56.drones(now=1000.0)
            check("Remote ID tracker holds a drone from a Location alone (address key, no serial yet)",
                  len(_got56) == 1 and _got56[0].get("id") == _addr56
                  and _got56[0].get("uas_id") is None
                  and abs(_got56[0].get("lat", 0) - 45.539309) < 1e-6
                  and _got56[0].get("altitude_m") == 110,
                  f"got {_got56}")
            _tr56.update(_rid56.decode_message(_basic56), _addr56, 1001.0)
            _tr56.update(_rid56.decode_message(_sys56), _addr56, 1002.0)
            _tr56.update(_rid56.decode_message(_op56), _addr56, 1003.0)
            _got56 = _tr56.drones(now=1003.0)
            check("Remote ID tracker lands the serial, operator position and operator ID on one drone",
                  len(_got56) == 1
                  and _got56[0].get("uas_id") == "12345678901234567890"
                  and abs(_got56[0].get("operator_lat", 0) - 45.539319) < 1e-6
                  and _got56[0].get("operator_id") == "98765432100123456789",
                  f"got {_got56}")
            _tr56.update(_rid56.decode_message(_loc56), _addr56, 1004.0)
            _got56 = _tr56.drones(now=1004.0)
            check("Remote ID tracker deduplicates a repeated Location by address",
                  len(_got56) == 1 and _got56[0].get("last_seen") == 1004.0,
                  f"got {_got56}")
            _got56 = _tr56.drones(now=1065.0)
            check("Remote ID tracker drops a drone unheard for 60 s",
                  _got56 == [], f"got {_got56}")
            # 56c. Link with a fake BLE scanner: the framed
            # advertisements must surface as one drone with a
            # serial and a position, and the missing-library /
            # missing-adapter states must be honest.
            import time as _time56

            class _FakeDevice56:
                def __init__(self, address):
                    self.address = address

            class _FakeAdv56:
                def __init__(self, service_data):
                    self.service_data = service_data
                    self.rssi = -60

            class _FakeScanner56:
                def __init__(self, callback):
                    self._cb = callback

                async def start(self):
                    _sd = {"0000fffa-0000-1000-8000-00805f9a34fb":
                           b"\x0d\x01" + _basic56}
                    self._cb(_FakeDevice56(_addr56), _FakeAdv56(_sd))
                    _sd = {"0000fffa-0000-1000-8000-00805f9a34fb":
                           b"\x0d\x02" + _loc56}
                    self._cb(_FakeDevice56(_addr56), _FakeAdv56(_sd))
                    _sd = {"0000fffa-0000-1000-8000-00805f9a34fb":
                           b"\x0d\x03" + _sys56}
                    self._cb(_FakeDevice56(_addr56), _FakeAdv56(_sd))

                async def stop(self):
                    return None

            _link56 = _rid56.RemoteIDLink(scanner_factory=_FakeScanner56)
            _snap56 = _link56.snapshot(wait=5.0)
            try:
                check("Remote ID link with a fake scanner reports connected",
                      _snap56.get("state") == "connected"
                      and _snap56.get("connected") is True,
                      f"got {_snap56.get('state')} / {_snap56.get('reason')}")
                _dr56 = []
                for _ in range(50):
                    _dr56 = _link56.snapshot(wait=0).get("drones", [])
                    if _dr56:
                        break
                    _time56.sleep(0.1)
                check("Remote ID link surfaces the fake scanner frames as one drone with a serial and a position",
                      len(_dr56) == 1 and _dr56[0].get("id") == _addr56
                      and _dr56[0].get("uas_id") == "12345678901234567890"
                      and _dr56[0].get("lat") is not None,
                      f"got {_dr56}")
            finally:
                _link56.stop()

            def _no_adapter56(callback):
                class _DeadScanner56:
                    async def start(self):
                        raise RuntimeError("No Bluetooth adapter found.")

                    async def stop(self):
                        return None
                return _DeadScanner56()

            _link56 = _rid56.RemoteIDLink(scanner_factory=_no_adapter56)
            _snap56 = _link56.snapshot(wait=5.0)
            try:
                check("Remote ID link reports no_device with a reason when Bluetooth is off / no adapter",
                      _snap56.get("state") == "no_device"
                      and not _snap56.get("connected")
                      and _snap56.get("reason")
                      and _snap56.get("drones") == [],
                      f"got {_snap56}")
            finally:
                _link56.stop()
            _link56 = _rid56.RemoteIDLink(scanner_factory=None, _force_no_library=True)
            _snap56 = _link56.snapshot(wait=5.0)
            try:
                check("Remote ID link reports no_library when bleak is missing",
                      _snap56.get("state") == "no_library"
                      and not _snap56.get("connected"),
                      f"got {_snap56}")
            finally:
                _link56.stop()
            _link56 = _rid56.RemoteIDLink(scanner_factory=_no_adapter56)
            _t0_56 = _time56.time()
            _snap56 = _link56.snapshot(wait=0)
            _dt56 = _time56.time() - _t0_56
            check("Remote ID snapshot() answers without blocking",
                  _dt56 < 2.0 and isinstance(_snap56, dict),
                  f"took {_dt56:.2f}s")
            _link56.stop()
            # 56d. API: GET /api/drones, shareable like
            # /api/aircraft (public broadcast data), never
            # blocking. The test hub has no bleak, so the honest
            # state here is no_library (this VM) or no_device (a
            # machine with bleak but no adapter / Bluetooth off) —
            # never "starting" and never "connected".
            def _dr_get():
                try:
                    _code, _body = get(base, "/api/drones")
                except urllib.error.HTTPError as exc:
                    return exc.code, {"drones": None}
                try:
                    return _code, json.loads(_body)
                except ValueError:
                    return _code, {"drones": None}

            _t0_56 = _time56.time()
            _code56, _dr56 = _dr_get()
            _dt56 = _time56.time() - _t0_56
            check("drones API returns the receiver state with an empty list (no adapter here)",
                  _code56 == 200 and _dr56.get("connected") is False
                  and _dr56.get("state") in ("no_library", "no_device",
                                              "no_signal", "disconnected")
                  and isinstance(_dr56.get("reason"), str) and _dr56.get("reason")
                  and _dr56.get("drones") == []
                  and "updated_at" in _dr56,
                  f"got {_code56} {_dr56}")
            check("drones API never blocks (returns the last snapshot immediately)",
                  _dt56 < 5.0, f"took {_dt56:.2f}s")
            _code56, _body56 = _shared_req("GET", "/api/drones")
            try:
                _shared56 = json.loads(_body56)
            except ValueError:
                _shared56 = {"drones": None}
            check("drones API is shareable: a hotspot client GET is answered, not refused",
                  _code56 == 200 and _shared56.get("drones") == []
                  and _shared56.get("connected") is False,
                  f"got {_code56} {_shared56}")
            _hub_branch56 = open(os.path.join(BASE_DIR, "hub.py"),
                                 encoding="utf-8").read().split(
                '"/api/drones"')[1].split("elif parsed.path")[0]
            check("drones API branch has no localhost gate",
                  "localhost-only" not in _hub_branch56
                  and "_local_host" not in _hub_branch56,
                  "localhost gate present on a shareable endpoint")
            # A stubbed link proves the endpoint passes live
            # drones through unchanged (shape, not the radio).
            _real_link56 = getattr(hub, "remoteid_link", None)

            class _StubRemoteIDLink:
                def snapshot(self, wait=None):
                    return {"connected": True, "state": "connected",
                            "reason": "Receiving Remote ID over Bluetooth.",
                            "drones": [{"id": "AA:BB:CC:DD:EE:01",
                                        "uas_id": "12345678901234567890",
                                        "lat": 45.53931, "lon": -122.96639,
                                        "altitude_m": 110, "speed_ms": 5.25,
                                        "heading_deg": 215,
                                        "vertical_speed_ms": 5.0,
                                        "operator_lat": 45.53932,
                                        "operator_lon": -122.96638,
                                        "operator_id": "98765432100123456789",
                                        "last_seen": 1764450000.0,
                                        "age_s": 2.0}],
                            "updated_at": "2026-11-29T12:00:00Z"}

            try:
                hub.remoteid_link = _StubRemoteIDLink()
                _code56, _dr56 = _dr_get()
                check("drones API passes a live drone through with its position",
                      _code56 == 200 and _dr56.get("connected") is True
                      and len(_dr56.get("drones", [])) == 1
                      and _dr56["drones"][0].get("uas_id") == "12345678901234567890"
                      and _dr56["drones"][0].get("lat") == 45.53931
                      and _dr56["drones"][0].get("altitude_m") == 110,
                      f"got {_code56} {_dr56}")
                _code56, _body56 = _shared_req("GET", "/api/drones")
                try:
                    _shared56 = json.loads(_body56)
                except ValueError:
                    _shared56 = {"drones": None}
                check("drones API passes a live drone through to a shared client too",
                      _code56 == 200 and len(_shared56.get("drones", [])) == 1
                      and _shared56["drones"][0].get("uas_id") == "12345678901234567890",
                      f"got {_code56} {_shared56}")
            finally:
                hub.remoteid_link = _real_link56
            # When remoteid.py itself fails to import the link is
            # None: the endpoint must still report no_library (one
            # of the six documented states), never a seventh
            # "unavailable" state.
            try:
                hub.remoteid_link = None
                _code56, _dr56 = _dr_get()
                check("drones API reports no_library (not unavailable) when the module did not load",
                      _code56 == 200 and _dr56.get("connected") is False
                      and _dr56.get("state") == "no_library"
                      and "unavailable" not in (_dr56.get("state") or "")
                      and _dr56.get("drones") == [],
                      f"got {_code56} {_dr56}")
            finally:
                hub.remoteid_link = _real_link56
        # 56e. Map page: the Drones tab and panel, the layer, the
        # 5 s poll, and the honest empty states. Drones never
        # print (like drawings, repeaters and aircraft).
        check("map page has the Drones tab, panel, status, list and toggle",
              'data-panel="drones"' in _map
              and 'id="drones"' in _map
              and 'id="drones-status"' in _map
              and 'id="drones-list"' in _map
              and 'id="drones-toggle"' in _map,
              "Drones tab or panel missing from /map")
        check("map page adds the drones layer (diamond marker, distinct from the aircraft triangles)",
              "drones-src" in _map and "drones-points" in _map
              and "drone-diamond" in _map
              and "droneFeature" in _map,
              "drones layer or diamond marker missing")
        check("map page polls /api/drones every 5 s and updates the markers in place",
              "fetch(\"/api/drones\"" in _map
              and "setTimeout(loadDrones, 5000)" in _map
              and "setData" in _map,
              "drones poll or in-place update missing")
        check("map page shows an honest empty state when the receiver is down",
              "No drones heard yet" in _map
              and "Could not load drones from the hub." in _map
              and "Receiving Remote ID over Bluetooth" in _map,
              "drones empty / down states missing")
        check("map page shows the drone detail card (serial, position, altitude, speed, heading, operator)",
              "droneCardHtml" in _map
              and "Altitude" in _map and "Heading" in _map
              and "Operator" in _map and "Position" in _map,
              "drone detail card missing")
        _hide56 = _map.find('["pins", "directions-panel", "drawings"]')
        check("drones tab stays visible for shared clients (not in the hidden household list)",
              _hide56 >= 0
              and "drones" not in _map[_hide56:_hide56 + 400],
              "drones is hidden from shared clients or the hide list changed")
        check("drones never print (like drawings, repeaters and aircraft)",
              "#drawings, #repeaters, #aircraft, #drones" in _map,
              "drones missing from the print rules")
        check("drones marker uses a palette colour (not orange, not yellow/amber)",
              "DRONE_COLOR = \"#4AA3FF\"" in _map
              and "#FF7043" not in _map.split("DRONE_COLOR")[1].split(";")[0],
              "drone marker colour is outside the palette")

        # 57. Radio platform bug hunt (2026-11-30): three real bugs
        # found by an independent check of the ADS-B (item 37) and
        # Remote ID (item 38) layers, each reproduced before fixing.
        # 57a. AircraftTracker had no lock (DroneTracker does): a
        # concurrent aircraft() + update() at the 200 cap raised
        # KeyError, which became a 503 on /api/aircraft. The
        # tracker now locks like DroneTracker.
        # 57b. ADSBLink stored device_index but _default_sdr_factory()
        # called _RtlSdr() with no arguments, so a configured device
        # index was ignored. The factory now takes the index, and
        # _attempt passes its own device_index through.
        # 57c. The ADS-B read loop called tracker.update() with no
        # guard: one malformed decoded dict (a non-numeric track)
        # raised and killed the whole receiver thread. The loop now
        # logs and drops a bad message, like remoteid's
        # _on_advertisement.
        if _adsb55 is not None:
            import threading as _th57
            import numpy as _np57
            # 57a. Thread safety: concurrent aircraft() + update()
            # at the cap must never raise.
            _tr57 = _adsb55.AircraftTracker()
            for _i57 in range(200):
                _tr57.update({"icao": "A%05d" % _i57}, 1000.0)
            _err57 = []
            _stop57 = _th57.Event()

            def _reader57():
                _t57 = 1000.0
                while not _stop57.is_set():
                    try:
                        _tr57.aircraft(_t57)
                    except Exception as _exc57:  # noqa: BLE001 - the test wants the exception
                        _err57.append(repr(_exc57))
                        _stop57.set()
                    _t57 += 0.001

            def _writer57():
                _n57 = 0
                while not _stop57.is_set():
                    _tr57.update({"icao": "N%05d" % _n57},
                                 1000.0 + _n57 * 0.001)
                    _n57 += 1

            _rt57 = _th57.Thread(target=_reader57)
            _wt57 = _th57.Thread(target=_writer57)
            _rt57.start()
            _wt57.start()
            _stop57.wait(timeout=3.0)
            _stop57.set()
            _rt57.join(timeout=3)
            _wt57.join(timeout=3)
            check("AircraftTracker: concurrent aircraft() + update() at the cap never raises",
                  len(_err57) == 0, _err57[:1])

            class _FakeRtl57:
                def __init__(self, *args, **kwargs):
                    _FakeRtl57.seen = (args, kwargs)
                    self.sample_rate = None
                    self.center_freq = None
                    self.gain = None

                def read_samples(self, n):
                    return _np57.zeros(n, dtype=complex)

                def close(self):
                    pass

            # 57b. The factory passes the device index through.
            _saved_rtl57 = _adsb55._RtlSdr
            _adsb55._RtlSdr = _FakeRtl57
            try:
                try:
                    _adsb55._default_sdr_factory(2)
                    _got57 = getattr(_FakeRtl57, "seen", ((), {}))
                except TypeError as _exc57b:
                    _got57 = ((), {"device_index": None,
                                   "error": repr(_exc57b)})
                check("ADS-B factory passes the device index to the SDR",
                      _got57[1].get("device_index") == 2, _got57)
            finally:
                _adsb55._RtlSdr = _saved_rtl57
            # 57b (continued). _attempt passes its device_index.
            # _HAVE_PYRTLSDR is False in this VM (pyrtlsdr is not
            # installed), so _attempt would bail out as no_library
            # before ever reaching the factory; force it on for
            # this check and restore it after. The factory records
            # EVERY call in a list: the hub's own live ADSBLink
            # (device_index 0, the config default) retries every
            # 10 s on a machine with pyrtlsdr installed, and its
            # retry can land after this link's call — so the
            # check asserts 3 was passed, not that it was the
            # only (or last) value recorded.
            _seen_factory57 = []

            def _rec_factory57(device_index=0):
                _seen_factory57.append(device_index)
                return _FakeRtl57()

            _saved_factory57 = _adsb55._default_sdr_factory
            _saved_have57 = _adsb55._HAVE_PYRTLSDR
            _adsb55._default_sdr_factory = _rec_factory57
            _adsb55._HAVE_PYRTLSDR = True
            try:
                _link57b = _adsb55.ADSBLink(device_index=3)
                _link57b.start()
                import time as _time57
                _time57.sleep(0.5)
                _link57b.stop()
                check("ADSBLink._attempt passes its device_index to the factory",
                      3 in _seen_factory57,
                      _seen_factory57)
            finally:
                _adsb55._default_sdr_factory = _saved_factory57
                _adsb55._HAVE_PYRTLSDR = _saved_have57
            # 57c. A malformed decoded dict must not kill the link.
            _saved_demod57 = _adsb55.demodulate
            _saved_decode57 = _adsb55.decode_message
            _adsb55.demodulate = lambda mag: ["8D40621D58C382D690C8AC2863A7"]
            _adsb55.decode_message = lambda h: {"icao": "40621D",
                                                 "track": "not-a-number"}
            try:
                _link57c = _adsb55.ADSBLink(sdr_factory=lambda: _FakeRtl57())
                _link57c.start()
                _time57.sleep(1.5)
                # Read the raw state, not snapshot() — snapshot()
                # restarts a dead thread and would mask the failure.
                _alive57 = (_link57c._thread is not None
                            and _link57c._thread.is_alive())
                _state57 = _link57c._state.get("state")
                check("ADS-B link survives a malformed decoded dict (stays connected)",
                      _alive57 and _state57 == "connected",
                      f"alive={_alive57} state={_state57}")
                _link57c.stop()
            finally:
                _adsb55.demodulate = _saved_demod57
                _adsb55.decode_message = _saved_decode57

        # §58. Wi-Fi Remote ID (bug-log item 42) — map layer.
        # The Drones tab shows Wi-Fi drones with a source tag;
        # BLE drones show no tag. The status line reports both
        # receivers. The marker stays the same diamond; the tag
        # is the only difference. (Decoder, tracker, link and
        # API checks for §58 are added with the rest of the
        # section when the scratch tests are folded in.)
        _map58 = os.path.join(os.path.dirname(__file__), "..",
                              "static", "map.html")
        _map58_text = open(_map58, encoding="utf-8").read()
        check("map drone row shows a Wi-Fi tag for Wi-Fi drones",
              ('"Wi-Fi"' in _map58_text
               and 'd.source' in _map58_text
               and "Wi-Fi" in _map58_text),
              "no Wi-Fi tag in the drone row label")
        check("map drone detail card shows the source (BLE / Wi-Fi / BLE + Wi-Fi)",
              ("Source" in _map58_text
               and "ble+wifi" in _map58_text),
              "no Source line in the drone detail card")
        check("map drones status line reports the Wi-Fi receiver",
              ("Wi-Fi" in _map58_text
               and 'wifi' in _map58_text
               and "monitor" in _map58_text.lower()),
              "no Wi-Fi receiver state in the drones status line")
        check("map drones footer counts Wi-Fi drones",
              ("via Wi-Fi" in _map58_text),
              "no Wi-Fi count in the drones footer")
        # Review fixes (2026-11-30). The footer is transport-
        # neutral ("positions from Remote ID.", never "over
        # Bluetooth" when a Wi-Fi drone is shown), the Wi-Fi
        # count uses the "·" separator, the detail card's
        # Source is BLE / Wi-Fi / BLE + Wi-Fi (a shared
        # droneSourceLabel, not a per-place "Bluetooth"), and
        # the status line reports the Wi-Fi receiver even when
        # the BLE link is down (a down BLE link must not hide
        # a working Wi-Fi receiver).
        check("map drones footer is transport-neutral (no 'over Bluetooth') and uses the middle-dot separator for the Wi-Fi count",
              "positions from Remote ID." in _map58_text
              and "positions from Remote ID over Bluetooth" not in _map58_text
              and "· \" + wifiN + \" via Wi-Fi" in _map58_text,
              "footer still attributes positions to Bluetooth / lacks the middle-dot Wi-Fi count")
        check("map drone detail card uses the shared droneSourceLabel (BLE / Wi-Fi / BLE + Wi-Fi)",
              "droneSourceLabel" in _map58_text
              and 'sourceLabel = "Bluetooth"' not in _map58_text
              and "Source \" + esc(droneSourceLabel(d.source))" in _map58_text,
              "detail card still hard-codes 'Bluetooth' as the source")
        _status58 = _map58_text[_map58_text.find("function renderDronesStatus"): _map58_text.find("function renderDrones()", _map58_text.find("function renderDronesStatus"))]
        check("map drones status line reports the Wi-Fi receiver even when BLE is down",
              "Wi-Fi: receiving" in _status58
              and _status58.find('} else {') < _status58.find('var w = dronesState.wifi')
              and _status58.find('var w = dronesState.wifi') < _status58.find('dronesStatus.textContent = text'),
              "Wi-Fi state is only reported when BLE is connected")
        # §58 (deploy). The deploy script and the admin setup
        # scripts exist (the deploy is the Task 7 deliverable;
        # the setup scripts are the monitor-mode + channel-hop
        # step the hub cannot do itself, because it runs
        # non-admin and WlanHelper needs admin).
        _scripts58 = os.path.join(os.path.dirname(__file__), "..",
                                  "scripts")
        check("Wi-Fi Remote ID deploy script exists",
              os.path.isfile(os.path.join(_scripts58,
                                         "deploy-wifirid.ps1")),
              "scripts/deploy-wifirid.ps1 missing")
        check("Wi-Fi Remote ID admin setup script exists",
              os.path.isfile(os.path.join(_scripts58,
                                         "wifi-rid-setup.ps1")),
              "scripts/wifi-rid-setup.ps1 missing")
        check("Wi-Fi Remote ID channel-hop script exists",
              os.path.isfile(os.path.join(_scripts58,
                                         "wifi-rid-hop.ps1")),
              "scripts/wifi-rid-hop.ps1 missing")
        # §58 (deploy). The deploy script and the admin setup
        # scripts exist, are ASCII-only (PowerShell 5.1 has no
        # use for a BOM or a stray non-ASCII byte), copy all
        # five changed files, install scapy, and run the laptop
        # smoke last. The setup script sets monitor mode via
        # WlanHelper and creates the channel-hop task (onstart);
        # the hop script loops channels 1/6/11. None of the
        # three scripts stops python by name (that would kill
        # Recoll's filters too).
        def _is_ascii58(path):
            try:
                with open(path, "rb") as _fh:
                    return max(_fh.read()) < 128
            except Exception:
                return False

        def _script58(name):
            return open(os.path.join(_scripts58, name),
                        encoding="utf-8").read()

        _deploy58 = _script58("deploy-wifirid.ps1")
        _setup58 = _script58("wifi-rid-setup.ps1")
        _hop58 = _script58("wifi-rid-hop.ps1")
        check("Wi-Fi Remote ID deploy script is ASCII-only",
              _is_ascii58(os.path.join(_scripts58, "deploy-wifirid.ps1")),
              "deploy-wifirid.ps1 has non-ASCII bytes")
        check("Wi-Fi Remote ID setup script is ASCII-only",
              _is_ascii58(os.path.join(_scripts58, "wifi-rid-setup.ps1")),
              "wifi-rid-setup.ps1 has non-ASCII bytes")
        check("Wi-Fi Remote ID channel-hop script is ASCII-only",
              _is_ascii58(os.path.join(_scripts58, "wifi-rid-hop.ps1")),
              "wifi-rid-hop.ps1 has non-ASCII bytes")
        check("deploy script copies all five changed files",
              all(f in _deploy58 for f in
                  ("wifirid.py", "remoteid.py", "hub.py",
                   "static\\map.html", "tests\\smoke_test.py")),
              "deploy-wifirid.ps1 does not copy all five files")
        check("deploy script copies the three Wi-Fi scripts from the scripts/ folder (where scp puts them)",
              all(s in _deploy58 for s in
                  ("scripts\\deploy-wifirid.ps1",
                   "scripts\\wifi-rid-setup.ps1",
                   "scripts\\wifi-rid-hop.ps1")),
              "deploy-wifirid.ps1 resolves the scripts from the home-dir root, not scripts/ (it would copy stale copies)")
        check("deploy script installs scapy and runs the laptop smoke last",
              "scapy" in _deploy58
              and "run-laptop-smoke" in "\n".join(_deploy58.splitlines()[-15:]),
              "deploy-wifirid.ps1 does not install scapy / run the smoke last")
        check("setup script sets monitor mode via WlanHelper and creates the onstart channel-hop task",
              "WlanHelper" in _setup58
              and "mode monitor" in _setup58
              and "WiFiRID-ChannelHop" in _setup58
              and ("AtStartup" in _setup58 or "onstart" in _setup58.lower())
              and "-InterfaceName" in _setup58,
              "wifi-rid-setup.ps1 does not set monitor mode / create the onstart task")
        check("setup script prints the verification steps (netsh + Wireshark monitor-mode check)",
              "netsh wlan show wirelesscapabilities" in _setup58
              and "Wireshark" in _setup58
              and "Monitor mode" in _setup58,
              "wifi-rid-setup.ps1 does not print the verification steps")
        check("hop script loops channels 1/6/11",
              all(c in _hop58 for c in ("1", "6", "11"))
              and "WlanHelper" in _hop58
              and "channel" in _hop58,
              "wifi-rid-hop.ps1 does not loop channels 1/6/11")
        check("none of the three Wi-Fi scripts stops python by name",
              all("Stop-Process -Name python" not in s for s in
                  (_deploy58, _setup58, _hop58)),
              "a Wi-Fi script contains 'Stop-Process -Name python'")
        # §58 (deploy hardening, found live 2026-11-30). A broken
        # SDR library must not crash the hub on startup: the
        # SDR++ folder's rtlsdr.dll is too old for pyrtlsdr
        # 0.5.1 (it lacks rtlsdr_set_dithering), and the import
        # raises AttributeError — not ImportError — which the
        # hub's try/except did not catch, so the hub died at
        # startup. The library imports must catch Exception, so
        # any load failure reports no_library instead. The
        # modules are loaded from their explicit file paths
        # (not sys.path), so the check is deterministic; a
        # module that is not deployed yet is skipped, not
        # failed (remoteid.py arrives with deploy-wifirid.ps1,
        # not deploy-adsb.ps1).
        import importlib.util as _ilu58
        import sys as _sys58

        def _load58(name, path, fake_pkg, fake_code):
            """Load a module from its file with a fake broken
            library package first on sys.path. Returns the
            loaded module, or None when the file is absent."""
            if not os.path.isfile(path):
                return None
            _fake58 = os.path.join(tmp, "fake-" + name + "58")
            os.makedirs(os.path.join(_fake58, fake_pkg), exist_ok=True)
            with open(os.path.join(_fake58, fake_pkg, "__init__.py"),
                      "w", encoding="utf-8") as _fh58:
                _fh58.write(fake_code)
            _sys58.path.insert(0, _fake58)
            _sys58.modules.pop(name, None)
            _sys58.modules.pop(fake_pkg, None)
            try:
                _spec58 = _ilu58.spec_from_file_location(name, path)
                _mod58 = _ilu58.module_from_spec(_spec58)
                _sys58.modules[name] = _mod58
                _spec58.loader.exec_module(_mod58)
                return _mod58
            finally:
                _sys58.path.remove(_fake58)
                _sys58.modules.pop(fake_pkg, None)
                _sys58.modules.pop(name, None)

        _base58 = os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))
        _adsb58 = _load58("adsb", os.path.join(_base58, "adsb.py"),
                          "rtlsdr",
                          "raise AttributeError(\"function 'rtlsdr_set_dithering' not found\")\n")
        if _adsb58 is not None:
            check("adsb.py imports safely when the rtlsdr DLL is too old (reports no_library, never crashes the hub)",
                  _adsb58._HAVE_PYRTLSDR is False
                  and _adsb58._RtlSdr is None,
                  f"_HAVE_PYRTLSDR={_adsb58._HAVE_PYRTLSDR}")
        _rid58 = _load58("remoteid",
                         os.path.join(_base58, "remoteid.py"),
                         "bleak",
                         "raise AttributeError(\"function 'BleakScanner' not found\")\n")
        if _rid58 is not None:
            check("remoteid.py imports safely when bleak is broken (reports no_library, never crashes the hub)",
                  _rid58._HAVE_BLEAK is False,
                  f"_HAVE_BLEAK={_rid58._HAVE_BLEAK}")
        # §58 (hub import safety, review fix 2026-11-30). The
        # hub must catch Exception — not just ImportError — on
        # the receiver imports (adsb, remoteid, wifirid): a
        # non-ImportError raised while importing a receiver
        # module (e.g. a stale DLL raising AttributeError, or
        # wifirid importing a broken remoteid) would otherwise
        # propagate and kill the hub at startup.
        _hub58 = open(os.path.join(_base58, "hub.py"),
                      encoding="utf-8").read()
        def _catches_exception58(mod):
            # The import block for `mod` is followed (within a
            # few lines) by "except Exception:" — a plain text
            # check, no regex escapes to get wrong.
            _i58 = _hub58.find("from %s import" % mod)
            if _i58 < 0:
                return False
            _seg58 = _hub58[_i58:_i58 + 600]
            _exc58 = _seg58.find("except Exception:")
            _imp58 = _seg58.find("except ImportError:")
            return _exc58 >= 0 and (_imp58 < 0 or _exc58 < _imp58)

        check("hub.py catches Exception (not just ImportError) on the receiver imports",
              _catches_exception58("adsb")
              and _catches_exception58("remoteid")
              and _catches_exception58("wifirid"),
              "a receiver import in hub.py still catches only ImportError")
        # §58 (decoder, tracker, link, API — folded in from the
        # scratch TDD). The 25-byte message encoders are the
        # OpenDroneID test vectors (same as §56); the beacon
        # builders are new here.
        import struct as _st58
        import wifirid as _wr58
        import remoteid as _rm58

        def _enc_basic58(id_type, ua_type, uas_id):
            _o = bytearray(25)
            _o[0] = 0x02
            _o[1] = ((id_type & 0xF) << 4) | (ua_type & 0xF)
            _r = uas_id.encode("ascii")[:20]
            _o[2:2 + len(_r)] = _r
            return bytes(_o)

        def _enc_loc58(status, direction, speed_h, speed_v, lat, lon,
                       alt_baro, alt_geo, height_type, height,
                       horiz_acc, vert_acc, speed_acc, baro_acc,
                       timestamp, ts_acc):
            _o = bytearray(25)
            _o[0] = 0x12
            _db, _ew = ((int(direction - 180), 1) if direction >= 180
                        else (int(direction), 0))
            if speed_h is None or speed_h >= 254.25:
                _sb, _mult = 0xFF, 0
            elif speed_h > 63.75:
                _sb, _mult = int(speed_h / 0.75), 1
            else:
                _sb, _mult = int(speed_h / 0.25), 0
            _o[1] = ((status & 0xF) << 4) | ((height_type & 0x1) << 2) \
                | ((_ew & 0x1) << 1) | (_mult & 0x1)
            _o[2] = _db
            _o[3] = _sb
            _o[4] = (126 if speed_v is None
                     else max(-128, min(127, int(speed_v / 0.5)))) & 0xFF
            _st58.pack_into("<i", _o, 5, int(lat * 1e7))
            _st58.pack_into("<i", _o, 9, int(lon * 1e7))
            _st58.pack_into("<H", _o, 13, 0 if alt_baro is None else int((alt_baro + 1000) / 0.5))
            _st58.pack_into("<H", _o, 15, 0 if alt_geo is None else int((alt_geo + 1000) / 0.5))
            _st58.pack_into("<H", _o, 17, 0 if height is None else int((height + 1000) / 0.5))
            _o[19] = ((vert_acc & 0xF) << 4) | (horiz_acc & 0xF)
            _o[20] = ((baro_acc & 0xF) << 4) | (speed_acc & 0xF)
            _st58.pack_into("<H", _o, 21, 0xFFFF if timestamp is None else int(timestamp / 0.1))
            _o[23] = ts_acc & 0xF
            return bytes(_o)

        # The OpenDroneID Location vector: 45.539309 /
        # -122.966389, 100/110/80 m, direction 215, 5.25 m/s,
        # 5.0 m/s vertical, 360.5 s.
        _loc58 = _enc_loc58(2, 215, 5.25, 5.0, 45.539309, -122.966389,
                            100, 110, 0, 80, 0, 0, 0, 0, 360.5, 0)

        def _mac58(mac):
            return bytes(int(b, 16) for b in mac.split(":"))

        def _beacon58(addr2="aa:bb:cc:dd:ee:ff", ies=b""):
            _hdr = (b"\x80\x00" + b"\x00\x00"
                    + b"\xff\xff\xff\xff\xff\xff"
                    + _mac58(addr2) + _mac58(addr2) + b"\x00\x00")
            _fixed = b"\x00" * 8 + b"\x64\x00" + b"\x01\x00"
            return _hdr + _fixed + ies

        def _beacon_ie58(oui, msg, addr2="aa:bb:cc:dd:ee:ff"):
            _data = oui + b"\x0d\x01" + msg
            return _beacon58(addr2=addr2,
                             ies=bytes([221, len(_data)]) + _data)

        def _basic58(serial):
            return {"type": 0x0, "message_type": "basic_id",
                    "protocol_version": 2, "id_type": 1, "ua_type": 1,
                    "uas_id": serial}

        def _locd58(lat, lon):
            return {"type": 0x1, "message_type": "location",
                    "protocol_version": 2, "status": 2,
                    "status_name": "airborne", "direction": 180,
                    "speed_horizontal": 5.0, "speed_vertical": 0.0,
                    "latitude": lat, "longitude": lon,
                    "altitude_baro": 100, "altitude_geo": 110,
                    "height": 80, "height_type": 0,
                    "horiz_accuracy": 0, "vert_accuracy": 0,
                    "speed_accuracy": 0, "baro_accuracy": 0,
                    "timestamp": 100.0, "ts_accuracy": 0}

        # Decoder.
        _d58 = _wr58.decode_wifi_beacon(_beacon_ie58(b"\xfa\x0b\xbc", _loc58))
        check("Wi-Fi beacon ASTM IE decodes (Location, serial, position)",
              len(_d58) == 1 and _d58[0]["message_type"] == "location"
              and abs(_d58[0]["latitude"] - 45.539309) < 1e-5
              and abs(_d58[0]["longitude"] - (-122.966389)) < 1e-5,
              f"got {_d58}")
        check("Wi-Fi beacon with only a DJI DroneID IE is ignored (different OUI)",
              _wr58.decode_wifi_beacon(_beacon_ie58(b"\x26\x37\x12", b"\x00" * 25)) == [],
              "DJI OUI decoded as ASTM")
        check("Wi-Fi beacon with a truncated ASTM IE is dropped",
              _wr58.decode_wifi_beacon(_beacon_ie58(b"\xfa\x0b\xbc", b"\x00" * 10)) == [],
              "truncated IE decoded")
        _both58 = (bytes([221, 28]) + b"\x26\x37\x12" + b"\x00" * 25
                   + bytes([221, 30]) + b"\xfa\x0b\xbc" + b"\x0d\x01" + _loc58)
        _db58 = _wr58.decode_wifi_beacon(_beacon58(ies=_both58))
        check("Wi-Fi beacon with DJI + ASTM IEs decodes only the ASTM one",
              len(_db58) == 1 and _db58[0]["message_type"] == "location",
              f"got {_db58}")
        _data58 = bytearray(_beacon_ie58(b"\xfa\x0b\xbc", _loc58))
        _data58[0] = 0x08  # a data frame, not a beacon
        check("Wi-Fi data frame is ignored (beacons and probe responses only)",
              _wr58.decode_wifi_beacon(bytes(_data58)) == [],
              "data frame decoded")
        check("Wi-Fi short/truncated frame is ignored (never a crash)",
              _wr58.decode_wifi_beacon(b"\x80\x00") == []
              and _wr58.decode_wifi_beacon(b"") == [],
              "short frame decoded")
        # The framing seam (plan Task 1): the raw 25-byte
        # message bytes are what the decoder sees — the OUI +
        # type + counter are stripped, and a frame with no
        # ASTM element yields None.
        check("extract_rid_payload returns the raw 25-byte message (OUI + type + counter stripped)",
              _wr58.extract_rid_payload(_beacon_ie58(b"\xfa\x0b\xbc", _loc58)) == _loc58,
              "extract_rid_payload did not return the 25-byte message")
        check("extract_rid_payload returns None for a DJI-only frame",
              _wr58.extract_rid_payload(_beacon_ie58(b"\x26\x37\x12", b"\x00" * 25)) is None,
              "extract_rid_payload returned a payload for a DJI frame")
        # wifirid.py carries no em-dashes in its user-facing
        # reasons (the hub's convention is plain hyphens).
        check("wifirid.py has no em-dashes (user-facing reasons use plain hyphens)",
              "\u2014" not in open(os.path.join(_base58, "wifirid.py"),
                                   encoding="utf-8").read(),
              "wifirid.py still contains an em-dash")
        # Source MAC.
        check("Wi-Fi frame source is the 802.11 header address 2",
              _wr58.wifi_frame_source(_beacon58(addr2="aa:bb:cc:dd:ee:ff")) == "aa:bb:cc:dd:ee:ff",
              "wrong source address")
        check("Wi-Fi short frame has no source address",
              _wr58.wifi_frame_source(b"\x80\x00") is None,
              "short frame gave a source")
        # Tracker merge.
        _t58 = _rm58.DroneTracker()
        _t58.update(_basic58("DRONE123"), "aa:bb:cc:dd:ee:01", 1000.0, source="ble")
        _t58.update(_basic58("DRONE123"), "aa:bb:cc:dd:ee:02", 1001.0, source="wifi")
        _m58 = _t58.drones(1001.0)
        check("Tracker merges the same serial heard on BLE and Wi-Fi into one drone (ble+wifi)",
              len(_m58) == 1 and _m58[0]["source"] == "ble+wifi"
              and _m58[0]["uas_id"] == "DRONE123",
              f"got {_m58}")
        _t58b = _rm58.DroneTracker()
        _t58b.update(_basic58("AAA"), "aa:bb:cc:dd:ee:01", 1000.0, source="ble")
        _t58b.update(_basic58("BBB"), "aa:bb:cc:dd:ee:02", 1001.0, source="wifi")
        check("Tracker keeps different serials separate (two drones)",
              len(_t58b.drones(1001.0)) == 2,
              "different serials merged")
        _t58c = _rm58.DroneTracker()
        _t58c.update(_basic58("AAA"), "aa:bb:cc:dd:ee:01", 1000.0)
        _g58 = _t58c.drones(1000.0)
        check("BLE path unchanged when no source is given (defaults to ble)",
              len(_g58) == 1 and _g58[0]["source"] == "ble"
              and _g58[0]["id"] == "aa:bb:cc:dd:ee:01",
              f"got {_g58}")
        _t58d = _rm58.DroneTracker()
        _t58d.update(_basic58("DRONE123"), "aa:bb:cc:dd:ee:01", 1000.0, source="ble")
        _t58d.update(_locd58(45.0, -122.0), "aa:bb:cc:dd:ee:01", 1001.0, source="ble")
        _t58d.update(_basic58("DRONE123"), "aa:bb:cc:dd:ee:02", 1002.0, source="wifi")
        _t58d.update(_locd58(46.0, -123.0), "aa:bb:cc:dd:ee:02", 1003.0, source="wifi")
        _h58 = _t58d.drones(1003.0)
        check("Merged drone keeps the fresher position (Wi-Fi Location wins)",
              len(_h58) == 1 and _h58[0]["source"] == "ble+wifi"
              and abs(_h58[0]["lat"] - 46.0) < 1e-5
              and abs(_h58[0]["lon"] - (-123.0)) < 1e-5,
              f"got {_h58}")
        _t58e = _rm58.DroneTracker()
        _t58e.update(_locd58(45.0, -122.0), "aa:bb:cc:dd:ee:01", 1000.0, source="ble")
        _t58e.update(_locd58(46.0, -123.0), "aa:bb:cc:dd:ee:02", 1001.0, source="wifi")
        check("A record with no serial never merges (two drones)",
              len(_t58e.drones(1001.0)) == 2,
              "no-serial records merged")
        # Link (fake capture seam).
        class _FakeCap58:
            def __init__(self, callback):
                self._callback = callback
                self.started = False

            def start(self):
                self.started = True

            def stop(self):
                self.started = False

            def emit(self, frame):
                self._callback(frame)

        _link58a = _wr58.WiFiRIDLink(_force_no_library=True)
        _snap58a = _link58a.snapshot(wait=3.0)
        check("Wi-Fi link reports no_library when scapy is missing",
              _snap58a["state"] == "no_library"
              and _snap58a["connected"] is False
              and _snap58a["drones"] == [],
              f"got {_snap58a}")
        _link58b = _wr58.WiFiRIDLink(capture_factory=_FakeCap58)
        _snap58b = _link58b.snapshot(wait=3.0)
        check("Wi-Fi link reports no_device when no interface is configured",
              _snap58b["state"] == "no_device"
              and "wifi_rid_interface" in _snap58b["reason"],
              f"got {_snap58b}")
        _link58c = _wr58.WiFiRIDLink(interface="Wi-Fi 2", capture_factory=_FakeCap58)
        _link58c.start()
        _link58c.snapshot(wait=3.0)
        _fake58c = _link58c._capture
        _fake58c.emit(_beacon_ie58(b"\xfa\x0b\xbc", _loc58))
        _snap58c = _link58c.snapshot()
        check("Wi-Fi link decodes a beacon through the capture (one wifi drone, monitor true)",
              _snap58c["connected"] is True
              and len(_snap58c["drones"]) == 1
              and _snap58c["drones"][0]["source"] == "wifi"
              and _snap58c["wifi"]["frames_rid"] == 1
              and _snap58c["wifi"]["monitor"] is True,
              f"got {_snap58c}")
        _link58c.stop()
        _link58d = _wr58.WiFiRIDLink(interface="Wi-Fi 2", capture_factory=_FakeCap58)
        _link58d.start()
        _link58d.snapshot(wait=3.0)
        _fake58d = _link58d._capture
        _fake58d.emit(b"\x08\x00" + b"\x00" * 40)  # a data frame, not management
        _snap58d = _link58d.snapshot()
        check("Wi-Fi link reports not-monitor-mode when frames arrive but none are management",
              _snap58d["wifi"]["monitor"] is False
              and "monitor mode" in _snap58d["reason"].lower(),
              f"got {_snap58d}")
        _link58d.stop()
        _link58e = _wr58.WiFiRIDLink(interface="Wi-Fi 2", capture_factory=_FakeCap58)
        _link58e.start()
        _link58e.snapshot(wait=3.0)
        _fake58e = _link58e._capture
        _fake58e.emit(b"\x80\x00")
        _fake58e.emit(b"not a frame at all, just bytes")
        _snap58e = _link58e.snapshot()
        check("Wi-Fi link never crashes on a bad frame (stays connected, no drones)",
              _snap58e["connected"] is True
              and _snap58e["drones"] == [],
              f"got {_snap58e}")
        _link58e.stop()
        # Review fixes (2026-11-30). The monitor-mode reason
        # must NOT expire to no_signal: a capture that sees
        # frames but zero management frames is a setup problem
        # (not in monitor mode), not "no drone nearby" — so
        # after 60 s the state stays connected with the
        # monitor-mode reason.
        _link58f = _wr58.WiFiRIDLink(interface="Wi-Fi 2", capture_factory=_FakeCap58)
        _link58f.start()
        _link58f.snapshot(wait=3.0)
        _fake58f = _link58f._capture
        _fake58f.emit(b"\x08\x00" + b"\x00" * 40)  # a data frame, not management
        import time as _time58f
        # Pretend 120 s have passed since connect with no
        # Remote ID frame (the _refresh() no_signal trigger).
        _link58f._connected_at = _time58f.time() - 120
        _link58f._last_frame_at = None
        _link58f._refresh()
        _snap58f = _link58f.snapshot()
        check("Wi-Fi monitor-mode reason does not expire to no_signal (stays connected, monitor-mode reason)",
              _snap58f["state"] == "connected"
              and _snap58f["wifi"]["monitor"] is False
              and "monitor mode" in _snap58f["reason"].lower(),
              f"got {_snap58f}")
        _link58f.stop()
        # The reported channel is refreshed (the hopper changes
        # it every 2 s, so a connect-time read goes stale): a
        # re-read through the throttle picks up the new value.
        _link58g = _wr58.WiFiRIDLink(interface="Wi-Fi 2", capture_factory=_FakeCap58)
        _link58g.start()
        _link58g.snapshot(wait=3.0)
        _saved_read58 = _wr58._read_channel
        _wr58._read_channel = lambda iface: 11
        try:
            _link58g._last_channel_read_at = 0.0
            _link58g._refresh()
            _ch58 = _link58g._channel
        finally:
            _wr58._read_channel = _saved_read58
        check("Wi-Fi link refreshes the reported channel (not just the connect-time value)",
              _ch58 == 11, f"channel={_ch58}")
        _link58g.stop()
        # A corrupt stream must not flood hub.log: the
        # per-bad-frame log is throttled to at most one line a
        # minute (the first failure still surfaces). A tracker
        # that raises on every frame is the corrupt stream.
        _log58h = []

        class _RaisingTracker58:
            def update(self, *a, **k):
                raise ValueError("bad frame")

            def drones(self, now):
                return []

        _link58h = _wr58.WiFiRIDLink(interface="Wi-Fi 2", capture_factory=_FakeCap58,
                                     tracker=_RaisingTracker58(), log=_log58h.append)
        _link58h.start()
        _link58h.snapshot(wait=3.0)
        _fake58h = _link58h._capture
        for _i58h in range(3):
            _fake58h.emit(_beacon_ie58(b"\xfa\x0b\xbc", _loc58))
        _bad58h = [m for m in _log58h if "frame failed" in m]
        check("Wi-Fi bad-frame log is throttled (at most one line per minute, not one per frame)",
              len(_bad58h) == 1, f"logged {_bad58h}")
        _link58h.stop()
        # API merge (stubbed links, same shape as §56).
        _real_ble58 = getattr(hub, "remoteid_link", None)
        _real_wifi58 = getattr(hub, "wifirid_link", None)

        class _StubBle58:
            def snapshot(self, wait=None):
                return {"connected": True, "state": "connected",
                        "reason": "Receiving Remote ID over Bluetooth.",
                        "drones": [{"id": "AA:BB:CC:DD:EE:01", "source": "ble",
                                    "uas_id": "DRONE123", "lat": 45.53931,
                                    "lon": -122.96639, "altitude_m": 110,
                                    "speed_ms": 5.25, "heading_deg": 215,
                                    "vertical_speed_ms": 5.0,
                                    "operator_lat": 45.53932,
                                    "operator_lon": -122.96638,
                                    "operator_id": "OP123",
                                    "last_seen": 1764450000.0, "age_s": 2.0}],
                        "frames_seen": 3, "drones_tracked": 1,
                        "last_frame_at": 1764450000.0,
                        "updated_at": "2026-11-30T12:00:00Z"}

        class _StubWifi58:
            def snapshot(self, wait=None):
                return {"connected": True, "state": "connected",
                        "reason": "Receiving Remote ID over Wi-Fi.",
                        "drones": [{"id": "AA:BB:CC:DD:EE:02", "source": "wifi",
                                    "uas_id": "DRONE456", "lat": 46.0,
                                    "lon": -123.0, "altitude_m": 120,
                                    "speed_ms": 6.0, "heading_deg": 90,
                                    "vertical_speed_ms": 0.0,
                                    "operator_lat": None, "operator_lon": None,
                                    "operator_id": None,
                                    "last_seen": 1764450000.0, "age_s": 1.0}],
                        "frames_seen": 2, "drones_tracked": 1,
                        "last_frame_at": 1764450000.0,
                        "updated_at": "2026-11-30T12:00:00Z",
                        "wifi": {"connected": True, "state": "connected",
                                 "reason": "Receiving Remote ID over Wi-Fi.",
                                 "frames_total": 50, "frames_mgmt": 40,
                                 "frames_rid": 2, "channel": 6,
                                 "monitor": True}}

        try:
            hub.remoteid_link = _StubBle58()
            hub.wifirid_link = _StubWifi58()
            _snap58f = hub.drones()
            check("API merges BLE and Wi-Fi drones (wifi sub-object, both sources listed)",
                  "wifi" in _snap58f
                  and _snap58f["wifi"]["state"] == "connected"
                  and _snap58f["wifi"]["frames_rid"] == 2
                  and _snap58f["wifi"]["channel"] == 6
                  and _snap58f["wifi"]["monitor"] is True
                  and all("source" in d for d in _snap58f["drones"])
                  and sorted(d["source"] for d in _snap58f["drones"]) == ["ble", "wifi"],
                  f"got {_snap58f}")
            hub.wifirid_link = None
            _snap58g = hub.drones()
            check("API reports wifi no_library (not a crash) when the Wi-Fi module did not load",
                  _snap58g["wifi"]["state"] == "no_library"
                  and _snap58g["wifi"]["connected"] is False
                  and _snap58g["drones"][0]["source"] == "ble",
                  f"got {_snap58g}")
        finally:
            hub.remoteid_link = _real_ble58
            hub.wifirid_link = _real_wifi58

        # 59. One-line top bar (2026-11-30, item 43): the 7-item nav
        # wrapped to two rows at every desktop width — measured with
        # the real Inter glyph widths, the nav is ~708px against a
        # ~688px middle column at 1920px (~684 vs ~622 at 1366px).
        # The nav never wraps now, the search column and nav padding
        # are tightened so it fits, the caret is a CSS chevron
        # (Inter has no U+25BE glyph, so it rendered in a fallback
        # font), and the menus fade/slide instead of snapping. The
        # map toolbar gets the same one-line treatment (nowrap +
        # horizontal scroll). Small phones keep the wrap.
        _views59 = _re.search(r"\.views\s*\{([^}]*)\}", _htext)
        check("nav never wraps (flex-wrap: nowrap on .views)",
              _views59 is not None
              and "flex-wrap: nowrap" in _views59.group(1),
              "views rule missing or still wraps")
        check("search column narrowed so the nav fits (max 340px)",
              "clamp(220px, 24vw, 340px)" in _htext
              and "clamp(260px, 29vw, 440px)" not in _htext,
              "app-bar search column still the wide one")
        check("nav link padding tightened (max 9px a side)",
              "clamp(5px, .6vw, 9px)" in _htext
              and "clamp(6px, .75vw, 12px)" not in _htext,
              "nav link padding still the wide one")
        check("brand sub hides below 1300px (frees room for the nav)",
              _re.search(r"@media\s*\(max-width:\s*1300px\)\s*\{[^}]*"
                         r"\.brand\s+\.sub\s*\{\s*display:\s*none",
                         _htext) is not None,
              "no 1300px media query hiding the brand sub")
        check("caret is a CSS chevron, not the fallback-font glyph",
              ".nav-chevron" in _htext
              and "rotate(45deg)" in _htext
              and "\u25be" not in _htext,
              "caret still the text glyph")
        _menu59 = _re.search(r"\.nav-menu\s*\{([^}]*)\}", _htext)
        check("menu fades/slides in instead of snapping (visibility + opacity)",
              _menu59 is not None
              and "visibility: hidden" in _menu59.group(1)
              and "opacity: 0" in _menu59.group(1)
              and "transition:" in _menu59.group(1)
              and "display: none" not in _menu59.group(1),
              "nav-menu still display:none/block")
        _open59 = _re.search(r"\.nav-item:hover\s+\.nav-menu[^{]*\{([^}]*)\}",
                             _htext)
        check("menu open state is visible + opaque (not display: block)",
              _open59 is not None
              and "visibility: visible" in _open59.group(1)
              and "opacity: 1" in _open59.group(1)
              and "display: block" not in _open59.group(1),
              "menu open rule missing or still display:block")
        check("menu styling tightened (7px radius, 7px item padding)",
              _menu59 is not None
              and "border-radius: 7px" in _menu59.group(1)
              and "padding: 7px 10px" in _htext,
              "menu radius/padding not tightened")
        check("all seven nav items and their dropdowns still present",
              _htext.count('class="nav-item"') == 7
              and _htext.count('class="nav-menu"') == 7,
              "a nav item or dropdown went missing")
        check("small phones still let the nav wrap (max-width 570px)",
              _re.search(r"@media\s*\(max-width:\s*570px\)\s*\{[\s\S]*?"
                         r"\.views\s*\{[^}]*flex-wrap:\s*wrap",
                         _htext) is not None,
              "no phone fallback for the nav wrap")
        _toolbar59 = _re.search(r"#toolbar\s*\{([^}]*)\}", _map)
        check("map toolbar never wraps (nowrap + horizontal scroll)",
              _toolbar59 is not None
              and "flex-wrap: nowrap" in _toolbar59.group(1)
              and "overflow-x: auto" in _toolbar59.group(1),
              "toolbar rule missing or still wraps")
        check("map toolbar scrollbar hidden (clean look)",
              "#toolbar::-webkit-scrollbar" in _map,
              "toolbar scrollbar rule missing")
        check("map toolbar keeps all its controls",
              'id="map-home"' in _map and 'id="map-look"' in _map
              and 'id="pinmode"' in _map and 'id="draw-mode"' in _map
              and 'id="print-map"' in _map and 'id="panels-toggle"' in _map
              and 'id="map-search"' in _map,
              "a toolbar control went missing")
        # 59b. Fit measurement (Spec review finding c2): the clamp
        # strings above do not prove the nav fits — measure the real
        # Inter glyph widths and assert the nav fits its grid column
        # at 1920 and 1366 CSS px. The layout numbers are parsed out
        # of the served CSS (not hardcoded), so a future CSS change
        # that breaks the fit goes red here. Skipped where fontTools
        # or the font file is missing (the laptop smoke has neither).
        _have_font59 = False
        try:
            from fontTools.ttLib import TTFont as _TTFont59
            from fontTools.varLib.instancer import instantiateVariableFont as _inst59
            _font59 = os.path.join(BASE_DIR, "static", "brand", "inter.woff2")
            _have_font59 = os.path.isfile(_font59)
        except ImportError:
            _have_font59 = False
        if not _have_font59:
            print("SKIP nav fit measurement — fontTools or inter.woff2 missing")
        else:
            try:
                def _grab59(_pat, _name):
                    _m59 = _re.search(_pat, _htext, _re.S)
                    if not _m59:
                        raise ValueError("could not parse " + _name)
                    return _m59
                _cw59 = float(_grab59(r"--content-width:\s*([\d.]+)px",
                                      "content-width").group(1))
                _gut59 = tuple(float(_x) for _x in _grab59(
                    r"--gutter:\s*clamp\(([\d.]+)px,\s*([\d.]+)vw,\s*([\d.]+)px\)",
                    "gutter").groups())
                _srch59 = tuple(float(_x) for _x in _grab59(
                    r"\.app-bar\s*\{[^}]*grid-template-columns:\s*auto\s+minmax\(0,\s*1fr\)\s*"
                    r"clamp\(([\d.]+)px,\s*([\d.]+)vw,\s*([\d.]+)px\)",
                    "app-bar search column").groups())
                _gap59 = tuple(float(_x) for _x in _grab59(
                    r"\.app-bar\s*\{[^}]*gap:\s*[\d.]+px\s+clamp\(([\d.]+)px,\s*"
                    r"([\d.]+)vw,\s*([\d.]+)px\)", "app-bar gap").groups())
                _pad59 = tuple(float(_x) for _x in _grab59(
                    r"\.views a\s*\{[^}]*padding:\s*6px\s+clamp\(([\d.]+)px,\s*"
                    r"([\d.]+)vw,\s*([\d.]+)px\)", "nav link padding").groups())
                _sub59 = float(_grab59(
                    r"@media\s*\(max-width:\s*([\d.]+)px\)\s*\{[^}]*\.brand\s+\.sub\s*\{\s*display:\s*none",
                    "brand sub breakpoint").group(1))
                def _clamp59(_lo, _pct, _hi, _vw):
                    return min(max(_lo, _pct / 100.0 * _vw), _hi)
                def _tw59(_font, _text, _size):
                    _cmap = _font.getBestCmap()
                    _hmtx = _font["hmtx"]
                    _upm = _font["head"].unitsPerEm
                    _w59 = 0
                    for _c in _text:
                        if ord(_c) not in _cmap:
                            raise ValueError("no glyph for %r" % _c)
                        _w59 += _hmtx[_cmap[ord(_c)]][0]
                    return _w59 / _upm * _size
                _f600_59 = _TTFont59(_font59)
                _inst59(_f600_59, {"wght": 600}, inplace=True)
                _f700_59 = _TTFont59(_font59)
                _inst59(_f700_59, {"wght": 700}, inplace=True)
                _f400_59 = _TTFont59(_font59)
                _inst59(_f400_59, {"wght": 400}, inplace=True)
                _fit59 = True
                _detail59 = ""
                for _vw59 in (1920, 1366):
                    _inner59 = min(_cw59, _vw59) - 2 * _clamp59(*_gut59, _vw59)
                    _brand59 = 34 + 9 + _tw59(_f700_59, "Pandora\u2019s Box",
                                            _clamp59(19, 1.8, 23, _vw59))
                    if _vw59 > _sub59:
                        _brand59 += 9 + _tw59(_f400_59, "Mk1", 12)
                    _middle59 = (_inner59 - _brand59
                                 - _clamp59(*_srch59, _vw59)
                                 - 2 * _clamp59(*_gap59, _vw59))
                    _pad59v = _clamp59(*_pad59, _vw59)
                    _nav59 = 0
                    for _label59 in ("Command Center", "Map", "Radio", "Library",
                                     "Inventory", "Family Plan", "Settings"):
                        # label text + padding; chevron 7px + the
                        # 5px gap inside the toggle button = 12px.
                        _nav59 += _tw59(_f600_59, _label59, 14) + 2 * _pad59v + 12
                    _nav59 += 6 * 4
                    if _nav59 > _middle59:
                        _fit59 = False
                        _detail59 += (f" vw{_vw59}: nav {_nav59:.1f} > "
                                      f"column {_middle59:.1f};")
                check("nav fits its grid column at 1920 and 1366 (measured Inter widths)",
                      _fit59, _detail59 or "measured fit")
            except ValueError as _e59:
                check("nav fits its grid column at 1920 and 1366 (measured Inter widths)",
                      False, "measurement setup failed: " + str(_e59))

        # §60. UI polish (bug-log item 44) — one token system.
        # 60a. map.html :root defines the tokens ui.html has, so
        # the map page stops hardcoding the same values.
        _root60 = _re.search(r":root\s*\{([^}]*)\}", _map)
        _tokens60a = ["--line2:", "--muted2:", "--accent-soft:",
                      "--on-accent:", "--green:", "--accent-dim:",
                      "--accent-tint:", "--dur-exit:", "--ease-exit:",
                      "--sans:", "--mono:", "--radius-sm:",
                      "--radius-md:", "--radius-lg:", "--shadow-menu:",
                      "--shadow-modal:", "--text-xs:", "--text-sm:",
                      "--text-md:", "--text-base:", "--text-lg:",
                      "--text-xl:", "--text-2xl:", "--text-3xl:",
                      "--pin-on-light:", "--panel-overlay:",
                      "--tab-line:"]
        check("map :root defines the shared design tokens",
              _root60 is not None
              and all(t in _root60.group(1) for t in _tokens60a),
              "map :root is missing tokens")
        # 60b. No hardcoded colors in the map CSS outside :root.
        # MapLibre's own control overrides keep their !important
        # literals, comments keep their documented values, and the
        # @media print block is a different medium (dark text on
        # white paper) so its #fff/#000 literals stay. The
        # #goto:focus ring (rgba .18) belongs to Task 5, not here.
        _style60 = _re.search(r"<style>([\s\S]*?)</style>", _map)
        _css60 = _style60.group(1) if _style60 else ""
        _css60 = _css60.split("@media print")[0]
        _css60 = _re.sub(r":root\s*\{[^}]*\}", "", _css60)
        _css60 = _re.sub(r"/\*[\s\S]*?\*/", "", _css60)
        _css60 = _re.sub(r"\.maplibregl-ctrl[^{]*\{[^}]*\}", "", _css60)
        _bad60b = ["#C1CADC", "#EDF0F7", "#171E2B", "#2C384A",
                   "#4A5FC1", "#E53935", "#111726", "#555",
                   "rgba(13,17,23,", "rgba(13, 17, 23,",
                   "rgba(255,255,255,.12)", "rgba(255,255,255,.06)",
                   "rgba(255,255,255,.05)"]
        _found60b = [b for b in _bad60b if b in _css60]
        check("map CSS uses tokens, not hardcoded colors (outside :root, MapLibre controls, print)",
              not _found60b,
              f"hardcoded colors remain: {_found60b}")
        # 60c. One radius scale (6/8/12). The .nav-menu keeps
        # its 7px radius (pinned by item 43's §59 check).
        _navmenu60 = _re.search(r"\.nav-menu\s*\{([^}]*)\}", _htext)
        _htext60c = _re.sub(r"\.nav-menu\s*\{[^}]*\}", "", _htext)
        check("ui radius uses one scale (no off-scale 7/9/10/2px outside .nav-menu)",
              "border-radius: 7px" not in _htext60c
              and "border-radius: 9px" not in _htext60c
              and "border-radius: 10px" not in _htext60c
              and "border-radius: 2px" not in _htext60c,
              "an off-scale radius remains in ui.html")
        check("nav-menu keeps its 7px radius (item 43, not clobbered)",
              _navmenu60 is not None
              and "border-radius: 7px" in _navmenu60.group(1),
              "nav-menu radius changed")
        check("map toolbar radius is on the scale (no 11px)",
              "border-radius: 11px" not in _map,
              "toolbar still has the 11px radius")
        _root60u = _re.search(r":root\s*\{([^}]*)\}", _htext)
        check("both pages define the radius tokens and use them",
              _root60u is not None
              and "--radius-sm:" in _root60u.group(1)
              and "--radius-md:" in _root60u.group(1)
              and "--radius-lg:" in _root60u.group(1)
              and "var(--radius-md)" in _htext
              and "var(--radius-sm)" in _htext
              and "var(--radius-lg)" in _htext
              and "var(--radius-sm)" in _map
              and "var(--radius-md)" in _map
              and "var(--radius-lg)" in _map,
              "radius tokens missing or unused")
        # 60e. Visible keyboard focus on the map page (matches
        # ui.html's global :focus-visible). The #goto base rule
        # keeps its outline: none — its :focus ring replaces it.
        _focus60 = _re.findall(r":focus[^{]*\{([^}]*)\}", _map)
        check("map focus rules show a ring, never outline: none",
              bool(_focus60)
              and all("outline: none" not in b for b in _focus60),
              "a :focus rule still hides the outline")
        check("map has the global :focus-visible ring (same as ui.html)",
              ":focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }" in _map,
              "no global :focus-visible rule in map.html")
        _goto60 = _re.search(r"#goto:focus\s*\{([^}]*)\}", _map)
        check("goto focus ring uses the accent tint token",
              _goto60 is not None
              and "var(--accent-tint)" in _goto60.group(1)
              and "rgba(170,184,237,.18)" not in _goto60.group(1),
              "goto focus ring still hardcoded")
        # 60g. Shared panel controls (item 44): one grouped rule
        # for the slide-out panel buttons/inputs, and 44px touch
        # targets on touch-primary devices. (The toolbar group
        # lands after item 43 finishes — it owns #toolbar.)
        _panel60 = _re.search(
            r"#directions select, #directions input\[type=\"text\"\],\s*"
            r"#directions \.dir-actions button,\s*"
            r"\.draw-io button, \.draw-import-label,\s*"
            r"#draw-form input\[type=\"text\"\], #draw-form select, #draw-form textarea\s*\{([^}]*)\}",
            _map)
        check("panel controls share one grouped rule",
              _panel60 is not None
              and "background: var(--panel)" in _panel60.group(1)
              and "border-radius: var(--radius-sm)" in _panel60.group(1)
              and "font: 12px var(--mono)" in _panel60.group(1),
              "no grouped panel-control rule")
        _tbar60 = _re.search(
            r"#toolbar a, #toolbar button, #map-look, #trex-layer\s*\{([^}]*)\}",
            _map)
        check("toolbar controls share one grouped rule",
              _tbar60 is not None
              and "background: var(--panel2)" in _tbar60.group(1)
              and "border-radius: var(--radius-sm)" in _tbar60.group(1)
              and "font: 600 13px/1 var(--sans)" in _tbar60.group(1),
              "no grouped toolbar-control rule")
        check("panel controls keep their own padding (not flattened)",
              "padding: 6px 8px" in _map and "padding: 6px 10px" in _map,
              "panel paddings flattened")
        check("map has a coarse-pointer 44px touch rule",
              _re.search(r"@media\s*\(pointer:\s*coarse\)\s*\{[\s\S]*?min-height:\s*44px", _map) is not None,
              "no coarse-pointer rule in map.html")
        # 60f. Shadows (item 44): one menu shadow and one modal
        # shadow, as tokens, used by the nav menu, the modal and
        # the map slide-out. (The ui.html half lands after item 43
        # finishes — it owns the header/nav.)
        _root60m = _re.search(r":root\s*\{([^}]*)\}", _map)
        check("map defines the shadow tokens and the slide-out uses the menu shadow",
              _root60m is not None
              and "--shadow-menu:" in _root60m.group(1)
              and "--shadow-modal:" in _root60m.group(1)
              and _re.search(r"#side-panel\s*\{[^}]*box-shadow:\s*var\(--shadow-menu\)", _map) is not None,
              "map shadow tokens or slide-out shadow missing")
        check("ui defines the shadow tokens and the nav menu + modal use them",
              _root60u is not None
              and "--shadow-menu:" in _root60u.group(1)
              and "--shadow-modal:" in _root60u.group(1)
              and "var(--shadow-menu)" in _htext
              and "var(--shadow-modal)" in _htext,
              "ui shadow tokens or nav/modal shadow missing")
        check("no literal shadow values in any box-shadow declaration",
              not _re.search(r"box-shadow:\s*0 (20px 60px|8px 24px)", _htext)
              and not _re.search(r"box-shadow:\s*0 (20px 60px|8px 24px)", _map),
              "a literal shadow value remains in a box-shadow")
        # 60d. Type scale (item 44): one scale, 11/12/13/14/16/18/
        # 22/26px, as tokens; no off-scale sizes in either page.
        # Hierarchy checked: the library h2 (24px) stays above the
        # tile h2 (17px) after migration (22 vs 18), and the h3s
        # (15px) stay below the tile h2 (16 vs 18).
        check("ui defines the text tokens",
              _root60u is not None
              and "--text-xs:" in _root60u.group(1)
              and "--text-sm:" in _root60u.group(1)
              and "--text-md:" in _root60u.group(1)
              and "--text-base:" in _root60u.group(1)
              and "--text-lg:" in _root60u.group(1)
              and "--text-xl:" in _root60u.group(1)
              and "--text-2xl:" in _root60u.group(1)
              and "--text-3xl:" in _root60u.group(1),
              "text tokens missing from ui.html :root")
        check("ui has no off-scale font sizes (10/15/17/19/21/24/25/28px)",
              not _re.search(r"font-size:\s*(10|15|17|19|21|24|25|28)px", _htext)
              and not _re.search(r"font:\s*(?:600\s+)?(10|15|17|19|21|24|25|28)px", _htext),
              "an off-scale font size remains in ui.html")
        check("map has no off-scale font sizes",
              not _re.search(r"font-size:\s*(10|15|17|19|21|24|25|28)px", _map)
              and not _re.search(r"font:\s*(?:600\s+)?(10|15|17|19|21|24|25|28)px", _map),
              "an off-scale font size remains in map.html")
        # 60h. Empty states (item 44): one shared .empty-state
        # class per page. The map's five panel status rules stop
        # repeating the same three declarations, and ui.html's
        # .empty is renamed to .empty-state. (The settings/radio
        # summaries and the readiness rows keep their own classes
        # — they are already styled for their context. The map
        # status line keeps its own rule for the same reason.)
        check("map defines .empty-state and the five panel status lines use it",
              ".empty-state {" in _map
              and 'id="rep-empty" class="empty-state"' in _map
              and 'id="aircraft-status" class="empty-state"' in _map
              and 'id="aircraft-empty" class="empty-state"' in _map
              and 'id="drones-status" class="empty-state"' in _map
              and 'id="drones-empty" class="empty-state"' in _map,
              "map .empty-state missing or not applied")
        check("map panel status rules no longer repeat the shared declarations",
              not _re.search(r"#(rep-empty|aircraft-status|aircraft-empty|drones-status|drones-empty)\s*\{[^}]*font-size:", _map),
              "a panel status rule still sets its own font-size")
        check("ui defines .empty-state (renamed from .empty) and uses it",
              ".empty-state {" in _htext
              and 'empty-state">Bookmark' in _htext
              and 'empty-state">No saved locations' in _htext
              and ".empty {" not in _htext,
              "ui .empty-state missing or .empty not renamed")
        check("empty-state values follow each page's type system (corrected spec)",
              _re.search(r"\.empty-state\s*\{[^}]*font-size:\s*var\(--text-sm\)[^}]*line-height:\s*1\.5", _map) is not None
              and _re.search(r"\.empty-state\s*\{[^}]*font-size:\s*var\(--text-md\)[^}]*line-height:\s*1\.6", _htext) is not None,
              "empty-state values do not match the per-page spec")

        server.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    print()
    if FAILURES:
        print(f"{len(FAILURES)} FAILURES: {FAILURES}")
        return 1
    print("All smoke checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
