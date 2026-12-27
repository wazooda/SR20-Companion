"""Airspace for the PilotEdge spot check (docs/plans/pilotedge_filing.md 5.2, probe P2).

Source: FAA Aeronautical Information Services open data (adds-faa.opendata.arcgis.com), public ArcGIS feature
services, no key. Read 2026-11-22:

  Class_Airspace        CLASS B / C / D (also E, Canadian and Mexican zones). LOWER_VAL / LOWER_UOM / LOWER_CODE and
                        UPPER_*: code SFC = above the surface (0 SFC = the surface, "300 FT SFC" = 300 ft AGL), MSL,
                        STD with UOM FL = a flight level; -9998 or UNLTD = no limit. UPPER_DESC TI / TNI (to and
                        including / not including). One ring per feature, never a hole: a shelf is its own feature
                        (LOS ANGELES CLASS B has 14, SECTOR "AREA A".."AREA N"), shelves overlap.
  Special_Use_Airspace  TYPE_CODE R, P, MOA, W, A. Values are strings. EXCLUSION 1 rows carry "EXCLUDES ..." in
                        REMARKS and the limits already describe what is left.
  Boundary_Airspace     LOCAL_TYPE ARTCC_L (ZLA, ZOA, ZSE, ZLC, ZDV, ZAB...), SFRA, SPEC_AT_RULES, TRSA.
                        The Los Angeles Special Flight Rules Area is not in it: it lies inside the lateral limits of
                        LOS ANGELES CLASS B AREA A (surface to 10,000), which this check keeps clear of anyway.

EXCLUSION = 1 on a class feature (4 SAN DIEGO CLASS B rows) is treated as an ordinary volume: the check can then only
be too careful, never too lax. The services give no chart-cycle date, only the time of the last edit; that and the
time of the download are kept, and the download time decides "too old".

The western extract at full detail is 34 MB (914,000 points); asked for with maxAllowableOffset 0.0005 deg (about
55 m, far inside the 1 NM margin) it is small. Everything here is plain Python: no network at check time.
"""
import json
import math
import os
import time
import urllib.parse
import urllib.request

URL = "https://services6.arcgis.com/ssFJjBXIUyZDrSYZ/arcgis/rest/services/%s/FeatureServer/0"
BOX = (-130.0, 28.0, -98.0, 50.0)            # the six centers PilotEdge covers, with room
LAYERS = (("Class_Airspace", "CLASS IN ('B','C','D')"),
          ("Special_Use_Airspace", "TYPE_CODE IN ('R','P')"),
          ("Boundary_Airspace", "LOCAL_TYPE IN ('ARTCC_L','SFRA','SPEC_AT_RULES')"))
CYCLE_S = 56 * 86400                         # fetch again after one chart cycle
STALE_S = 2 * CYCLE_S                        # older than two cycles: not used
FILE = "airspace.json"
VERSION = 1
MARGIN_NM, MARGIN_FT = 1.0, 500.0            # the plan's own buffer on top of the legal boundary
COVERAGE = {"zla": ("ZLA",), "west": ("ZLA", "ZOA", "ZSE", "ZLC", "ZDV", "ZAB")}
CONTROLLED = ("B", "C", "D")
AVOID = ("R", "P", "S")                      # restricted, prohibited, special flight / air traffic rules


def _limit(val, uom, code, upper):
    """A floor or ceiling as (feet, "MSL" | "AGL"), or None for no limit (surface below, unlimited above)."""
    try:
        v = float(val)
    except (TypeError, ValueError):
        v = None
    code = (code or "").strip().upper()
    uom = (uom or "").strip().upper()
    if code == "UNLTD" or v is None or v <= -9000:
        return None
    if uom == "FL" or code == "STD":
        return [v * 100.0 if v < 1000 else v, "MSL"]
    if code == "SFC":
        if v == 0 and not upper:
            return None
        return [v, "AGL"]
    return [v, "MSL"]


