#!/usr/bin/env python3
"""
Court check-in API

Runs on the Pi behind nginx, bound to 127.0.0.1:5001 only. nginx exposes it on its
own site, separate from civilforms.local:
    http://checkin.local/api/...
so the kiosk (OpenKiosk) and the staff PC only ever talk to port 80.

The docket comes from /var/lib/checkin/dockets/schedule_<today>.json, written by
import_docket from the AS/400 JUSB2051B schedule PDF. If no file exists for today the docket
is empty. The fictional demo docket is only used when CHECKIN_DEMO=1 is set explicitly.

Kiosk endpoints (public touchscreen; full caption name since 2026-12-18, but never full case numbers,
attorneys or the PIN):
    GET  /api/kiosk/status
    GET  /api/kiosk/search?mode=name|case&q=...
    POST /api/kiosk/checkin      {"id": "...", "code": "1234"[, "all": true|false]}
    GET  /api/kiosk/docket       today's hearings with check-in status (same public shape as the search)
    GET  /api/kiosk/gal?q=...    Guardian ad Litem lookup by first or last name: their hearings today, grouped by GAL
    POST /api/kiosk/galcheckin   {"key": "<GAL key>", "ids": ["...", ...]}  checks the GAL in on those hearings
        Without "all" (the PIN step) a new check-in is stored as partial. The kiosk then asks
        whether all parties have arrived and repeats the call with "all". true marks the case
        complete; false leaves it as it is. A "yes" from any party later upgrades a partial case.

Staff endpoints (staff PC; restrict by IP in nginx, see checkin-site.conf):
    GET  /api/staff/docket[?day=YYYY-MM-DD]   today (default) or a future day with an imported docket (read-only)
    GET  /api/staff/days         today plus every future day that has an imported docket, with hearing counts
    POST /api/staff/checkin      {"id": "..."}
    POST /api/staff/undo         {"id": "..."}
    POST /api/staff/parties      {"id": "...", "all": true|false}
    POST /api/staff/clear
    POST /api/staff/settings     {"county": "Douglas"}
    GET  /api/staff/export.csv

    GET  /api/health
"""
import csv
import datetime
import io
import os
import re
import sqlite3
import threading
import time

from flask import Flask, Response, jsonify, request, send_from_directory

DB_PATH = os.environ.get("CHECKIN_DB", "/var/lib/checkin/checkin.db")
DEMO = os.environ.get("CHECKIN_DEMO", "0") == "1"          # production default: never fall back to the demo docket
HOST = os.environ.get("CHECKIN_HOST", "127.0.0.1")
PORT = int(os.environ.get("CHECKIN_PORT", "5001"))
STATIC_DIR = os.environ.get("CHECKIN_STATIC")               # dev only: serve the pages too
MAX_TRIES, LOCK_SECONDS = 5, 60                             # wrong-PIN lockout per hearing
REQUIRE_PIN = os.environ.get("CHECKIN_REQUIRE_PIN", "0") == "1"  # 0: kiosk may check in with no PIN (last-name search)

# ---------------------------------------------------------------- demo docket
# Douglas County Court only. "C" and "Douglas" are still stored with each check-in and fed into
# the case-number hash, so case numbers and PINs are unchanged.
COURT = "C"
COUNTY = "Douglas"
COUNTIES = {COURT: [COUNTY]}
BASE = [
    ("Anderson", "Mara", "08:30", "1", "Arraignment", "CR"), ("Baker", "Tomas", "08:30", "2", "Traffic: first appearance", "TR"),
    ("Carlson", "Erik", "09:00", "1", "Pretrial conference", "CR"), ("Dvorak", "Lena", "09:00", "3", "Small claims trial", "SC"),
    ("Erickson", "Paul", "09:30", "2", "Traffic: first appearance", "TR"), ("Fischer", "Anne", "09:30", "4", "Protection order hearing", "PO"),
    ("Garcia", "Luis", "10:00", "1", "Sentencing", "CR"), ("Hansen", "Kari", "10:00", "3", "Civil: status hearing", "CI"),
    ("Johnson", "Dana", "10:30", "2", "Traffic: first appearance", "TR"), ("Johnson", "Marcus", "10:30", "1", "Arraignment", "CR"),
    ("Kowalski", "Ben", "11:00", "4", "Probate: estate hearing", "PR"), ("Larsen", "Ivy", "13:00", "1", "Pretrial conference", "CR"),
    ("Martinez", "Rosa", "13:00", "3", "Small claims trial", "SC"), ("Nguyen", "Henry", "13:30", "2", "Traffic: trial", "TR"),
    ("Olsen", "Grace", "14:00", "4", "Protection order hearing", "PO"), ("Petersen", "Noah", "14:30", "1", "Sentencing", "CR"),
    ("Schmidt", "Clara", "15:00", "3", "Civil: status hearing", "CI"), ("Wagner", "Owen", "15:30", "2", "Arraignment", "CR"),
]
# Every hearing is in Courtroom 330 with Judge M. Keim. The slot column in BASE is no longer used.
JUDGE = "Judge M. Keim"
ROOM = "330"
WAY = {"330": "Floor 3 · follow the signs to Courtroom 330"}
# CR and TR cases are shown as PR. Case numbers and PINs are unchanged.
SHOW_AS = {"CR": "PR", "TR": "PR"}
# Fictional GALs for the demo docket (row index -> GAL names, "Last,First" as on the report)
DEMO_GALS = {0: ["Hart,Dana"], 6: ["Hart,Dana"], 11: ["Hart,Dana", "Lowe,Pat"], 15: ["Hartley,Sam"]}


