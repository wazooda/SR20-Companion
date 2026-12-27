"""Would PilotEdge and the VFR rules accept an aircraft appearing at this spot? (docs/plans/pilotedge_filing.md 5.2)

check()  one spot against the rules, as a report of rule lines. Read-only: it moves nothing.
search() the automatic move: the first spot, then other altitudes, farther out, other bearings; first hit wins.

Rules (each a line in the report; ok True / False / None = could not be checked):
  airspace  outside Class B, C and D with the margins of airspace.py, at the spot and for 5 NM ahead
  special   outside restricted and prohibited areas and special flight rules areas (MOAs allowed; TFRs are not
            checked: PilotEdge does not simulate them)
  coverage  inside the subscribed PilotEdge centers
  ceiling   below 10,000 ft MSL (the feature only uses the Class E weather numbers that hold below it, 14 CFR 91.155)
  altitude  14 CFR 91.159: more than 3,000 ft above the surface, odd thousands + 500 on a magnetic course of 0-179,
            even thousands + 500 on 180-359
  weather   14 CFR 91.155 below 10,000 ft: 3 SM, 500 ft below, 1,000 ft above a cloud layer. Only a layer the
            mod made itself can be verified; otherwise the line says so and is not a failure.
"""
import math
import time

import airspace as A

AHEAD_NM, AHEAD_STEP_NM = 5.0, 0.5
VFR_AGL_FT = 3000.0
TOP_FT = 10000.0
ALT_TOL_FT = 100.0                      # how close to a cruising altitude counts as on it
EITHER_DEG = 10.0                       # within this of 180 / 360 either side is accepted
ABOVE_FT, BELOW_FT, VIS_SM = 1000.0, 500.0, 3.0
STEP_NM, MAX_NM = 2.0, 30.0
BEARINGS = (0, 10, -10, 20, -20, 30, -30)
MAX_TRIES, MAX_S = 40, 5.0
COMPASS = ("north", "northeast", "east", "southeast", "south", "southwest", "west", "northwest")


def dest(lat, lon, brg, nm):
    """The point nm from (lat, lon) on true bearing brg (great circle)."""
    d = nm / 3440.065
    b = math.radians(brg)
    la1, lo1 = math.radians(lat), math.radians(lon)
    la2 = math.asin(math.sin(la1) * math.cos(d) + math.cos(la1) * math.sin(d) * math.cos(b))
    lo2 = lo1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(la1), math.cos(d) - math.sin(la1) * math.sin(la2))
    return math.degrees(la2), (math.degrees(lo2) + 540.0) % 360.0 - 180.0


def bearing(lat1, lon1, lat2, lon2):
    la1, la2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    return math.degrees(math.atan2(math.sin(dl) * math.cos(la2),
                                   math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl))) % 360.0


def course(hdg, tas, wind_from, wind_kt):
    """Track over the ground for a heading, true airspeed and wind (all in the same north)."""
    h, w = math.radians(hdg), math.radians(wind_from)
    e = tas * math.sin(h) - wind_kt * math.sin(w)
    n = tas * math.cos(h) - wind_kt * math.cos(w)
    return math.degrees(math.atan2(e, n)) % 360.0


def side(course_mag):
    """'odd', 'even' or 'either' (unknown course, or within 10 deg of the dividing line)."""
    if course_mag is None:
        return "either"
    c = course_mag % 360.0
    if min(c, 360.0 - c) <= EITHER_DEG or abs(c - 180.0) <= EITHER_DEG:
        return "either"
    return "odd" if c < 180.0 else "even"