def feature(layer, attrs, rings):
    """One service row as the compact record kept on disk, or None when it is not one of the kinds used."""
    a = attrs
    if layer == "Class_Airspace":
        kind = a.get("CLASS")
        if kind not in CONTROLLED:
            return None
        name = (a.get("NAME") or "").strip()
        sector = (a.get("SECTOR") or "").strip()
        if sector:
            name += " " + sector
    elif layer == "Special_Use_Airspace":
        kind = a.get("TYPE_CODE")
        if kind not in ("R", "P"):
            return None
        name = (a.get("NAME") or "").strip()
    else:
        lt = a.get("LOCAL_TYPE")
        if lt == "ARTCC_L":
            kind, name = "Z", (a.get("IDENT") or "").strip()
        elif lt in ("SFRA", "SPEC_AT_RULES"):
            kind, name = "S", (a.get("NAME") or "").strip()
        else:
            return None
    rings = [[[round(p[0], 5), round(p[1], 5)] for p in r] for r in rings if len(r) >= 3]
    if not rings or not name:
        return None
    xs = [p[0] for r in rings for p in r]
    ys = [p[1] for r in rings for p in r]
    lo = None if kind == "Z" else _limit(a.get("LOWER_VAL"), a.get("LOWER_UOM"), a.get("LOWER_CODE"), False)
    hi = None if kind == "Z" else _limit(a.get("UPPER_VAL"), a.get("UPPER_UOM"), a.get("UPPER_CODE"), True)
    return {"k": kind, "n": name, "lo": lo, "hi": hi, "box": [min(xs), min(ys), max(xs), max(ys)], "r": rings}


def _get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "SR20Companion"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch(get=_get, clock=time.time, box=BOX):
    """Download the extract. -> the data dict; raises on any failure or an implausible answer (nothing is kept then)."""
    feats, edited = [], {}
    for layer, where in LAYERS:
        base = URL % layer
        info = get(base + "?f=json")
        edited[layer] = int(((info.get("editingInfo") or {}).get("dataLastEditDate") or 0) / 1000)
        off = 0
        while True:
            q = {"where": where, "outFields": "*", "returnGeometry": "true", "f": "json", "outSR": 4326,
                 "geometry": ",".join(str(v) for v in box), "geometryType": "esriGeometryEnvelope", "inSR": 4326,
                 "spatialRel": "esriSpatialRelIntersects", "maxAllowableOffset": 0.0005, "geometryPrecision": 5,
                 "orderByFields": "OBJECTID", "resultOffset": off, "resultRecordCount": 1000}
            d = get(base + "/query?" + urllib.parse.urlencode(q))
            if "error" in d or "features" not in d:
                raise ValueError(f"{layer}: {str(d.get('error'))[:120]}")
            for row in d["features"]:
                f = feature(layer, row.get("attributes") or {}, (row.get("geometry") or {}).get("rings") or [])
                if f:
                    feats.append(f)
            off += len(d["features"])
            if not d.get("exceededTransferLimit") or not d["features"]:
                break
    kinds = {k: sum(1 for f in feats if f["k"] == k) for k in "BCDRPSZ"}
    names = {f["n"] for f in feats if f["k"] == "Z"}
    if kinds["B"] < 20 or kinds["C"] < 20 or kinds["D"] < 50 or kinds["R"] < 50 or not set(COVERAGE["west"]) <= names:
        raise ValueError(f"implausible extract: {kinds} {sorted(names)}")
    return {"version": VERSION, "fetched": int(clock()), "edited": edited, "box": list(box), "features": feats}


def save(folder, data):
    os.makedirs(folder, exist_ok=True)
    tmp = os.path.join(folder, FILE + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, separators=(",", ":"))
    os.replace(tmp, os.path.join(folder, FILE))


def load(folder):
    """-> Airspace or None (no file, unreadable, another version)."""
    try:
        with open(os.path.join(folder, FILE), encoding="utf-8") as f:
            d = json.load(f)
        if d.get("version") != VERSION or not d.get("features"):
            return None
        return Airspace(d)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def describe(f):
    """'SANTA ANA CLASS C (2,500 to 5,400 ft)' for the read-out."""
    def one(v, surface):
        if v is None:
            return surface
        return f"{int(v[0]):,} ft" + (" AGL" if v[1] == "AGL" else "")
    return f"{f['n']} ({one(f['lo'], 'surface')} to {one(f['hi'], 'unlimited')})"