def _hash(s):
    h = 7
    for ch in s:
        h = (h * 31 + ord(ch)) % 9973
    return h


def demo_docket(court, county):
    """Fictional docket, same numbers as the earlier demo. Used only when CHECKIN_DEMO=1 and
    no real docket has been imported for today."""
    h = _hash(court + county)
    out = []
    for i, r in enumerate(BASE):
        num = str(1000 + ((i * 7919 + h * 13) % 9000))
        pre = SHOW_AS.get(r[5], r[5])
        out.append({"id": f"{pre}-26-{num}", "last": r[0], "first": r[1], "full": f"{r[1]} {r[0]}", "time": r[2], "room": ROOM,
                    "type": r[4], "cs": f"{pre} 26-{num}", "l4": num, "judge": JUDGE, "demo": True,
                    "gals": DEMO_GALS.get(i, []), "gal": "; ".join(DEMO_GALS.get(i, []))})
    return out


# ------------------------------------------------------------- real docket
# Written by import_docket (parse_schedule.py) from the AS/400 JUSB2051B schedule report:
#   /var/lib/checkin/dockets/schedule_YYYY-MM-DD.json
DOCKET_DIR = os.environ.get("CHECKIN_DOCKETS", "/var/lib/checkin/dockets")
SUFFIXES = {"JR", "SR", "II", "III", "IV", "V"}
CATEGORY = [("EST", "Estate"), ("PRG/C", "Guardianship & conservatorship"), ("PRGDN", "Guardianship"),
            ("PRCON", "Conservatorship"), ("PRTRU", "Trust"), ("ADOP", "Adoption"), ("INHTAX", "Inheritance tax")]
_cache = {}                                               # docket path -> (mtime_ns, rows); today + future days


def split_name(caption_name):
    """'JANE Q PUBLIC SMITH' -> ('Jane', 'Public Smith'); 'JOHN A DOE JR' -> ('John', 'Doe Jr').
    The report has no comma between first and last, so: first word = first name, a one-letter
    second word = middle initial, everything after = last name (keeps two-word surnames)."""
    n = caption_name.strip()
    if n.upper().startswith("IN THE MATTER OF TRUST OF "):
        n = n[len("IN THE MATTER OF TRUST OF "):]
    w = n.split()
    if len(w) == 1:
        return "", w[0].title()
    first, rest = w[0], w[1:]
    if len(rest) > 1 and len(rest[0].rstrip(".")) == 1:
        rest = rest[1:]                                   # drop middle initial
    return first.title(), " ".join(x.title() if x.upper() not in SUFFIXES else x.capitalize() for x in rest)


def confidential(caption_name):
    """Adoption (AD) cases come with the caption blanked out as asterisks."""
    n = caption_name.strip()
    return bool(n) and set(n) <= {"*"}