def cruising(lo_ft, hi_ft, which):
    """The VFR cruising altitudes in [lo, hi] for a side."""
    out = []
    a = 1500
    while a <= hi_ft:
        odd = (a // 1000) % 2 == 1
        if a >= lo_ft and (which == "either" or (which == "odd") == odd):
            out.append(a)
        a += 1000
    return out


def on_cruising(alt_ft, which):
    near = [a for a in cruising(alt_ft - ALT_TOL_FT, alt_ft + ALT_TOL_FT, which)]
    return bool(near)


def _ft(v):
    return f"{int(round(v)):,} ft"


def check(air, lat, lon, alt_ft, hdg, ground_ft=None, coverage="zla", course_mag=None, magvar=None, wind=None, tas=145.0,
          layer=None, in_cloud=None, vis_sm=None, now=None):
    """One spot. hdg true. course_mag: the magnetic course when the caller knows it; else it is made from hdg, magvar
    (east positive) and wind (from, true; kt). layer: {"base_agl", "top_agl"} when the mod made the weather.
    -> {"ok": True | False | None, "rules": [{"id", "ok", "text", "why"}], "line"}; why = the short reason, for the
    "moved" sentence."""
    rules = []

    def rule(rid, ok, text, why=""):
        rules.append({"id": rid, "ok": ok, "text": text, "why": why})

    if air is None or not air.usable(now):
        rule("airspace", None, "Airspace data missing: open the Companion once with an internet connection."
             if air is None else f"Airspace data too old ({air.date()}): open the Companion once with an internet connection.")
        return {"ok": None, "rules": rules, "line": rules[0]["text"]}

    # 1, 2: the spot and the first miles ahead
    for rid, kinds, good in (("airspace", A.CONTROLLED, "Outside Class B, C and D, here and for 5 NM ahead."),
                             ("special", A.AVOID, "Outside restricted, prohibited and special rules areas.")):
        here = air.hits(lat, lon, alt_ft, ground_ft, kinds)
        if here:
            rule(rid, False, "Inside or too close to " + A.describe(here[0]) + ".", "inside " + here[0]["n"])
            continue
        ahead = None
        d = AHEAD_STEP_NM
        while d <= AHEAD_NM + 1e-6 and not ahead:
            la, lo = dest(lat, lon, hdg, d)
            h = air.hits(la, lo, alt_ft, ground_ft, kinds)
            if h:
                ahead = (d, h[0])
            d += AHEAD_STEP_NM
        if ahead:
            rule(rid, False, f"{ahead[0]:.0f} NM ahead on this heading is {A.describe(ahead[1])}."
                 if ahead[0] >= 1 else f"Just ahead on this heading is {A.describe(ahead[1])}.", "heading into " + ahead[1]["n"])
        else:
            rule(rid, True, good)

    # 3
    centers = air.centers(lat, lon)
    want = A.COVERAGE.get(coverage, A.COVERAGE["zla"])
    if any(c in want for c in centers):
        rule("coverage", True, "Inside PilotEdge coverage (" + next(c for c in centers if c in want) + ").")
    else:
        rule("coverage", False, "Outside your PilotEdge coverage" + (" (" + centers[0] + ")." if centers else "."), "outside PilotEdge coverage")

    # 5 (the table's limit)
    if alt_ft >= TOP_FT:
        rule("ceiling", False, f"{_ft(alt_ft)} is not below 10,000 ft.", "at or above 10,000 ft")
    else:
        rule("ceiling", True, "Below 10,000 ft.")

    # 4
    if course_mag is None and magvar is not None:
        true_course = course(hdg, tas, wind[0], wind[1]) if wind else None
        course_mag = None if true_course is None else (true_course - magvar) % 360.0
    which = side(course_mag)
    words = {"odd": "odd thousands + 500", "even": "even thousands + 500", "either": "a thousand + 500"}[which]
    if ground_ft is None and alt_ft > VFR_AGL_FT:
        rule("altitude", None, "Ground elevation not known yet: the cruising altitude rule is not checked.")
    elif ground_ft is not None and alt_ft - ground_ft <= VFR_AGL_FT or ground_ft is None:
        rule("altitude", True, "Within 3,000 ft of the ground: any altitude.")
    elif on_cruising(alt_ft, which):
        rule("altitude", True, f"{_ft(alt_ft)} is a VFR cruising altitude" + (f" for course {course_mag:03.0f}." if which != "either" else "."))
    else:
        crs = f" on course {course_mag:03.0f}" if course_mag is not None else ""
        rule("altitude", False, f"{_ft(alt_ft)} is not a VFR cruising altitude{crs}: it takes {words}.", f"{_ft(alt_ft)} is not a VFR cruising altitude there")

    # 5 (weather)
    if in_cloud:
        rule("weather", False, "In cloud here.", "in cloud")
    elif vis_sm is not None and vis_sm < VIS_SM:
        rule("weather", False, f"Visibility {vis_sm:.0f} SM: under 3 SM.", "under 3 SM visibility")
    elif layer and ground_ft is not None:
        base, top = ground_ft + layer["base_agl"], ground_ft + layer["top_agl"]
        if alt_ft >= top + ABOVE_FT:
            rule("weather", True, f"VFR above the layer (tops {_ft(top)}).")
        elif alt_ft <= base - BELOW_FT:
            rule("weather", True, f"VFR below the layer (bases {_ft(base)}).")
        else:
            rule("weather", False, f"Too close to the cloud layer ({_ft(base)} to {_ft(top)}).", "too close to the cloud layer")
    elif layer:
        rule("weather", None, "Ground elevation not known yet: the cloud layer is not checked.")
    else:
        rule("weather", None, "Cloud clearance not verified: look outside.")

    hard = [r for r in rules if r["id"] != "weather" or r["ok"] is False]
    ok = False if any(r["ok"] is False for r in hard) else None if any(r["ok"] is None for r in hard) else True
    bad = next((r for r in rules if r["ok"] is False), None) or next((r for r in hard if r["ok"] is None), None)
    line = bad["text"] if bad else f"{_ft(alt_ft)}, outside B/C/D."
    return {"ok": ok, "rules": rules, "line": line, "verified_vfr": ok is True and rules[-1]["ok"] is True}


def where(dist_nm, brg_from_fix, fix):
    """'12 NM northwest of SLI'."""
    return f"{dist_nm:.0f} NM {COMPASS[int((brg_from_fix % 360.0 + 22.5) // 45) % 8]} of {fix}"


def search(evaluate, fix_lat, fix_lon, brg, dist_nm, alt_ft, lo_ft, hi_ft, fix="the fix", clock=time.monotonic, stop=None,
           max_nm=MAX_NM):
    """The automatic move. evaluate(lat, lon, alt_ft, hdg_true) -> a check() report; brg = true bearing from the fix
    to the spot; the aircraft heads for the fix. Order: the spot as asked; (a) another cruising altitude there;
    (b) farther out in 2 NM steps to 30 NM; (c) the bearing +-10, 20, 30 with (b) again. At every place the asked
    altitude comes first and other altitudes only when nothing but the altitude or the cloud layer refused it.
    -> {"found", "lat", "lon", "alt", "brg", "dist", "hdg", "report", "first", "moved", "tried", "why"}."""
    t0 = clock()
    tried = 0
    first = None
    dists = [dist_nm]
    d = dist_nm + STEP_NM
    while d <= max_nm + 1e-6:
        dists.append(d)
        d += STEP_NM
    for off in BEARINGS:
        for d in dists:
            b = (brg + off) % 360.0
            la, lo = dest(fix_lat, fix_lon, b, d)
            hdg = bearing(la, lo, fix_lat, fix_lon)
            alts = [alt_ft]
            i = 0
            while i < len(alts):
                if tried >= MAX_TRIES or clock() - t0 > MAX_S or (stop and stop()):
                    return {"found": False, "first": first, "tried": tried, "why": f"No legal VFR spot near {fix}: pick another fix."}
                rep = evaluate(la, lo, alts[i], hdg)
                tried += 1
                if first is None:
                    first = rep
                if rep["ok"] is None:       # no data: nothing to search with
                    return {"found": False, "first": first, "tried": tried, "why": rep["line"]}
                if rep["ok"]:
                    moved = []
                    if off:
                        moved.append("to " + where(d, b, fix))
                    elif d != dist_nm:
                        moved.append(f"{d - dist_nm:.0f} NM out")
                    if alts[i] != alt_ft:
                        moved.append(f"to {_ft(alts[i])}")
                    why = next((r["why"] for r in first["rules"] if r["ok"] is False), "")
                    text = ""
                    if moved:
                        text = "Moved " + ", ".join(moved) + ": " + (why if why.startswith(_ft(alt_ft)) else "the first spot was " + why) + "."
                    return {"found": True, "lat": la, "lon": lo, "alt": alts[i], "brg": b, "dist": d, "hdg": hdg, "report": rep,
                            "first": first, "moved": text, "tried": tried, "why": ""}
                bad = [r["id"] for r in rep["rules"] if r["ok"] is False]
                if i == 0 and bad and set(bad) <= {"altitude", "weather", "ceiling"}:
                    near = sorted(cruising(lo_ft, min(hi_ft, TOP_FT - 1), "either"), key=lambda a: (abs(a - alt_ft), a))
                    alts += [a for a in near if a != alt_ft][:4]
                i += 1
    return {"found": False, "first": first, "tried": tried, "why": f"No legal VFR spot near {fix}: pick another fix."}
