// "Also file IFR with PilotEdge?" (efb_lan.py /pe; docs/plans/pilotedge_filing.md 4): the strip for the plan just sent,
// editable, one filing. The ticket comes in the address after #t= and is taken out of the address bar at once; it is
// kept only in this page's memory. Every value goes on the page as text.
(function () {
    'use strict';
    const $ = id => document.getElementById(id);
    const state = $('state'), out = $('out'), box = $('strip'), fileBtn = $('file');
    const TEXT = ['callsign', 'ktas', 'dep', 'dest', 'altn', 'alt_ft', 'route', 'remarks'];
    const m = /[#&]t=([A-Za-z0-9_-]+)/.exec(location.hash);
    const ticket = m ? m[1] : '';
    let custom = false, timer = null;
    if (m) { history.replaceState(null, '', location.pathname); }

    async function call(method, path, body) {
        const r = await fetch(path, { method, body: body || undefined, cache: 'no-store',
            headers: body ? { Authorization: 'Bearer ' + ticket, 'Content-Type': 'text/plain' } : { Authorization: 'Bearer ' + ticket } });
        if (r.status === 401 || r.status === 429) { throw new Error(await r.text()); }
        if (!r.ok) { throw new Error('The PC did not take that (' + r.status + ').'); }
        return r.json();
    }
    function weather(v) {
        custom = v;
        $('wx-live').classList.toggle('on', !v);
        $('wx-custom').classList.toggle('on', v);
    }
    function lock(on) { box.querySelectorAll('input, textarea, button').forEach(e => { if (e.id !== 'actype') { e.disabled = on || e.dataset.fixed === '1'; } }); }
    const WORDS = {
        pending: 'Filing with PilotEdge…', submitting: 'Filing with PilotEdge…',
    };
    /** -> true while the filing is still running. */
    function show(op) {
        const s = op.state;
        out.className = s === 'filed' ? 'good' : (s === 'pending' || s === 'submitting') ? '' : 'bad';
        if (WORDS[s]) { out.textContent = WORDS[s]; return true; }
        if (s === 'filed') { out.textContent = op.message || 'Flight plan filed.'; box.hidden = true; state.textContent = ''; return false; }
        if (s === 'unknown') { out.textContent = op.message; box.hidden = true; state.textContent = ''; return false; }
        if (s === 'invalid') { out.textContent = 'Not sent: ' + op.message + '.'; }
        else if (s === 'rejected') { out.textContent = 'PilotEdge did not take it: ' + op.message; }
        else { out.textContent = op.message || 'Not filed.'; }
        lock(false);
        fileBtn.textContent = 'File again';
        return false;
    }
    function poll() {
        clearTimeout(timer);
        timer = setTimeout(async () => {
            try {
                if (show(await call('GET', '/v1/pe/op'))) { poll(); }
            } catch (e) { out.className = 'bad'; out.textContent = e.message + ' The plan may or may not be filed: check pilotedge.net before filing again.'; }
        }, 1000);
    }
    async function init() {
        if (!ticket) { state.textContent = 'Open this page from Send to SR20 in ForeFlight: it comes up after a flight plan is sent.'; return; }
        let d;
        try { d = await call('GET', '/v1/pe/strip'); }
        catch (e) { state.textContent = e.message; return; }
        const s = d.strip;
        TEXT.forEach(k => { $(k).value = s[k] === 0 ? '' : String(s[k] === undefined || s[k] === null ? '' : s[k]); });
        (d.fixed || []).forEach(k => { $(k).dataset.fixed = '1'; $(k).disabled = true; });
        weather(!!s.custom_wx);
        state.textContent = d.signin === 'signed out' ? 'Not signed in to PilotEdge: on the PC, SR20 Companion > PilotEdge sign-in. Then File.' :
            (d.name ? 'From ' + d.name + '. Check it, then File.' : 'Check it, then File.');
        box.hidden = false;
        if (d.op && d.op.state) { lock(true); if (show(d.op)) { poll(); } }
    }
    $('wx-live').addEventListener('click', () => weather(false));
    $('wx-custom').addEventListener('click', () => weather(true));
    $('no').addEventListener('click', () => {
        clearTimeout(timer);
        box.hidden = true; state.textContent = '';
        out.className = ''; out.textContent = 'Not filed. You can still file from the Instructor Station in the sim (PILOTEDGE key).';
    });
    fileBtn.addEventListener('click', async () => {
        const body = { custom_wx: custom };
        TEXT.forEach(k => { body[k] = $(k).value.trim().toUpperCase(); });
        body.ktas = parseInt(body.ktas, 10) || 0;
        body.alt_ft = parseInt(body.alt_ft.replace(/,/g, ''), 10) || 0;
        lock(true);
        out.className = ''; out.textContent = 'Filing with PilotEdge…';
        try {
            const op = await call('POST', '/v1/pe/file', JSON.stringify(body));
            if (op.ok === false) { out.className = 'bad'; out.textContent = 'Not sent (' + (op.why || 'the PC refused it') + ').'; lock(false); return; }
            if (show(op)) { poll(); }
        } catch (e) {
            out.className = 'bad';       // no answer at all: the request may have arrived
            out.textContent = e instanceof TypeError ? 'The PC did not answer. The plan may or may not be filed: check pilotedge.net before filing again.' : e.message;
        }
    });
    init();
})();
