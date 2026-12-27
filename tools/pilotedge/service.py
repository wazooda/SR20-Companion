"""PilotEdge filing inside the EFB helper (docs/plans/pilotedge_filing.md sections 3.2, 3.3): the settings, the strip
defaults and the three loopback routes of the in-sim panel, and what the setup page's PilotEdge section does.

    GET  /v1/pe/state                 -> {"on", "signin", "last", "plan"}        the panel shows its softkey when on
    GET  /v1/pe/strip?kind=...        -> {"on", "strip", "problems", ...}        defaults for one strip
    POST /v1/pe/file  (JSON strip)    -> {"ok", "id", "state", "message"}        starts one filing, answers at once
    GET  /v1/pe/op?id=                -> {"ok", "id", "state", "message"}

The provider is off until the pilot turns it on (settings page). Everything is kept in <data>\\pilotedge\\:
settings.json (provider, coverage, remembered callsign / speed / equipment / weather box, the last iPad plan) and
ops.json (filing.Ops). The browser profile is browser.PROFILE. No password, cookie or token is read or kept.
"""
import hashlib
import json
import os
import secrets
import threading
import time

import airspace
import filing
import spawn

PLAN_KEEP_S = 6 * 3600               # an iPad plan older than this no longer fills the strip
DEFAULTS = {"provider": "none", "coverage": "zla", "callsign": "", "ktas": filing.KTAS_DEFAULT, "equip": "G",
            "custom_wx": False, "plan": None}
PROVIDERS, COVERAGES = ("none", "pilotedge"), ("zla", "west")
KINDS = ("filed", "training", "popup")
AIR_RETRY_S = 600                    # a failed airspace download is not tried again sooner
TICKET_S = 15 * 60                   # the iPad page's ticket (plan section 4.1)
SENT = (filing.PENDING, filing.SUBMITTING, filing.FILED, filing.UNKNOWN)   # the ticket's one filing is used up
IPAD_KEYS = ("callsign", "ktas", "altn", "alt_ft", "route", "remarks", "custom_wx")   # what the iPad page may change
STRIP_KEYS = ("callsign", "equip", "ktas", "dep", "dest", "altn", "alt_ft", "route", "remarks", "custom_wx")


