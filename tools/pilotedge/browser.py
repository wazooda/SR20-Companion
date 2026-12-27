"""The Companion's own browser profile for PilotEdge, driven over Chromium's DevTools pipe (plan section 3.1).

Edge (on every Windows 11 PC) or Chrome, with --user-data-dir under %LOCALAPPDATA%\\SR20Companion. The pilot signs in
once in a normal window of that profile (open_signin); filings start it headless. A pipe, not a listening port.
Values go to the page as call arguments, never inside script text. Nothing from the signed-in session is logged.
"""
import json
import msvcrt
import os
import shutil
import subprocess
import time

import filing

PROFILE = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "SR20Companion", "pilotedge-profile")
CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
COMMON = ["--no-first-run", "--no-default-browser-check"]

# shape only, never values
RECOGNISE = r"""
(() => {
  const out = {origin: location.origin, path: location.pathname, ready: document.readyState, kind: 'unrecognised'};
  const f = document.getElementById('new_flightplan');
  if (f) {
    out.kind = 'form';
    out.action = f.getAttribute('action'); out.method = (f.method || '').toLowerCase();
    out.fields = {};
    for (const e of f.elements) {
      const m = /^flightplan\[(\w+)\]$/.exec(e.name || '');
      if (!m || e.type === 'hidden') { continue; }
      out.fields[m[1]] = {type: e.type, options: e.tagName === 'SELECT' ? [...e.options].map(o => o.value) : null};
    }
    out.submit = !!f.querySelector('input[type=submit][name=commit]');
    out.token = !!f.querySelector('input[name=authenticity_token]');
  } else if (document.querySelector('input[type=password]') && document.querySelector('input[type=email], input[name*=email]')) {
    out.kind = 'signin';
  }
  return JSON.stringify(out);
})()
"""
FILL = r"""
function (strip) {
  const f = document.getElementById('new_flightplan'), back = {};
  for (const [k, v] of Object.entries(strip)) {
    const e = f.elements['flightplan[' + k + ']'];
    const el = e instanceof RadioNodeList ? [...e].find(x => x.type !== 'hidden') : e;
    if (!el) { throw new Error('no field ' + k); }
    if (el.type === 'checkbox') { el.checked = !!v; back[k] = el.checked; }
    else { el.value = String(v); el.dispatchEvent(new Event('change', {bubbles: true})); back[k] = el.value; }
  }
  return JSON.stringify(back);
}
"""
SUBMIT = "function () { this.getElementById('new_flightplan').querySelector('input[type=submit][name=commit]').click(); return 1; }"
RESULT = r"""
(() => JSON.stringify({
  origin: location.origin, path: location.pathname, ready: document.readyState,
  form: !!document.getElementById('new_flightplan'),
  notes: [...document.querySelectorAll('.alert, .flash, .notice, .error, #error_explanation, .help-inline, .invalid-feedback')]
           .map(e => e.innerText.trim()).filter(Boolean).slice(0, 8)
}))()
"""


def find_browser():
    return next((p for p in CANDIDATES if os.path.exists(p)), None)


def profile_exists():
    return os.path.isdir(PROFILE)


