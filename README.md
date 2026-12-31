# Court check-in kiosk

A touchscreen check-in kiosk and a live staff arrivals board for the Douglas County Court Probate Division. It runs on a Raspberry Pi behind nginx. The daily docket comes from the AS/400 "Schedule for Location" report (JUSB2051B).

```
Touchscreen (OpenKiosk) ──┐                         ┌─ /             kiosk page    (web/index.html)
                          ├─ http://checkin.local ──┼─ /staff.html   staff board   (web/staff.html)
Staff PC (any browser) ───┘     nginx :80           └─ /api/  ─► Flask 127.0.0.1:5001 ─► SQLite
                              (own server block)                 (api/checkin_api.py)
```

**This repo contains code only.** Dockets, imported PDFs, CSV exports and the check-in database hold real people's names and case details. They live only on the Pi under `/var/lib/checkin`, and `.gitignore` blocks them. Don't commit them.

## What's here

| Path | Installed on the Pi as | What it does |
|---|---|---|
| `web/index.html` | `/var/www/checkin/index.html` | Kiosk page |
| `web/staff.html` | `/var/www/checkin/staff.html` | Staff arrivals board |
| `api/checkin_api.py` | `/opt/checkin/checkin_api.py` | Flask API, SQLite storage |
| `api/parse_schedule.py` | `/opt/checkin/parse_schedule.py` | Parses the JUSB2051B PDF (via `pdftotext -layout`) |
| `scripts/import_docket.sh` | `/usr/local/bin/import_docket` | Imports a report and splits it into one docket per hearing date |
| `deploy/nginx/checkin` | `/etc/nginx/sites-available/checkin` | nginx site for `checkin.local`, port 80 only |
| `deploy/systemd/checkin-api.service` | `/etc/systemd/system/` | API service (runs as www-data, hardened) |
| `deploy/systemd/checkin-api.service.d/live.conf` | `/etc/systemd/system/checkin-api.service.d/` | Production overrides (`CHECKIN_DEMO=0`) |
| `deploy/systemd/checkin-mdns.service` | `/etc/systemd/system/` | Publishes `checkin.local` over mDNS (runs `/opt/checkin/checkin-mdns.sh`) |
| `scripts/checkin-mdns.sh` | `/opt/checkin/checkin-mdns.sh` | Publishes `checkin.local` → the Pi's current IPv4 via `avahi-publish` (name overridable with `CHECKIN_MDNS_NAME`) |

## Kiosk flow

1. **Start:** "Check in for your court date". Shows today's hearing count.
2. **Search** by last name (2+ letters) or by the last 4 digits of the case number.
3. **Results:** the full name as written in the case caption ("Luis Garcia"; a nickname in parentheses is kept), with the case number masked (`PR 26-••72`).
4. **Last-name search:** "Is this your hearing?" with the details, then **Yes, check me in**. No PIN by default; see `CHECKIN_REQUIRE_PIN`.
   **Case-number search:** tapping the hearing checks in right away, because the 4 digits typed are the PIN.
5. **"Have all the parties for this hearing arrived?"** Yes, or No / not sure. The check-in is saved as *partial* first, so walking away never marks a case complete. A later "Yes" from anyone in the case upgrades it.
6. **Checked in:** a pop-up says *"Court staff will come out when the Court is ready for your hearing."* The screen resets after 12 seconds, or after 45 seconds idle on any screen.

### Today's hearings

The start screen's **Today's hearings** button lists every hearing on today's docket in time order, each marked **Checked in**, **Partial check-in** or **Not checked in**, with a count at the top. It shows what the search results show (full caption name, masked case number) and refreshes every few seconds while open. **Check in** goes to the search screen; the 45-second idle reset applies.

### Guardian ad Litem check-in

The start screen also has a **Guardian ad Litem check-in** button.