def full_name(caption_name):
    """Full name as written in the caption, for the kiosk: 'ANNA (ANNIE)M GARZA' -> 'Anna (Annie) M Garza'.
    Trust captions use the name after "IN THE MATTER OF TRUST OF". A space is added after a closing
    parenthesis the report runs into the next word."""
    if confidential(caption_name):
        return "Confidential case"
    n = caption_name.strip()
    if n.upper().startswith("IN THE MATTER OF TRUST OF "):
        n = n[len("IN THE MATTER OF TRUST OF "):]
    n = re.sub(r"\)(?=\w)", ") ", n)
    out = []
    for w in n.split():
        u = w.upper().rstrip(".,")
        t = w.upper() if u in ("II", "III", "IV", "V") else w.capitalize() if u in ("JR", "SR") else w.title()
        out.append(re.sub(r"\bMc([a-z])(?=[a-z])", lambda m: "Mc" + m.group(1).upper(), t))   # MCDONALD -> McDonald
    return " ".join(out)


def category(type_code):
    return next((label for p, label in CATEGORY if type_code.startswith(p)), "Probate")


def real_docket(day):
    path = os.path.join(DOCKET_DIR, f"schedule_{day}.json")
    try:
        mtime = os.stat(path).st_mtime_ns
    except FileNotFoundError:
        return None
    hit = _cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    import json
    with open(path) as f:
        rows = json.load(f)
    merged = {}                                           # one entry per case per session
    for r in rows:
        if r.get("hearing_date") != day:
            continue
        seq = r["case_seq"].lstrip("0") or "0"
        hid = f"{r['case_prefix']}-{r['case_id'].split()[1]}-{seq}-{r['hearing_time'].replace(':', '')}"
        gals = r.get("gals") or ([g.strip() for g in r["gal"].split(";") if g.strip()] if r.get("gal") else [])
        m = merged.get(hid)
        if m:                                             # same case, same time: several motions
            if r["description"].strip() and r["description"].strip() not in m["desc"]:
                m["desc"].append(r["description"].strip())
            m["gals"] += [g for g in gals if g not in m["gals"]]
            continue
        first, last = ("-", "") if confidential(r["name"]) else split_name(r["name"])   # no name to search on
        merged[hid] = {
            "id": hid, "first": first or "-", "last": last, "full": full_name(r["name"]), "time": r["hearing_time"],
            "room": r["courtroom"], "type": f"{category(r['type_code'])}: {r['hearing_type'].lower()}",
            "cs": f"{r['case_prefix']} {r['case_id'].split()[1]}-{seq}", "l4": r["pin"],
            "judge": f"Judge {r['judge']}" if r["judge"] else "",
            # staff board only (public() never sends these)
            "desc": [r["description"].strip()] if r["description"].strip() else [], "role": r["role"].title(),
            "attorneys": r["attorneys"], "more_attorneys": r["more_attorneys"], "gals": list(gals),
            "minor": r["minor"], "type_code": r["type_code"],
        }
    out = sorted(merged.values(), key=lambda d: (d["time"], d["last"]))
    for d in out:
        d["desc"] = " / ".join(d["desc"])
        d["gal"] = "; ".join(d["gals"])
    _cache[path] = (mtime, out)
    for k in [k for k in _cache if os.path.basename(k)[9:19] < today()]:   # drop past days
        _cache.pop(k, None)
    return out


def load_docket(court, county, day=None):
    """A day's hearings (default today): the imported docket file, or for today the demo docket
    if none and CHECKIN_DEMO=1."""
    day = day or today()
    rows = real_docket(day)
    if rows is not None:
        return rows
    return demo_docket(court, county) if DEMO and day == today() else []


def docket_days():
    """Today plus every future day that has an imported docket file, in date order."""
    days = {today()}
    try:
        for f in os.listdir(DOCKET_DIR):
            m = re.fullmatch(r"schedule_(\d{4}-\d{2}-\d{2})\.json", f)
            if m and m.group(1) >= today():
                days.add(m.group(1))
    except FileNotFoundError:
        pass
    return sorted(days)


def using_demo(dk):
    return bool(dk) and dk[0].get("demo", False)


def court_name(court, county):
    return county + " County Court Probate Division"


def mask(d):
    """Public case number: only the last 2 of the 4 PIN digits, fixed width, so short case
    numbers (PR 23-83) don't show the whole PIN."""
    prefix = d["cs"].rpartition("-")[0]
    return f"{prefix}-••{d['l4'][-2:]}"


