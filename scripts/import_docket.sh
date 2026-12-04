#!/bin/bash
# import_docket.sh - turn a JUSB2051B schedule PDF into check-in dockets on the Pi.
# Usage: sudo import_docket /home/admin/COURTDOC.pdf [--replace]
#
# The report can cover several days (e.g. 11/20-11/27). Hearings are split by
# hearing date into /var/lib/checkin/dockets/schedule_YYYY-MM-DD.json (+ .csv, + .pdf),
# and the API loads the file for the current day, so each morning the kiosk
# shows only that day's hearings with no further import.
#
#   - Future dates: written (replacing any earlier import for that date).
#   - Today: if today's docket is already loaded, new hearings are ADDED to it and
#     nothing already loaded is removed, so people already checked in stay on the
#     staff board. Use --replace to overwrite today's docket with the report as-is.
#   - Past dates: skipped.
set -euo pipefail

PDF="${1:?usage: sudo $0 REPORT.pdf [--replace]}"
REPLACE=0; [ "${2:-}" = "--replace" ] && REPLACE=1
PARSER=/opt/checkin/parse_schedule.py
DEST=/var/lib/checkin/dockets

[ -f "$PDF" ] || { echo "no such file: $PDF"; exit 1; }
command -v pdftotext >/dev/null || { echo "installing poppler-utils (pdftotext)"; apt-get install -y poppler-utils; }

# Same owner as the existing database, so the API service can read it
OWNER=$(stat -c '%U:%G' /var/lib/checkin)
mkdir -p "$DEST"

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
PDFABS=$(readlink -f "$PDF")
cd "$TMP"
python3 -I "$PARSER" "$PDFABS" -o "$TMP/out" | tee "$TMP/summary.txt"

# Split by hearing date into $TMP/split/schedule_<date>.json/.csv; prints "<date> <action>" lines
mkdir -p "$TMP/split"
python3 -I - "$TMP/out.json" "$TMP/out.csv" "$DEST" "$TMP/split" "$(date +%F)" "$REPLACE" > "$TMP/plan.txt" <<'PY'
import csv, json, os, sys
src_json, src_csv, dest, outdir, today, replace = sys.argv[1:7]
replace = replace == "1"

rows = json.load(open(src_json))
with open(src_csv, newline="") as f:
    rd = csv.DictReader(f)
    header, crow = rd.fieldnames, list(rd)
if "hearing_date" not in header:
    sys.exit("parser CSV has no hearing_date column")

def key(r):  # identical hearing in two reports = identical row
    return json.dumps(r, sort_keys=True)

def norm_date(d):  # CSV may hold MM/DD/YYYY or YYYY-MM-DD
    if "/" in d:
        m, dd, y = d.split("/"); return f"{y}-{m}-{dd}"
    return d

dates = sorted({r["hearing_date"] for r in rows})
for d in dates:
    if d < today:
        print(d, "skip-past", sum(r["hearing_date"] == d for r in rows)); continue
    j = [r for r in rows if r["hearing_date"] == d]
    c = [r for r in crow if norm_date(r["hearing_date"]) == d]
    action = "new"
    old_j = os.path.join(dest, f"schedule_{d}.json")
    if os.path.exists(old_j):
        action = "replace"
        if d == today and not replace:
            prev = json.load(open(old_j))
            seen = {key(r) for r in prev}
            add = [r for r in j if key(r) not in seen]
            j = prev + add
            old_c = os.path.join(dest, f"schedule_{d}.csv")
            prevc = list(csv.DictReader(open(old_c, newline=""))) if os.path.exists(old_c) else []
            seenc = {key(r) for r in prevc}
            c = prevc + [r for r in c if key(r) not in seenc]
            action = f"merge+{len(add)}"
    json.dump(j, open(os.path.join(outdir, f"schedule_{d}.json"), "w"), indent=1)
    with open(os.path.join(outdir, f"schedule_{d}.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=header, extrasaction="ignore")
        w.writeheader(); w.writerows(c)
    print(d, action, len(j))
PY

echo
echo "Report covers: $(awk '{print $1}' "$TMP/plan.txt" | paste -sd' ')"
while read -r D ACTION N; do
  BASE="$DEST/schedule_$D"
  case "$ACTION" in
    skip-past) echo "  $D  skipped (past date, $N hearings)"; continue ;;
    new)       MSG="saved, $N hearings" ;;
    replace)   MSG="replaced earlier import, $N hearings" ;;
    merge+0)   echo "  $D  TODAY: already loaded, nothing new in this report (kept as is; use --replace to overwrite)"; continue ;;
    merge+*)   MSG="TODAY: added ${ACTION#merge+} new hearing(s) to the loaded docket, now $N (use --replace to overwrite instead)" ;;
  esac
  install -m 640 -o "${OWNER%:*}" -g "${OWNER#*:}" "$TMP/split/schedule_$D.json" "$BASE.json.new"
  install -m 640 -o "${OWNER%:*}" -g "${OWNER#*:}" "$TMP/split/schedule_$D.csv"  "$BASE.csv"
  install -m 640 -o "${OWNER%:*}" -g "${OWNER#*:}" "$PDFABS"                       "$BASE.pdf"
  mv -f "$BASE.json.new" "$BASE.json"   # atomic swap, the API never sees a half-written file
  echo "  $D  $MSG"
done < "$TMP/plan.txt"

chown "$OWNER" "$DEST"; chmod 750 "$DEST"
echo
echo "The kiosk shows the docket for the current day ($(date +%F)); later days load automatically on their date."
grep -q '^WARN' "$TMP/summary.txt" && echo "!! Check the WARN lines above before relying on this docket." || true
