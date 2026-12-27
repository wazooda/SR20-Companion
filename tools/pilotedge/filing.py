"""Filing a flight plan with PilotEdge: the core shared by the iPad page and the Instructor Station
(docs/plans/pilotedge_filing.md sections 3.1, 3.2, 3.4).

    strip      the fields of one filing: validate(), remarks()
    Ops        the persisted operation record: pending > submitting > filed / rejected / unknown (no double filing)
    Filer      one owner of the browser profile: one filing at a time, one submit per operation, never a retry
    browser.Session (browser.py) is the real page; tests pass a fake with the same four methods.

The pilot signs in once in the profile's own window; no password, cookie or token is read, kept or logged here.
"""
import json
import os
import re
import threading
import time
import uuid

ORIGIN = "https://www.pilotedge.net"
FILE_PATH = "/pilot_tools/file"
FILE_URL = ORIGIN + FILE_PATH
FILED_TEXT = "Flight plan filed successfully"      # probe P3, 2026-11-22
PLAN_LIFE_S = 2 * 3600                             # PilotEdge keeps a filed plan 2 hours
KEEP_S = PLAN_LIFE_S + 1800                        # we keep the strip a little longer, for "File again"
REMARKS_MAX = 120
KTAS_DEFAULT = 145                                 # POH section 5 p.5-32: 2500 RPM, about 70 %, 6,000-8,000 ft, ISA

# field name on the form -> (type, options that must exist)
FORM = {
    "type": ("select-one", ("VFR", "IFR")),
    "aircraft_identification": ("text", None), "aircraft_type": ("text", None),
    "aircraft_equipment": ("select-one", ("G",)), "number_of_aircraft": ("select-one", ("1",)),
    "airspeed": ("text", None), "departing_airport": ("text", None), "arriving_airport": ("text", None),
    "altitude": ("text", None), "alternate_airport": ("text", None), "route": ("text", None),
    "remarks": ("text", None), "custom_weather": ("checkbox", None),
}

# ---------------------------------------------------------------- the strip

_AIRPORT = re.compile(r"^[A-Z0-9]{3,5}$")
_CALLSIGN = re.compile(r"^[A-Z0-9]{2,12}$")
_ROUTE = re.compile(r"^[A-Z0-9 ./]*$")
_ASCII = re.compile(r"^[ -~]*$")


def _up(v):
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip().upper()


def validate(strip):
    """-> (clean strip, [problems]). The clean strip is what would be typed into the form; IFR only (a pilot-filed VFR
    plan is not shown to controllers, plan section 4)."""
    s, bad = strip or {}, []
    out = {"type": "IFR", "aircraft_type": "SR20", "aircraft_equipment": "G", "number_of_aircraft": "1"}
    out["aircraft_identification"] = cs = _up(s.get("callsign")).replace(" ", "").replace("-", "")
    if not _CALLSIGN.match(cs):
        bad.append("callsign: 2 to 12 letters and digits")
    equip = _up(s.get("equip") or "G")
    if equip not in "T U X D B A M N P Y C I V S G W Z L".split():
        bad.append("equipment code not on PilotEdge's list")
    out["aircraft_equipment"] = equip
    try:
        ktas = int(s.get("ktas") or KTAS_DEFAULT)
    except (TypeError, ValueError):
        ktas = 0
    if not 60 <= ktas <= 250:
        bad.append("speed: 60 to 250 KTAS")
    out["airspeed"] = str(ktas)
    for key, field, need in (("dep", "departing_airport", True), ("dest", "arriving_airport", True),
                             ("altn", "alternate_airport", False)):
        v = _up(s.get(key))
        if (need or v) and not _AIRPORT.match(v):
            bad.append(f"{key}: an airport identifier")
        out[field] = v
    try:
        alt = int(s.get("alt_ft") or 0)
    except (TypeError, ValueError):
        alt = 0
    if not (1000 <= alt <= 17500 and alt % 100 == 0):
        bad.append("altitude: 1,000 to 17,500 ft in hundreds")
    out["altitude"] = str(alt)
    out["route"] = route = _up(s.get("route"))
    if not _ROUTE.match(route) or len(route) > 400:
        bad.append("route: letters, digits and spaces")
    out["remarks"] = rem = _up(s.get("remarks"))
    if not _ASCII.match(rem) or len(rem) > 200:
        bad.append("remarks: plain text, 200 characters at most")
    out["custom_weather"] = bool(s.get("custom_wx"))
    return out, bad