def plan_summary(plan, clock=time.time):
    """An uploaded plan (fpl.load_bytes) -> what a strip needs from it, or None with fewer than two points."""
    pts = [p for p in plan.get("points") or [] if isinstance(p, dict) and p.get("ident")]
    if len(pts) < 2:
        return None
    first, last = pts[0], pts[-1]
    dep = first["ident"] if first.get("type") == "AIRPORT" else ""
    dest = last["ident"] if last.get("type") == "AIRPORT" else ""
    mid = pts[1 if dep else 0:len(pts) - 1 if dest else len(pts)]
    cruise = plan.get("cruise_ft")
    return {"dep": dep, "dest": dest, "route": " ".join(p["ident"] for p in mid),
            "alt_ft": int(round(cruise / 100.0)) * 100 if isinstance(cruise, (int, float)) and cruise > 0 else 0,
            "tail": plan.get("tail") or "", "name": str(plan.get("name") or "")[:60], "time": clock()}


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def taws_ground(lat, lon, timeout=1.5):
    """Ground elevation (ft MSL) under a point from the TAWS helper's terrain tiles, or None (not running, tile not
    loaded yet: the helper queues it, so a second ask usually answers)."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:47821/ground?lat={lat:.5f}&lon={lon:.5f}", timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        return float(d["ft"]) if d.get("ok") else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Service:
    def __init__(self, folder, log=print, open_session=None, signin=None, check_state=None, sign_out=None,
                 clock=time.time, air_refresh=None, ground=None):
        self.folder, self.log, self.clock = folder, log, clock
        self.path = os.path.join(folder, "settings.json")
        self.lock = threading.Lock()
        self.s = dict(DEFAULTS)
        try:
            with open(self.path, encoding="utf-8") as fh:
                d = json.load(fh)
            if isinstance(d, dict):
                self.s.update({k: d[k] for k in DEFAULTS if k in d})
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log(f"pilotedge: {self.path} unreadable ({e}); using the defaults")
        if self.s["provider"] not in PROVIDERS:
            self.s["provider"] = "none"
        if self.s["coverage"] not in COVERAGES:
            self.s["coverage"] = "zla"
        if open_session is None or signin is None or check_state is None or sign_out is None:
            import browser                                # not needed by the tests' fakes
            open_session = open_session or browser.Session
            signin = signin or browser.SignIn()
            check_state = check_state or browser.state
            sign_out = sign_out or browser.sign_out
        self.signin, self.check_state, self._sign_out = signin, check_state, sign_out
        self.ops = filing.Ops(os.path.join(folder, "ops.json"), clock=clock, log=log)
        self.filer = filing.Filer(self.ops, open_session, signin.is_open, log)
        self.signin_state, self.signin_time = "not checked", 0.0
        self.atc_id = ""                                  # the sim's ATC ID as the panel last read it, this session
        self.keys = {}                                    # the panel's request key -> operation id
        self.ticket = None                                # the one live iPad ticket: {"hash", "plan", "until", "op"}
        self.air = airspace.load(folder)                  # the spot check's data (plan 5.2); None until downloaded
        self.air_refresh, self.ground = air_refresh, ground   # both None in the tests: no network
        self.air_busy = False
        self.air_tried = 0.0
        self.ensure_airspace()

    # ---------------------------------------------------------------- settings

    def _save(self):
        tmp = self.path + ".tmp"
        try:
            os.makedirs(self.folder, exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(self.s, fh, separators=(",", ":"))
            os.replace(tmp, self.path)
            return True
        except OSError as e:
            self.log(f"pilotedge: could not save the settings ({e})")
            return False

    def on(self):
        return self.s["provider"] == "pilotedge"

    def configure(self, form):
        """The setup page's Save: only known keys, each checked. -> {"ok", "why"}."""
        with self.lock:
            new = dict(self.s)
            if "provider" in form:
                if form["provider"] not in PROVIDERS:
                    return {"ok": False, "why": "provider"}
                new["provider"] = form["provider"]
            if "coverage" in form:
                if form["coverage"] not in COVERAGES:
                    return {"ok": False, "why": "coverage"}
                new["coverage"] = form["coverage"]
            if "callsign" in form or "ktas" in form or "equip" in form:
                probe = {"callsign": form.get("callsign", new["callsign"]) or "N1", "ktas": form.get("ktas", new["ktas"]),
                         "equip": form.get("equip", new["equip"]), "dep": "KSNA", "dest": "KSNA", "alt_ft": 4000}
                clean, bad = filing.validate(probe)
                if bad:
                    return {"ok": False, "why": "; ".join(bad)}
                if "callsign" in form:
                    new["callsign"] = clean["aircraft_identification"] if str(form["callsign"]).strip() else ""
                new["ktas"], new["equip"] = int(clean["airspeed"]), clean["aircraft_equipment"]
            self.s = new
            return {"ok": self._save()}

    def note_plan(self, plan):
        """A flight plan sent from the iPad (efb_server.offer): what the "filed flight" strip starts from."""
        p = plan_summary(plan, self.clock)
        if not p:
            return
        with self.lock:
            self.s["plan"] = p
            self._save()

    def _plan(self):
        p = self.s.get("plan")
        return p if isinstance(p, dict) and self.clock() - p.get("time", 0) < PLAN_KEEP_S else None

    # ---------------------------------------------------------------- the panel's routes

    def _last(self):
        op = self.ops.last_filed()
        if not op:
            return None
        s = op["strip"]
        return {"id": op["id"], "callsign": s["aircraft_identification"], "dep": s["departing_airport"],
                "dest": s["arriving_airport"], "alt_ft": int(s["altitude"]), "left_min": op["left_s"] // 60}

    def state(self):
        if not self.on():
            return {"on": False}
        p = self._plan()
        self.ensure_airspace()
        return {"on": True, "signin": self.signin_state, "signin_open": self.signin.is_open(), "last": self._last(),
                "plan": {"name": p["name"], "dep": p["dep"], "dest": p["dest"]} if p else None,
                "coverage": self.s["coverage"], "airspace": self.airspace_state()}

    # ---------------------------------------------------------------- the spot check (plan 5.2)

    def airspace_state(self):
        a = self.air
        return {"ok": bool(a and a.usable(self.clock())), "date": a.date() if a else "", "loading": self.air_busy}

    def ensure_airspace(self):
        """With the provider on: download the airspace extract in the background when there is none or it is a chart
        cycle old. One download at a time, at most one try every 10 minutes; a check never waits for it."""
        if not self.on() or self.air_refresh is None:
            return
        now = self.clock()
        with self.lock:
            if self.air_busy or (self.air and not self.air.due(now)) or (self.air_tried and now - self.air_tried < AIR_RETRY_S):
                return
            self.air_busy, self.air_tried = True, now

        def work():
            try:
                got = self.air_refresh(self.folder, log=self.log)
                if got:
                    self.air = got
            finally:
                self.air_busy = False
        threading.Thread(target=work, name="pe-airspace", daemon=True).start()

    def spawn(self, q):
        """Would this spot pass? Read-only. q (strings): lat, lon, alt (ft MSL), hdg (true), and optional crs (magnetic
        course), gnd (ground ft MSL; else the TAWS helper is asked), incloud (0 / 1), vis (SM), base / top (ft AGL of
        a layer the mod made). -> spawn.check()'s report with "ground_ft" and "data"."""
        if not self.on():
            return {"on": False}
        lat, lon, alt, hdg = (_num(q.get(k)) for k in ("lat", "lon", "alt", "hdg"))
        if lat is None or lon is None or alt is None or not (-90 <= lat <= 90 and -180 <= lon <= 180 and -1500 <= alt <= 60000):
            return {"on": True, "ok": None, "rules": [], "line": "No position."}
        ground = _num(q.get("gnd"))
        if ground is None and self.ground:
            ground = self.ground(lat, lon)
        base, top = _num(q.get("base")), _num(q.get("top"))
        layer = {"base_agl": base, "top_agl": top} if base is not None and top is not None and top >= base else None
        rep = spawn.check(self.air, lat, lon, alt, (hdg or 0.0) % 360.0, ground_ft=ground, coverage=self.s["coverage"],
                          course_mag=_num(q.get("crs")), layer=layer,
                          in_cloud=q.get("incloud") == "1" if q.get("incloud") in ("0", "1") else None,
                          vis_sm=_num(q.get("vis")), now=self.clock())
        rep.update({"on": True, "ground_ft": None if ground is None else round(ground), "data": self.air.date() if self.air else ""})
        self.ensure_airspace()
        return rep

    def strip(self, q, plan=None):
        """The defaults for one strip from what the panel knows (q, all optional):
        kind filed | training | popup; atc (the sim's ATC ID); dest, alt (ft), route; appr ("RNAV 20R"), via;
        pdist (NM), pbrg (deg, from the fix), pfix; wx 1 = the mod made the weather, with wdir, wspd, altm (inHg),
        base (ft AGL), vis (SM) when they may be shown."""
        if not self.on():
            return {"on": False}
        kind = q.get("kind") if q.get("kind") in KINDS else "filed"
        atc = filing.default_callsign(q.get("atc"), "", "")
        if atc:
            self.atc_id = atc
        plan = plan or self._plan()
        s = {"callsign": filing.default_callsign(self.atc_id, self.s["callsign"] or self.ops.last_callsign(),
                                                 plan["tail"] if plan else ""),
             "equip": self.s["equip"], "ktas": self.s["ktas"], "dep": "", "dest": "", "altn": "", "alt_ft": 0,
             "route": "", "remarks": "", "custom_wx": bool(self.s["custom_wx"])}
        if plan and kind != "popup":
            s.update(dep=plan["dep"], dest=plan["dest"], route=plan["route"], alt_ft=plan["alt_ft"])
        dest = filing._up(q.get("dest"))
        if dest:
            s["dest"] = dest
            if kind == "popup":
                s["dep"] = dest                           # departure = destination: an IFR training session (the author)
        alt = _num(q.get("alt"))
        if alt:
            s["alt_ft"] = int(round(alt / 100.0)) * 100
        if q.get("route") is not None and kind == "popup":
            s["route"] = filing._up(q.get("route"))
        wx = None
        if q.get("wx") == "1":
            s["custom_wx"] = True
            wx = {"wdir": _num(q.get("wdir")), "wspd": _num(q.get("wspd")), "altm_inhg": _num(q.get("altm")),
                  "base_ft_agl": _num(q.get("base")), "vis_sm": _num(q.get("vis"))}
        elif q.get("wx") == "0":
            s["custom_wx"] = False
        pos = None
        if kind == "popup" and q.get("pfix") and _num(q.get("pdist")) is not None and _num(q.get("pbrg")) is not None and s["alt_ft"]:
            pos = {"dist_nm": _num(q["pdist"]), "brg": _num(q["pbrg"]), "fix": q["pfix"], "alt_ft": s["alt_ft"]}
        appr = filing._up(q.get("appr"))
        s["remarks"] = filing.remarks(kind, [appr] if appr else [], position=pos, via=q.get("via") or "", wx=wx)
        return {"on": True, "kind": kind, "strip": s, "problems": filing.validate(s)[1], "signin": self.signin_state,
                "last": self._last()}

    def _start(self, strip, source, key=""):
        """One filing in its own thread; -> the operation as it starts, or None when it could not be recorded."""
        got, ready = {}, threading.Event()

        def started(op):
            got.update(op)
            if key:
                self.keys[key] = op["id"]
            ready.set()

        def work():
            try:
                op = self.filer.file(strip, source, started=started)
            except Exception as e:                        # the record could not be written: nothing was sent
                self.log(f"pilotedge: filing failed before the browser ({type(e).__name__})")
                ready.set()
                return
            if op["state"] == filing.FILED:
                self.signin_state, self.signin_time = "signed in", self.clock()
                c = op["strip"]
                self.s.update(callsign=c["aircraft_identification"], ktas=int(c["airspeed"]),
                              equip=c["aircraft_equipment"], custom_wx=bool(c["custom_weather"]))
                self._save()
            elif op["state"] == filing.LOGIN:
                self.signin_state, self.signin_time = "signed out", self.clock()

        threading.Thread(target=work, daemon=True).start()
        return dict(got) if ready.wait(5) and got else None

    def file(self, body, source="panel"):
        """Starts one filing and answers with its id at once. A repeated request key (the same press delivered twice,
        or asked again after a lost answer) returns the first operation; it never files twice."""
        if not self.on():
            return {"ok": False, "why": "off"}
        if not isinstance(body, dict):
            return {"ok": False, "why": "body"}
        key = str(body.get("key") or "")[:40]
        with self.lock:
            if key and key in self.keys:
                return self.op(self.keys[key])
            if len(self.keys) > 200:
                self.keys.clear()
            op = self._start({k: body.get(k) for k in STRIP_KEYS}, source, key)
        if not op:
            return {"ok": False, "why": "could not start (disk?)"}
        return {"ok": True, "id": op["id"], "state": op["state"], "message": ""}

    # ---------------------------------------------------------------- the iPad page's ticket (plan section 4.1)

    def new_ticket(self, plan):
        """An upload from a paired iPad was accepted: -> a ticket for filing that one plan ('' when the provider is
        off or the plan has no route). 128 random bits, kept as a hash; it replaces any earlier ticket."""
        p = plan_summary(plan, self.clock) if self.on() else None
        if not p:
            return ""
        t = secrets.token_urlsafe(16)
        with self.lock:
            self.ticket = {"hash": hashlib.sha256(t.encode()).hexdigest(), "plan": p, "until": self.clock() + TICKET_S, "op": None}
        return t

    def _ticket(self, t):
        """The live ticket's record, or None (wrong, expired, replaced, provider off). Call with self.lock held."""
        k = self.ticket
        if not k or not t or not self.on() or self.clock() >= k["until"]:
            return None
        return k if secrets.compare_digest(hashlib.sha256(str(t).encode()).hexdigest(), k["hash"]) else None

    def ticket_strip(self, t):
        """-> None for a bad ticket, else the strip for its plan and, once it has filed, that filing's state."""
        with self.lock:
            k = self._ticket(t)
            if not k:
                return None
            op = self.op(k["op"]) if k["op"] else None
        out = self.strip({"kind": "filed"}, plan=k["plan"])
        out["name"], out["op"] = k["plan"]["name"], op
        out["fixed"] = [f for f in ("dep", "dest") if k["plan"][f]]
        return out

    def ticket_file(self, t, body):
        """One filing per ticket: two taps or two devices get the same operation. A filing that ended before anything
        was filed (invalid, signed out, PilotEdge not reached, refused by PilotEdge's form) may be tried again. The
        plan's airports cannot be changed, only the fields of IPAD_KEYS (and an airport the plan did not have)."""
        with self.lock:
            k = self._ticket(t)
            if not k:
                return None
            if k["op"]:
                op = self.op(k["op"])
                if op.get("state") in SENT:
                    return op
            if not isinstance(body, dict):
                return {"ok": False, "why": "body"}
            strip = self.strip({"kind": "filed"}, plan=k["plan"])["strip"]
            for f in IPAD_KEYS + tuple(f for f in ("dep", "dest") if not k["plan"][f]):
                if f in body:
                    strip[f] = body[f]
            op = self._start(strip, "ipad")
            if not op:
                return {"ok": False, "why": "could not start (disk?)"}
            k["op"] = op["id"]
        return {"ok": True, "id": op["id"], "state": op["state"], "message": ""}

    def ticket_op(self, t):
        with self.lock:
            k = self._ticket(t)
            if not k:
                return None
            return self.op(k["op"]) if k["op"] else {"ok": True, "state": "", "message": ""}

    def op(self, op_id):
        op = self.ops.get(str(op_id or "")[:40])
        if not op:
            return {"ok": False, "why": "no such filing"}
        return {"ok": True, "id": op["id"], "state": op["state"], "message": op.get("message", "")}

    # ---------------------------------------------------------------- the setup page's buttons

    def busy(self):
        return self.signin.is_open() or self.filer.lock.locked()

    def open_signin(self):
        if self.busy():
            return {"ok": False, "why": "The sign-in window is already open, or a filing is running."}
        if not self.signin.open():
            return {"ok": False, "why": "No Microsoft Edge or Google Chrome found on this PC."}
        self.signin_state = "not checked"
        self.log("pilotedge: sign-in window opened")
        return {"ok": True}

    def check(self):
        """One headless visit: 'signed in' | 'signed out' | 'unknown' | 'no browser'. Blocks a few seconds."""
        if self.signin.is_open():
            return {"ok": False, "why": "Close the PilotEdge sign-in window first."}
        if not self.filer.lock.acquire(blocking=False):
            return {"ok": False, "why": "A filing is running."}
        try:
            self.signin_state, self.signin_time = self.check_state(), self.clock()
        finally:
            self.filer.lock.release()
        self.log(f"pilotedge: sign-in check: {self.signin_state}")
        return {"ok": True, "signin": self.signin_state}

    def sign_out(self):
        if self.signin.is_open():
            return {"ok": False, "why": "Close the PilotEdge sign-in window first."}
        if not self.filer.lock.acquire(blocking=False):
            return {"ok": False, "why": "A filing is running."}
        try:
            gone = self._sign_out()
        finally:
            self.filer.lock.release()
        self.signin_state, self.signin_time = ("signed out" if gone else "unknown"), self.clock()
        self.log("pilotedge: signed out (profile deleted)" if gone else "pilotedge: the profile could not be deleted")
        return {"ok": gone, "why": "" if gone else "The browser data is in use. Close any PilotEdge window and try again."}

    def page(self):
        """What the setup page's section shows."""
        last = self._last()
        ops = sorted(self.ops.d.values(), key=lambda o: o.get("time", 0))
        newest = ops[-1] if ops else None
        return {"on": self.on(), "coverage": self.s["coverage"], "callsign": self.s["callsign"], "ktas": self.s["ktas"],
                "equip": self.s["equip"], "signin": self.signin_state, "signin_open": self.signin.is_open(),
                "last": last, "newest": {"state": newest["state"], "message": newest.get("message", ""),
                                         "time": newest.get("time", 0)} if newest else None,
                "airspace": self.airspace_state()}