class Pipe:
    """--remote-debugging-pipe on Windows: two inheritable handles, NUL-terminated JSON messages."""

    def __init__(self, exe, args):
        to_r, to_w = os.pipe()        # we write, the browser reads
        from_r, from_w = os.pipe()    # the browser writes, we read
        hr, hw = msvcrt.get_osfhandle(to_r), msvcrt.get_osfhandle(from_w)
        os.set_handle_inheritable(hr, True)
        os.set_handle_inheritable(hw, True)
        si = subprocess.STARTUPINFO()
        si.lpAttributeList = {"handle_list": [hr, hw]}
        self.proc = subprocess.Popen([exe, "--remote-debugging-pipe", f"--remote-debugging-io-pipes={hr},{hw}"] + args,
                                     startupinfo=si, close_fds=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(to_r)
        os.close(from_w)
        self.w, self.r, self.buf, self.n = to_w, from_r, b"", 0

    def call(self, method, params=None, session=None):
        self.n += 1
        want, msg = self.n, {"id": self.n, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        os.write(self.w, json.dumps(msg).encode() + b"\0")
        while True:
            while b"\0" not in self.buf:
                chunk = os.read(self.r, 65536)
                if not chunk:
                    raise EOFError("browser closed the pipe")
                self.buf += chunk
            raw, self.buf = self.buf.split(b"\0", 1)
            m = json.loads(raw)
            if m.get("id") == want:
                if "error" in m:
                    raise RuntimeError(method)
                return m["result"]

    def close(self):
        try:
            self.call("Browser.close")
        except Exception:
            pass
        try:
            self.proc.wait(10)
        except Exception:
            self.proc.kill()
        for fd in (self.w, self.r):
            try:
                os.close(fd)
            except OSError:
                pass


class Session:
    """One headless visit to the file page: recognise / fill / submit / result / close (what filing.Filer drives)."""

    def __init__(self, exe=None, profile=PROFILE, wait_s=20.0):
        exe = exe or find_browser()
        if not exe:
            raise FileNotFoundError("no Edge or Chrome")
        self.wait_s = wait_s
        self.pipe = Pipe(exe, [f"--user-data-dir={profile}", "--headless=new", "--disable-extensions"] + COMMON + ["about:blank"])
        try:
            tid = self.pipe.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            self.sid = self.pipe.call("Target.attachToTarget", {"targetId": tid, "flatten": True})["sessionId"]
            self.pipe.call("Page.enable", session=self.sid)
            self.pipe.call("Page.navigate", {"url": filing.FILE_URL}, session=self.sid)
        except Exception:
            self.pipe.close()
            raise
        self.doc = None

    def _eval(self, expr):
        r = self.pipe.call("Runtime.evaluate", {"expression": expr, "returnByValue": True}, session=self.sid)
        return json.loads(r["result"]["value"])

    def recognise(self):
        info, end = {"kind": "unrecognised"}, time.monotonic() + self.wait_s
        while time.monotonic() < end:
            try:
                info = self._eval(RECOGNISE)
            except (RuntimeError, KeyError, ValueError):       # mid-navigation
                info = {"kind": "unrecognised"}
            if info.get("ready") == "complete" and info.get("kind") != "unrecognised":
                break
            time.sleep(0.2)
        return info

    def _on_doc(self, fn, args=()):
        if self.doc is None:
            self.doc = self.pipe.call("Runtime.evaluate", {"expression": "document"}, session=self.sid)["result"]["objectId"]
        r = self.pipe.call("Runtime.callFunctionOn", {"functionDeclaration": fn, "objectId": self.doc, "returnByValue": True,
                                                      "arguments": [{"value": a} for a in args]}, session=self.sid)
        if "exceptionDetails" in r:
            raise RuntimeError("page script")
        return r["result"].get("value")

    def fill(self, strip):
        return json.loads(self._on_doc(FILL, [strip]))

    def submit(self):
        self._on_doc(SUBMIT)
        self.doc = None

    def result(self):
        """The page after the click, once it has loaded; None when no answer came."""
        time.sleep(0.5)
        end = time.monotonic() + self.wait_s
        while time.monotonic() < end:
            try:
                res = self._eval(RESULT)
                if res.get("ready") == "complete" and (res.get("notes") or not res.get("form") or time.monotonic() > end - self.wait_s + 3):
                    return res
            except (RuntimeError, KeyError, ValueError):
                pass
            time.sleep(0.2)
        return None

    def close(self):
        self.pipe.close()


class SignIn:
    """The visible window the pilot signs in with. Filings wait while it is open."""

    def __init__(self):
        self.proc = None

    def open(self):
        exe = find_browser()
        if not exe:
            return False
        os.makedirs(PROFILE, exist_ok=True)
        # no background mode: the browser must end with its window, or the profile stays in use
        self.proc = subprocess.Popen([exe, f"--user-data-dir={PROFILE}", "--new-window", "--disable-background-mode"] + COMMON + [filing.FILE_URL])
        return True

    def is_open(self):
        return self.proc is not None and self.proc.poll() is None


def sign_out():
    """Deletes the profile: the PilotEdge session and everything else the browser kept there."""
    shutil.rmtree(PROFILE, ignore_errors=True)
    return not os.path.exists(PROFILE)


def state():
    """'signed in' | 'signed out' | 'unknown' (page not as expected) | 'no browser', by one headless visit."""
    if not find_browser():
        return "no browser"
    try:
        s = Session()
    except Exception:
        return "unknown"
    try:
        info = s.recognise()
    finally:
        s.close()
    return {"form": "signed in", "signin": "signed out"}.get(info.get("kind"), "unknown")