def _near(ring, lon, lat, k, margin):
    """Is (lon, lat) inside the ring or within margin NM of its edge? Flat earth around the point, NM."""
    inside = False
    best = margin * margin
    close = False
    n = len(ring)
    x1, y1 = (ring[-1][0] - lon) * 60.0 * k, (ring[-1][1] - lat) * 60.0
    for i in range(n):
        x2, y2 = (ring[i][0] - lon) * 60.0 * k, (ring[i][1] - lat) * 60.0
        if (y1 > 0) != (y2 > 0) and (x1 + (0 - y1) * (x2 - x1) / (y2 - y1)) > 0:
            inside = not inside
        dx, dy = x2 - x1, y2 - y1
        L = dx * dx + dy * dy
        t = 0.0 if L == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / L))
        px, py = x1 + t * dx, y1 + t * dy
        if px * px + py * py <= best:
            close = True
        x1, y1 = x2, y2
    return inside, close


class Airspace:
    def __init__(self, data):
        self.data = data
        self.fetched = data.get("fetched", 0)
        self.features = data["features"]

    def age_s(self, now=None):
        return (time.time() if now is None else now) - self.fetched

    def usable(self, now=None):
        return self.age_s(now) <= STALE_S

    def due(self, now=None):
        return self.age_s(now) > CYCLE_S

    def date(self):
        return time.strftime("%Y-%m-%d", time.localtime(self.fetched))

    def _at(self, lat, lon, kinds, margin):
        k = max(math.cos(math.radians(lat)), 0.05)
        mlat = margin / 60.0
        mlon = mlat / k
        for f in self.features:
            if f["k"] not in kinds:
                continue
            b = f["box"]
            if lon < b[0] - mlon or lon > b[2] + mlon or lat < b[1] - mlat or lat > b[3] + mlat:
                continue
            for ring in f["r"]:
                inside, close = _near(ring, lon, lat, k, margin)
                if inside or (margin > 0 and close):
                    yield f
                    break

    def hits(self, lat, lon, alt_ft, ground_ft, kinds, margin_nm=MARGIN_NM, margin_ft=MARGIN_FT):
        """Volumes of these kinds the point is in or within the margins of. An AGL limit with the ground unknown is
        taken the careful way (floor = the surface, ceiling = none)."""
        out = []
        for f in self._at(lat, lon, kinds, margin_nm):
            lo, hi = f["lo"], f["hi"]
            lo_ft = -1e9 if lo is None else lo[0] if lo[1] == "MSL" else (-1e9 if ground_ft is None else ground_ft + lo[0])
            hi_ft = 1e9 if hi is None else hi[0] if hi[1] == "MSL" else (1e9 if ground_ft is None else ground_ft + hi[0])
            if lo_ft - margin_ft < alt_ft < hi_ft + margin_ft:
                out.append(f)
        return out

    def centers(self, lat, lon):
        """ARTCC idents whose low boundary contains the point."""
        return sorted({f["n"] for f in self._at(lat, lon, ("Z",), 0.0)})

    def covered(self, lat, lon, coverage):
        want = COVERAGE.get(coverage, COVERAGE["zla"])
        return any(c in want for c in self.centers(lat, lon))


def refresh(folder, log=print, get=_get, clock=time.time):
    """Fetch and swap in a new extract. -> Airspace or None; the old file stays on any failure."""
    try:
        t0 = time.time()
        data = fetch(get=get, clock=clock)
        save(folder, data)
        log(f"airspace: {len(data['features'])} features fetched in {time.time() - t0:.0f} s")
        return Airspace(data)
    except Exception as e:      # the network, the service, the disk: all end the same way, the old data stays
        log(f"airspace: fetch failed ({type(e).__name__}: {str(e)[:120]})")
        return None


if __name__ == "__main__":
    import sys
    here = sys.argv[1] if len(sys.argv) > 1 else os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
    a = refresh(here)
    if a:
        print(os.path.getsize(os.path.join(here, FILE)), "bytes;", {k: sum(1 for f in a.features if f["k"] == k) for k in "BCDRPSZ"})