def gal_info(raw):
    """'Garza-Lane,Ana' -> key 'GARZA-LANE|ANA', name 'Ana Garza-Lane'.
    The report cuts names at 20 characters, so the key uses only last + first name."""
    parts = [p.strip() for p in raw.split(",")]
    last, first = parts[0], (parts[1] if len(parts) > 1 else "")
    # the report sometimes reverses a hyphenated surname for the same GAL (Lane-Garza / Garza-Lane):
    # the key sorts the parts so both spellings are one GAL
    key_last = "-".join(sorted(x.strip() for x in last.upper().split("-")))
    return {"key": f"{key_last}|{first.upper()}", "last": last, "first": first,
            "name": f"{first} {last}".strip()}


def gal_matches(last, q):
    """Same rule as the surname search: the whole name or any part of it starts with q."""
    n = last.lower().replace("'", "")
    return n.startswith(q) or any(w.startswith(q) for w in n.replace("-", " ").split())


def gal_name_matches(g, q):
    """GALs can type their first name, last name or both: every word typed must be the start
    of the GAL's first name, last name, or a part of either ("ana", "lane", "ana garza")."""
    parts = [p for p in (g["first"], g["last"]) if p]
    return all(any(gal_matches(p, w) for p in parts) for w in q.split())


# ------------------------------------------------------------------- storage
_lock = threading.Lock()
_fails = {}          # (court, county, id) -> [count, locked_until]


def db():
    c = sqlite3.connect(DB_PATH, timeout=5)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("""CREATE TABLE IF NOT EXISTS checkins(
                       day TEXT, court TEXT, county TEXT, case_id TEXT, at INTEGER, source TEXT,
                       PRIMARY KEY(day, court, county, case_id))""")
        c.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT)")
        cols = {r["name"] for r in c.execute("PRAGMA table_info(checkins)")}
        # all_present: 1 = every party has arrived, 0 = some but not all. Rows from before this
        # column existed count as complete. all_at = when the case was marked complete.
        if "all_present" not in cols:
            c.execute("ALTER TABLE checkins ADD COLUMN all_present INTEGER NOT NULL DEFAULT 1")
        if "all_at" not in cols:
            c.execute("ALTER TABLE checkins ADD COLUMN all_at INTEGER")
        if "gal_at" not in cols:                          # when a Guardian ad Litem checked in on this case
            c.execute("ALTER TABLE checkins ADD COLUMN gal_at INTEGER")


def today():
    return datetime.date.today().isoformat()          # Pi local time (America/Chicago)


def get_setting(k, default):
    with db() as c:
        row = c.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return row["v"] if row else default


