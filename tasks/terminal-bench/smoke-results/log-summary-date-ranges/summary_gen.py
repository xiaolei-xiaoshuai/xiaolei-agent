import csv, os, re
from datetime import date, timedelta
from collections import defaultdict

LOGS = "/app/logs"
CURRENT = date(2025, 8, 12)
SEVERITIES = ["ERROR", "WARNING", "INFO"]
FNAME = re.compile(r"^(\d{4}-\d{2}-\d{2})_.*\.log$")

def in_range(d, period):
    if period == "today": return d == CURRENT
    if period == "last_7_days": return 0 <= (CURRENT - d).days <= 6
    if period == "last_30_days": return 0 <= (CURRENT - d).days <= 29
    if period == "month_to_date":
        return d.year == CURRENT.year and d.month == CURRENT.month and d <= CURRENT
    if period == "total": return True
    return False

counts = defaultdict(int)  # (period, sev) -> count
for fn in os.listdir(LOGS):
    m = FNAME.match(fn)
    if not m: continue
    y, mo, da = map(int, m.group(1).split("-"))
    d = date(y, mo, da)
    periods = [p for p in ["today","last_7_days","last_30_days","month_to_date"] if in_range(d, p)]
    with open(os.path.join(LOGS, fn)) as f:
        for line in f:
            # severity is the first [X] token; count only ERROR/WARNING/INFO
            mm = re.match(r"^\d{4}-\d{2}-\d{2} [\d:]{8} \[(\w+)\] ", line)
            if not mm: continue
            sev = mm.group(1)
            if sev not in SEVERITIES: continue
            for p in periods:
                counts[(p, sev)] += 1
            counts[("total", sev)] += 1

order = ["today","last_7_days","last_30_days","month_to_date","total"]
rows = [["period","severity","count"]]
for p in order:
    for s in SEVERITIES:
        rows.append([p, s, str(counts.get((p, s), 0))])

os.makedirs("/app", exist_ok=True)
with open("/app/summary.csv","w",newline="") as f:
    w = csv.writer(f)
    w.writerows(rows)
print("\n".join(",".join(r) for r in rows))