_DIRS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def wx_line(wx):
    """'CUSTOM WX: WIND 250/12 ALTM 2992 OVC012 VIS 3' from {wdir, wspd, altm_inhg, base_ft_agl, vis_sm}; missing
    parts are left out."""
    if not wx:
        return ""
    parts = []
    if wx.get("wspd") is not None and wx.get("wdir") is not None:
        parts.append("WIND CALM" if wx["wspd"] < 1 else f"WIND {int(round(wx['wdir'])) % 360 or 360:03d}/{int(round(wx['wspd'])):02d}")
    if wx.get("altm_inhg"):
        parts.append(f"ALTM {int(round(wx['altm_inhg'] * 100)):04d}")
    if wx.get("base_ft_agl") is not None:
        parts.append(f"OVC{int(round(wx['base_ft_agl'] / 100)):03d}")
    if wx.get("vis_sm") is not None:
        parts.append(f"VIS {int(wx['vis_sm'])}")
    return "CUSTOM WX: " + " ".join(parts) if parts else "CUSTOM WX"


def remarks(kind, approaches=(), ending="", position=None, via="", wx=None, limit=REMARKS_MAX):
    """The remarks defaults of plan section 3.4.
    kind       'filed' | 'training' | 'popup'
    approaches ['ILS 20R'] or ['RNAV 26R KCNO', 'ILS 26R']
    ending     '' | 'FULL STOP' | 'MISSED THEN <next>'
    position   popup only: {dist_nm, brg_from_fix_true_or_mag, fix, alt_ft}
    via        popup only: the IAF / transition name
    wx         the custom weather (wx_line), when the mod made it
    Too long: the position goes first, then the ending."""
    apps = [_up(a) for a in approaches if _up(a)]

    def build(with_pos, with_end):
        if kind == "popup":
            t = "POP-UP IFR, APPROACH TRAINING."
            if with_pos and position:
                d = _DIRS[int((position["brg"] % 360 + 22.5) // 45) % 8]
                t += f" {int(round(position['dist_nm']))} {d} OF {_up(position['fix'])} AT {int(round(position['alt_ft']))}."
            if apps:
                t += " REQ " + ", THEN ".join(apps) + (f" VIA {_up(via)}" if via and len(apps) == 1 else "") + "."
        elif kind == "training":
            t = "PRACTICE APPROACHES" + (": " + ", THEN ".join(apps) if apps else "")
        else:
            t = "REQ " + apps[0] if apps else ""
        if with_end and ending:
            t = (t.rstrip(".") + ", " if t else "") + _up(ending)
            if kind == "popup":
                t += "."
        w = wx_line(wx)
        return (t + " " + w).strip() if w else t

    for with_pos, with_end in ((True, True), (False, True), (False, False)):
        t = build(with_pos, with_end)
        if len(t) <= limit:
            return t
    return t[:limit]


def default_callsign(atc_id, last_filed, fpl_tail):
    """the author 2026-11-22: the tail number typed in the sim, then the last one filed, then the .fpl's; else empty (asked)."""
    for v in (atc_id, last_filed, fpl_tail):
        c = _up(v).replace(" ", "").replace("-", "")
        if _CALLSIGN.match(c):
            return c
    return ""


# ---------------------------------------------------------------- the operation record

PENDING, SUBMITTING, FILED, REJECTED, UNKNOWN = "pending", "submitting", "filed", "rejected", "unknown"
LOGIN, CHANGED, OFFLINE, BUSY, INVALID = "login", "changed", "offline", "busy", "invalid"   # ended before any submit
MESSAGES = {
    LOGIN: "Sign in to PilotEdge on the PC: SR20 Companion > PilotEdge sign-in.",
    CHANGED: "PilotEdge's filing page is not as expected. Nothing was sent.",
    OFFLINE: "PilotEdge could not be reached. Nothing was sent.",
    BUSY: "Another filing or the sign-in window is open. Nothing was sent.",
    UNKNOWN: "PilotEdge may or may not have the plan. Check pilotedge.net before filing again.",
}


class Ops:
    """ops.json: every filing's id, state and strip. Written before the click (submitting), so a crash or a lost
    answer can never look like 'not sent'. One lock, temp file + os.replace."""

    def __init__(self, path, clock=time.time, log=print):
        self.path, self.clock, self.log, self.lock, self.d = path, clock, log, threading.RLock(), {}
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
            self.d = d if isinstance(d, dict) else {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log(f"pilotedge: {path} unreadable ({e}); starting empty")
        changed = False
        for op in self.d.values():                   # we died between the click and the answer
            if op.get("state") in (SUBMITTING, PENDING):
                op["state"], op["message"] = (UNKNOWN, MESSAGES[UNKNOWN]) if op["state"] == SUBMITTING else (OFFLINE, MESSAGES[OFFLINE])
                changed = True
        if changed:
            self._save()

    def _save(self):
        now = self.clock()
        self.d = {k: v for k, v in self.d.items() if now - v.get("time", 0) < KEEP_S}
        tmp = self.path + ".tmp"
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.d, fh, separators=(",", ":"))
            os.replace(tmp, self.path)
        except OSError as e:
            self.log(f"pilotedge: could not save the operation record ({e})")
            raise

    def new(self, strip, source):
        with self.lock:
            op = {"id": uuid.uuid4().hex[:12], "state": PENDING, "strip": strip, "source": source,
                  "time": self.clock(), "message": ""}
            self.d[op["id"]] = op
            self._save()
            return dict(op)

    def set(self, op_id, state, message=""):
        with self.lock:
            op = self.d[op_id]
            op["state"], op["message"] = state, message
            if state == FILED:
                op["filed"] = self.clock()
            self._save()
            self.log(f"pilotedge: {op_id} {state}")
            return dict(op)

    def get(self, op_id):
        with self.lock:
            op = self.d.get(op_id)
            return dict(op) if op else None

    def last_filed(self):
        """The newest filed operation still on file with PilotEdge, with the seconds it has left."""
        with self.lock:
            done = [o for o in self.d.values() if o.get("state") == FILED and self.clock() - o["filed"] < PLAN_LIFE_S]
            if not done:
                return None
            op = dict(max(done, key=lambda o: o["filed"]))
            op["left_s"] = int(PLAN_LIFE_S - (self.clock() - op["filed"]))
            return op

    def last_callsign(self):
        with self.lock:
            done = [o for o in self.d.values() if o.get("state") == FILED]
            return max(done, key=lambda o: o["filed"])["strip"]["aircraft_identification"] if done else ""


# ---------------------------------------------------------------- the filer

def form_problem(info):
    """info = what the page reports about itself (browser.RECOGNISE). '' when it is the file form we know."""
    if info.get("origin") != ORIGIN or info.get("action") != FILE_PATH or info.get("method") != "post":
        return "form address"
    for name, (typ, opts) in FORM.items():
        got = (info.get("fields") or {}).get(name)
        if not got:
            return f"field {name} missing"
        if got.get("type") != typ:
            return f"field {name} type"
        if opts and any(o not in (got.get("options") or ()) for o in opts):
            return f"field {name} options"
    if not info.get("submit") or not info.get("token"):
        return "submit button"
    return ""


class Filer:
    """One owner of the profile. file() blocks for the few seconds a filing takes; a second caller meanwhile gets
    'busy'. open_session() -> an object with recognise() -> info, fill(clean strip) -> what the form holds,
    submit(), result() -> {origin, path, form, notes: [...]} or None, close()."""

    def __init__(self, ops, open_session, signin_open=lambda: False, log=print):
        self.ops, self.open_session, self.signin_open, self.log = ops, open_session, signin_open, log
        self.lock = threading.Lock()

    def file(self, strip, source="panel", started=None):
        """started(op) is called once the operation exists (its id), before anything slow."""
        clean, bad = validate(strip)
        op = self.ops.new(clean, source)
        if started:
            started(op)
        if bad:
            return self.ops.set(op["id"], INVALID, "; ".join(bad))
        if self.signin_open() or not self.lock.acquire(blocking=False):
            return self.ops.set(op["id"], BUSY, MESSAGES[BUSY])
        sess = None
        try:
            try:
                sess = self.open_session()
                info = sess.recognise()
            except Exception as e:                       # nothing was sent
                self.log(f"pilotedge: {op['id']} no page ({type(e).__name__})")
                return self.ops.set(op["id"], OFFLINE, MESSAGES[OFFLINE])
            if info.get("kind") == "signin":
                return self.ops.set(op["id"], LOGIN, MESSAGES[LOGIN])
            if info.get("kind") != "form":
                return self.ops.set(op["id"], CHANGED, MESSAGES[CHANGED])
            why = form_problem(info)
            if why:
                self.log(f"pilotedge: {op['id']} form differs ({why})")
                return self.ops.set(op["id"], CHANGED, MESSAGES[CHANGED])
            try:
                back = sess.fill(clean)
            except Exception as e:
                self.log(f"pilotedge: {op['id']} fill failed ({type(e).__name__})")
                return self.ops.set(op["id"], CHANGED, MESSAGES[CHANGED])
            if any(back.get(k) != v for k, v in clean.items()):   # a select refused a value, a length limit cut one
                return self.ops.set(op["id"], CHANGED, MESSAGES[CHANGED])
            self.ops.set(op["id"], SUBMITTING)           # on disk before the click
            try:
                sess.submit()
                res = sess.result()
            except Exception as e:
                self.log(f"pilotedge: {op['id']} no answer ({type(e).__name__})")
                res = None
            if not res or res.get("origin") != ORIGIN:
                return self.ops.set(op["id"], UNKNOWN, MESSAGES[UNKNOWN])
            notes = [re.sub(r"\s+", " ", str(n)).strip()[:300] for n in (res.get("notes") or [])]
            hit = next((n for n in notes if FILED_TEXT.lower() in n.lower()), None)
            if hit:
                return self.ops.set(op["id"], FILED, hit)
            if res.get("form") and notes:                # the form came back with its complaints
                return self.ops.set(op["id"], REJECTED, " ".join(notes)[:400])
            return self.ops.set(op["id"], UNKNOWN, MESSAGES[UNKNOWN])
        finally:
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
            self.lock.release()