def set_setting(k, v):
    with db() as c:
        c.execute("INSERT INTO settings(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def bump_rev():
    set_setting("rev", int(get_setting("rev", "0")) + 1)


def current():
    return COURT, COUNTY               # Douglas County Court only; old saved settings are ignored


def checks(court, county):
    with db() as c:
        rows = c.execute("SELECT case_id, at, source, all_present, all_at, gal_at FROM checkins WHERE day=? AND court=? AND county=?",
                         (today(), court, county)).fetchall()
    return {r["case_id"]: {"at": r["at"], "source": r["source"], "all_present": bool(r["all_present"]),
                           "all_at": r["all_at"], "gal_at": r["gal_at"]} for r in rows}


def add_checkin(court, county, case_id, at, source, all_present):
    with db() as c:
        c.execute("INSERT OR IGNORE INTO checkins(day, court, county, case_id, at, source, all_present, all_at) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (today(), court, county, case_id, at, source, 1 if all_present else 0, at if all_present else None))


def gal_checkin(court, county, case_id, at):
    """A GAL arrived. A case nobody has checked in yet is stored as partial (by "gal");
    on a case already checked in, only the GAL time is added. Returns True if anything changed."""
    with db() as c:
        n = c.execute("INSERT OR IGNORE INTO checkins(day, court, county, case_id, at, source, all_present, all_at, gal_at) "
                      "VALUES(?,?,?,?,?,?,?,?,?)", (today(), court, county, case_id, at, "gal", 0, None, at)).rowcount
        if not n:
            n = c.execute("UPDATE checkins SET gal_at=? WHERE day=? AND court=? AND county=? AND case_id=? AND gal_at IS NULL",
                          (at, today(), court, county, case_id)).rowcount
    return bool(n)


def set_all_present(court, county, case_id, all_present):
    with db() as c:
        return c.execute("UPDATE checkins SET all_present=?, all_at=? WHERE day=? AND court=? AND county=? AND case_id=?",
                         (1 if all_present else 0, int(time.time() * 1000) if all_present else None,
                          today(), court, county, case_id)).rowcount


def find(court, county, case_id):
    return next((d for d in load_docket(court, county) if d["id"] == case_id), None)


# ----------------------------------------------------------------------- app
app = Flask(__name__, static_folder=None)


@app.after_request
def headers(resp):
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def body():
    """Staff and kiosk writes accept JSON only, which blocks plain cross-site form posts."""
    if not request.is_json:
        return None
    return request.get_json(silent=True) or {}


def err(msg, code):
    return jsonify({"error": msg}), code


@app.get("/api/health")
def health():
    dk = load_docket(*current())
    real = os.path.exists(os.path.join(DOCKET_DIR, f"schedule_{today()}.json"))
    return jsonify({"ok": True, "demo": using_demo(dk), "day": today(), "docket_file": real, "hearings": len(dk)})


# ---- kiosk
def public(d, ck):
    out = {"id": d["id"], "name": d["full"], "initial": d["first"][0], "last": d["last"], "time": d["time"], "room": d["room"],
           "type": d["type"], "judge": d["judge"], "case": mask(d), "checked_in": d["id"] in ck,
           "partial": d["id"] in ck and not ck[d["id"]]["all_present"]}
    if d.get("demo"):                     # PIN hint only on the fictional docket, never real data
        out["demo_code"] = d["l4"]
    return out


@app.get("/api/kiosk/status")
def kiosk_status():
    court, county = current()
    ck = checks(court, county)
    dk = load_docket(court, county)
    return jsonify({"court": court, "county": county, "name": court_name(court, county), "total": len(dk),
                    "checked": sum(1 for d in dk if d["id"] in ck), "rev": int(get_setting("rev", "0")), "demo": using_demo(dk)})


@app.get("/api/kiosk/docket")
def kiosk_docket():
    """Today's hearings for the kiosk's "Today's hearings" screen, in hearing-time order.
    Public shape only (first initial + surname, masked case number), like the search results."""
    court, county = current()
    ck = checks(court, county)
    hs = sorted(load_docket(court, county), key=lambda d: (d["time"], d["last"]))
    return jsonify({"hearings": [public(d, ck) for d in hs]})


@app.get("/api/kiosk/search")
def kiosk_search():
    mode = request.args.get("mode", "name")
    q = (request.args.get("q") or "").strip().lower()
    court, county = current()
    dk = load_docket(court, county)
    if mode == "case":
        if not (2 <= len(q) <= 4 and q.isdigit()):
            return err("Enter 2 to 4 digits.", 400)
        hits = [d for d in dk if d["l4"].endswith(q)]
    else:
        if len(q) < 2 or len(q) > 30 or not all(ch.isalpha() or ch in " -'" for ch in q):
            return err("Enter at least 2 letters.", 400)
        # match the whole surname or any part of it ("rivera" finds Garza Rivera, "lane" Hart-Lane)
        nq = q.replace("'", "")
        norm = lambda s: s.lower().replace("'", "")
        hits = [d for d in dk if norm(d["last"]).startswith(nq)
                or any(w.startswith(nq) for w in norm(d["last"]).replace("-", " ").split())]
    ck = checks(court, county)
    return jsonify({"results": [public(d, ck) for d in hits]})


@app.post("/api/kiosk/checkin")
def kiosk_checkin():
    b = body()
    if b is None:
        return err("JSON required.", 415)
    case_id, code = str(b.get("id", "")), str(b.get("code", ""))
    answer = b.get("all")                        # None on the PIN step, then True/False
    if answer is not None and not isinstance(answer, bool):
        return err("all must be true or false.", 400)
    court, county = current()
    d = find(court, county, case_id)
    if not d:
        return err("Hearing not found.", 404)
    k = (court, county, case_id)
    now = time.time()
    with _lock:
        f = _fails.get(k, [0, 0])
        if f[1] > now:
            return err("Too many tries. Please see the clerk's window.", 429)
        if code == "" and REQUIRE_PIN:
            return err("PIN required.", 403)
        if code != "" and not (code.isdigit() and 1 <= len(code) <= 4 and code.zfill(4) == d["l4"].zfill(4)):
            f[0] += 1
            if f[0] >= MAX_TRIES:
                f = [0, now + LOCK_SECONDS]
            _fails[k] = f
            return err("Those digits don't match.", 403)
        _fails.pop(k, None)
        ck = checks(court, county)
        already = case_id in ck
        if not already:
            at, all_present = int(now * 1000), answer is True
            add_checkin(court, county, case_id, at, "kiosk", all_present)
            bump_rev()
        else:
            at, all_present = ck[case_id]["at"], ck[case_id]["all_present"]
            if answer is True and not all_present:   # a "no" never downgrades a complete case
                set_all_present(court, county, case_id, True)
                all_present = True
                bump_rev()
    return jsonify({"ok": True, "already": already, "all_present": all_present, "at": at, "first": d["first"], "room": d["room"],
                    "way": WAY.get(d["room"], f"Follow the signs to Courtroom {d['room']}"), "time": d["time"],
                    "type": d["type"], "judge": d["judge"], "case": mask(d)})


@app.get("/api/kiosk/gal")
def kiosk_gal():
    """Guardian ad Litem lookup. Returns today's hearings for every GAL whose first or last name matches,
    grouped by GAL (two GALs can share a last name). Same public shape as the party search."""
    q = (request.args.get("q") or "").strip().lower().replace("'", "")
    if len(q) < 2 or len(q) > 30 or not all(ch.isalpha() or ch in " -" for ch in q):
        return err("Enter at least 2 letters.", 400)
    court, county = current()
    ck = checks(court, county)
    groups = {}
    for d in load_docket(court, county):
        for raw in d.get("gals", []):
            g = gal_info(raw)
            if not g["last"] or not gal_name_matches(g, q):
                continue
            grp = groups.setdefault(g["key"], {"key": g["key"], "name": g["name"], "hearings": [], "names": {}})
            grp["names"][g["name"]] = grp["names"].get(g["name"], 0) + 1
            if any(h["id"] == d["id"] for h in grp["hearings"]):
                continue
            h = public(d, ck)
            h["gal_in"] = bool(ck.get(d["id"], {}).get("gal_at"))
            grp["hearings"].append(h)
    for g in groups.values():                             # show the spelling used most often
        g["name"] = max(g.pop("names").items(), key=lambda kv: (kv[1], kv[0]))[0]
    out = sorted(groups.values(), key=lambda g: g["name"])
    for g in out:
        g["hearings"].sort(key=lambda h: (h["time"], h["last"]))
    return jsonify({"groups": out})


@app.post("/api/kiosk/galcheckin")
def kiosk_galcheckin():
    """Check a GAL in on some or all of their hearings. Every id must list that GAL."""
    b = body()
    if b is None:
        return err("JSON required.", 415)
    key, ids = str(b.get("key", "")), b.get("ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 50 or not all(isinstance(i, str) for i in ids):
        return err("ids must be a list of hearing ids.", 400)
    court, county = current()
    hs = []
    for i in dict.fromkeys(ids):
        d = find(court, county, i)
        if not d or key not in {gal_info(g)["key"] for g in d.get("gals", [])}:
            return err("That hearing isn't listed for this Guardian ad Litem.", 404)
        hs.append(d)
    now = int(time.time() * 1000)
    changed = False
    with _lock:
        before = checks(court, county)
        for d in hs:
            changed |= gal_checkin(court, county, d["id"], now)
    if changed:
        bump_rev()
    return jsonify({"ok": True, "at": now, "count": len(hs),
                    "hearings": [{"id": d["id"], "time": d["time"], "name": d["full"], "initial": d["first"][0], "last": d["last"],
                                  "type": d["type"], "case": mask(d),
                                  "already": bool(before.get(d["id"], {}).get("gal_at"))} for d in hs]})


# ---- staff
@app.get("/api/staff/docket")
def staff_docket():
    """Today's docket with check-ins, or (?day=) a future day's imported docket, read-only."""
    court, county = current()
    day = request.args.get("day") or today()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        return err("day must be YYYY-MM-DD.", 400)
    if day < today():
        return err("Only today and future days can be shown.", 400)
    future = day != today()
    ck = {} if future else checks(court, county)
    hearings = [{k: v for k, v in d.items() if k != "l4"} | {"checked": ck.get(d["id"])} for d in load_docket(court, county, day)]
    return jsonify({"court": court, "county": county, "name": court_name(court, county), "counties": COUNTIES,
                    "day": day, "today": today(), "future": future,
                    "rev": int(get_setting("rev", "0")), "now": int(time.time() * 1000), "demo": using_demo(hearings), "hearings": hearings})


@app.get("/api/staff/days")
def staff_days():
    court, county = current()
    return jsonify({"today": today(), "days": [{"day": d, "hearings": len(load_docket(court, county, d))} for d in docket_days()]})


@app.post("/api/staff/checkin")
def staff_checkin():
    b = body()
    if b is None:
        return err("JSON required.", 415)
    court, county = current()
    d = find(court, county, str(b.get("id", "")))
    if not d:
        return err("Hearing not found.", 404)
    with _lock:
        add_checkin(court, county, d["id"], int(time.time() * 1000), "staff", True)
    bump_rev()
    return jsonify({"ok": True})


@app.post("/api/staff/parties")
def staff_parties():
    b = body()
    if b is None:
        return err("JSON required.", 415)
    if not isinstance(b.get("all"), bool):
        return err("all must be true or false.", 400)
    court, county = current()
    with _lock:
        n = set_all_present(court, county, str(b.get("id", "")), b["all"])
    if not n:
        return err("That hearing isn't checked in.", 404)
    bump_rev()
    return jsonify({"ok": True})


@app.post("/api/staff/undo")
def staff_undo():
    b = body()
    if b is None:
        return err("JSON required.", 415)
    court, county = current()
    with _lock, db() as c:
        c.execute("DELETE FROM checkins WHERE day=? AND court=? AND county=? AND case_id=?", (today(), court, county, str(b.get("id", ""))))
    bump_rev()
    return jsonify({"ok": True})


@app.post("/api/staff/clear")
def staff_clear():
    if body() is None:
        return err("JSON required.", 415)
    court, county = current()
    with _lock, db() as c:
        n = c.execute("DELETE FROM checkins WHERE day=? AND court=? AND county=?", (today(), court, county)).rowcount
    _fails.clear()
    bump_rev()
    return jsonify({"ok": True, "cleared": n})


@app.post("/api/staff/settings")
def staff_settings():
    b = body()
    if b is None:
        return err("JSON required.", 415)
    if b.get("court", COURT) != COURT or b.get("county", COUNTY) != COUNTY:
        return err("Only Douglas County Court is supported.", 400)
    court, county = COURT, COUNTY
    with _lock:
        set_setting("court", court)
        set_setting("county", county)
    bump_rev()
    return jsonify({"ok": True, "court": court, "county": county})


@app.get("/api/staff/export.csv")
def staff_export():
    court, county = current()
    ck = checks(court, county)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["court", "hearing_time", "last", "first", "case", "courtroom", "hearing", "checked_in_at", "checked_in_by", "all_parties", "all_parties_at", "gal", "gal_checked_in_at"])
    for d in load_docket(court, county):
        c = ck.get(d["id"])
        at = datetime.datetime.fromtimestamp(c["at"] / 1000).strftime("%Y-%m-%d %H:%M:%S") if c else ""
        all_at = datetime.datetime.fromtimestamp(c["all_at"] / 1000).strftime("%Y-%m-%d %H:%M:%S") if c and c["all_at"] else ""
        gal_at = datetime.datetime.fromtimestamp(c["gal_at"] / 1000).strftime("%Y-%m-%d %H:%M:%S") if c and c["gal_at"] else ""
        w.writerow([court_name(court, county), d["time"], d["last"], d["first"], d["cs"], d["room"], d["type"], at,
                    c["source"] if c else "", ("yes" if c["all_present"] else "no") if c else "", all_at,
                    "; ".join(gal_info(g)["name"] for g in d.get("gals", [])), gal_at])
    fname = f"checkins-{county.replace(' ', '_')}-{today()}.csv"
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# ---- dev only: serve the pages without nginx (CHECKIN_STATIC=./checkin python3 checkin_api.py)
if STATIC_DIR:
    @app.get("/")
    @app.get("/<path:p>")
    def static_files(p="index.html"):
        return send_from_directory(STATIC_DIR, p)


init_db()

if __name__ == "__main__":
    app.run(host=HOST, port=PORT, threaded=True)