1. The GAL types their first name, last name or both (2+ letters; the start of a name, or of either part of a hyphenated name).
2. The kiosk lists every hearing today that has them on a `GAL:` line of the report. If two GALs match (e.g. Hart and Hartley), it asks **Which name is yours?** first.
3. They tap each hearing they want to check in (or **Select all** when they have several). **Check in N hearings** checks them in on the selected hearings at once.
4. A case nobody had checked in yet becomes *partial* (a party later answering "all parties here" completes it). On a case already checked in, only the GAL's arrival time is added. The same "Court staff will come out…" pop-up follows.

The staff board polls every 3 seconds. It shows Checked in / Partial / Expected / Due soon / Not arrived, with **All here**, **Check in** and **Undo** buttons, CSV export, and Clear all. The Checked in and Partial tabs list cases in check-in order. A date picker next to the filters shows **today** or any **future day with an imported docket** (with its hearing count); a future day is a read-only list marked *Scheduled*, with no check-in buttons, figures or CSV/clear controls. Each row shows the case's GAL(s) and, once they've checked in, **GAL here** with the time; the search box also matches GAL names.

## Configuration (API environment)

| Variable | Default | Meaning |
|---|---|---|
| `CHECKIN_DEMO` | `0` | `1` = use the fictional demo docket when no docket was imported for today |
| `CHECKIN_REQUIRE_PIN` | `0` | `1` = last-name check-ins must enter the last 4 digits of the case number (the page shows the PIN pad by itself) |
| `CHECKIN_DB` | `/var/lib/checkin/checkin.db` | SQLite database |
| `CHECKIN_DOCKETS` | `/var/lib/checkin/dockets` | Where `schedule_YYYY-MM-DD.json` files are read from |
| `CHECKIN_HOST` / `CHECKIN_PORT` | `127.0.0.1` / `5001` | Bind address (nginx proxies `/api/`) |
| `CHECKIN_STATIC` | unset | Dev only: also serve the pages from this folder |

## Importing the docket

```bash
scp COURTDOC.pdf admin@<pi>:/home/admin/
sudo import_docket /home/admin/COURTDOC.pdf            # add --replace to overwrite today's docket
```

A report can cover a date range. Each hearing date gets its own `schedule_YYYY-MM-DD.json`, and the API loads today's file automatically each morning. Future dates are written, today's file is merged (nothing already loaded is removed), and past dates are skipped.

## Running locally (demo data)

```bash
pip install flask
CHECKIN_DEMO=1 CHECKIN_DB=/tmp/checkin.db CHECKIN_STATIC=./web python3 api/checkin_api.py
# kiosk: http://127.0.0.1:5001/    staff board: http://127.0.0.1:5001/staff.html
```

## Deploying a change to the Pi

```bash
sudo cp index.html staff.html /var/www/checkin/ && sudo chown www-data:www-data /var/www/checkin/*.html
sudo cp checkin_api.py /opt/checkin/ && sudo systemctl restart checkin-api
```

Then press Ctrl+F5 on the staff board and restart OpenKiosk. Full screen is handled by OpenKiosk's own setting; the page doesn't request it.

## Rules for edits

- **OpenKiosk is Firefox ESR 115.** Don't use `light-dark()`, `:has()`, CSS nesting or anything newer than Firefox 115.
- The palette is a fixed dark theme on every browser.
- The kiosk API shows the full caption name (since 2026-12-18) but must never return full case numbers, attorneys, GAL names, descriptions or the PIN. `public()` in `checkin_api.py` is the only shape the kiosk sees.

## Open items

- **IP allowlist for the staff board and `/api/staff/*`:** the blocks are commented out in `deploy/nginx/checkin`. Until they're enabled, anything that can reach `checkin.local` can load full names and attorneys.
- **No PIN by default:** anyone at the kiosk can check in any hearing. Staff can Undo on the board, or set `CHECKIN_REQUIRE_PIN=1`.
- The API runs on Flask's built-in server. Consider waitress or gunicorn.
- HTTPS.
