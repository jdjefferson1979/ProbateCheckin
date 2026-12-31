#!/usr/bin/env python3
"""Parse the AS/400 JUSB2051B "SCHEDULE FOR LOCATION" report (Douglas County Court).

Usage: python3 parse_schedule.py REPORT.pdf [-o outbase]
Writes outbase.json and outbase.csv (default: schedule_YYYY-MM-DD).

Layout per page: header (location + session time + hearing date), column header
(OLD CASE ID / CASE ID / CAPTION / ATTORNEYS), then multi-line records:
  [old id]  PP YY SEQ   CAPTION, ROLE                 Attorney,First,Mid,
            TYPECODE    Hearing type                  Attorney...
                        Description
                        NNNNN Judge Name
                        [GAL: Last,First,]   (one line per GAL; a case can list several)
Attorney names are cut at 20 chars by the AS/400; a trailing "+" means more not shown.
"""
import argparse, csv, json, re, subprocess, sys
from datetime import datetime

CASE_RE = re.compile(r"^(?P<old>\S+)?\s+(?P<pfx>[A-Z]{2}) (?P<yy>\d\d)\s+(?P<seq>\d{1,7})\s{2,}(?P<cap>\S.*)$")
LOC_RE = re.compile(r"(Douglas Co\. Ctrm\. #(\d+)|Ctrm\. #(\d+))")
SESS_RE = re.compile(r"^\s+(\d{1,2}:\d\d [AP]M)\s+(\d{1,2}/\d{1,2}/\d{4})\s*$")   # months 1-9 are not zero-padded (1/04/2027)
JUDGE_RE = re.compile(r"^(\d{4,6})\s+(\S.*)$")
ROLES = ("DECEASED", "WARD", "PROTECTED PERSON", "MINOR")
MINOR_TYPES = ("MIN",)  # type codes ending in MIN = minor (PRCONMIN, PRGDNMIN)


def split_cols(line, att_col):
    """Split a line into (left, attorney) using the page's ATTORNEYS column."""
    if len(line) <= att_col - 4:
        return line.rstrip(), ""
    # attorney text starts at a token beginning near att_col, preceded by 2+ spaces
    for m in re.finditer(r"\s{2,}(\S)", line):
        if m.start(1) >= att_col - 4:
            return line[: m.start()].rstrip(), line[m.start(1):].strip()
    return line.rstrip(), ""


def year4(yy):
    y = int(yy)
    return 2000 + y if y <= int(datetime.now().strftime("%y")) + 1 else 1900 + y


def parse(text):
    rows, warnings = [], []
    for pno, page in enumerate(text.split("\f"), 1):
        lines = page.splitlines()
        if not any("SCHEDULE FOR LOCATION" in l for l in lines):
            continue
        room = time = date = None
        att_col = None
        body_start = None
        for i, l in enumerate(lines):
            m = LOC_RE.search(l)
            if m and room is None:
                room = m.group(2) or m.group(3)
            m = SESS_RE.match(l)
            if m:
                time, date = m.group(1), m.group(2)
            if "CAPTION" in l and "ATTORNEYS" in l:
                att_col = l.index("ATTORNEYS")
                body_start = i + 2
                break
        if None in (room, time, date, att_col):
            warnings.append(f"page {pno}: header not recognised")
            continue
        hdate = datetime.strptime(date, "%m/%d/%Y").date().isoformat()
        htime = datetime.strptime(time, "%I:%M %p").strftime("%H:%M")

        # group body lines into records (a record starts at a case-id line)
        recs, cur = [], None
        for l in lines[body_start:]:
            if not l.strip() or "E N D" in l or set(l.strip()) <= {"-"}:
                continue
            left, att = split_cols(l, att_col)
            if CASE_RE.match(left):
                cur = {"left": [left], "att": [att] if att else []}
                recs.append(cur)
            elif cur is not None:
                cur["left"].append(left)
                if att:
                    cur["att"].append(att)
            else:
                warnings.append(f"page {pno}: stray line: {l.strip()}")

        for r in recs:
            m = CASE_RE.match(r["left"][0])
            rest = [x.strip() for x in r["left"][1:]]
            typecode = hearing = desc = judge_id = judge = ""
            gals = []                                      # a case can list more than one GAL
            if rest:
                parts = re.split(r"\s{2,}", rest[0], maxsplit=1)
                typecode = parts[0]
                hearing = parts[1] if len(parts) > 1 else ""
            extra = []
            for x in rest[1:]:
                jm = JUDGE_RE.match(x)
                if x.startswith("GAL:"):
                    g = x[4:].strip().rstrip(",")
                    if g and g not in gals:
                        gals.append(g)
                elif jm and not judge:
                    judge_id, judge = jm.group(1), jm.group(2)
                else:
                    extra.append(x)
            desc = " ".join(extra)
            cap = m.group("cap").strip()
            name, role = cap, ""
            for ro in ROLES:
                if cap.endswith(", " + ro):
                    name, role = cap[: -len(ro) - 2], ro
                    break
            if not role and cap.upper().startswith("IN THE MATTER OF TRUST OF"):
                role = "TRUST"
            attys, more = [], False
            for a in r["att"]:
                a = a.strip()
                if a.endswith("+") or re.search(r"\+\S?$", a):
                    more = True
                    a = re.sub(r",?\s*\+\S?$", "", a)
                attys.append(a.rstrip(","))
            seq = m.group("seq").zfill(7)
            case_id = f"{m.group('pfx')} {m.group('yy')} {seq}"
            rows.append({
                "hearing_date": hdate, "hearing_time": htime, "courtroom": room,
                "case_id": case_id, "case_prefix": m.group("pfx"),
                "case_year": year4(m.group("yy")), "case_seq": seq,
                "old_case_id": m.group("old") or "",
                "pin": seq[-4:],
                "type_code": typecode, "minor": typecode.endswith(MINOR_TYPES),
                "name": name, "role": role, "caption": cap,
                "hearing_type": hearing, "description": desc,
                "judge_id": judge_id, "judge": judge,
                "attorneys": attys, "more_attorneys": more,
                "self_represented": any(a.startswith("Self-Represented") for a in attys),
                "gal": "; ".join(gals), "gals": gals, "page": pno,
            })
            if not typecode or not judge:
                warnings.append(f"page {pno}: {case_id} missing type/judge")
    return rows, warnings


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("-o", "--out")
    a = ap.parse_args()
    text = subprocess.run(["pdftotext", "-layout", a.pdf, "-"], check=True,
                          capture_output=True, text=True).stdout
    rows, warnings = parse(text)
    if not rows:
        sys.exit("no rows parsed")
    out = a.out or f"schedule_{rows[0]['hearing_date']}"
    with open(out + ".json", "w") as f:
        json.dump(rows, f, indent=2)
    with open(out + ".csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        for r in rows:
            w.writerow({**r, "attorneys": "; ".join(r["attorneys"]), "gals": "; ".join(r["gals"])})
    # summary + checks
    sessions = {}
    for r in rows:
        sessions[r["hearing_time"]] = sessions.get(r["hearing_time"], 0) + 1
    print(f"{len(rows)} rows, date {rows[0]['hearing_date']}, room(s) "
          f"{sorted({r['courtroom'] for r in rows})}, sessions {sessions}")
    cases = {}
    for r in rows:
        cases.setdefault(r["case_id"], 0)
        cases[r["case_id"]] += 1
    print(f"{len(cases)} distinct cases; multi-row cases: "
          f"{ {k: v for k, v in cases.items() if v > 1} }")
    pins = {}
    for c in cases:
        pins.setdefault(c[-4:], set()).add(c)
    clash = {p: sorted(c) for p, c in pins.items() if len(c) > 1}
    print("PIN collisions:", clash or "none")
    print(f"minor cases: {sum(r['minor'] for r in rows)}, self-represented: "
          f"{sum(r['self_represented'] for r in rows)}, judges: "
          f"{sorted({r['judge'] for r in rows})}")
    for w_ in warnings:
        print("WARN", w_)
    print("wrote", out + ".json", out + ".csv")


if __name__ == "__main__":
    main()
