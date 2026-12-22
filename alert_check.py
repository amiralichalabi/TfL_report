"""Open a GitHub issue ("test card") when a serious real-time disruption starts on a target line,
and enqueue multi-stage planner probes (t+0, t+4, t+10, t+16 min) in disruptions.db.
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

SERIOUS = {"Severe Delays", "Part Suspended", "Suspended", "Service Closed", "Part Closure"}
HOURS = (8, 21)          # London local time window
MAX_PER_DAY = 3
MIN_GAP_MIN = 60
LINE_COOLDOWN_H = 3
PROBE_OFFSETS_MIN = [0, 4, 10, 16]
APPS = ["Google Maps", "Citymapper", "TfL Go", "Moovit"]
LONDON, TEHRAN = ZoneInfo("Europe/London"), ZoneInfo("Asia/Tehran")
STATE = "alerts_state.json"

now = datetime.now(timezone.utc)
targets = json.load(open("targets.json", encoding="utf-8"))
state = json.load(open(STATE, encoding="utf-8")) if os.path.exists(STATE) else {}
last_checked = state.get("last_checked_utc") or now.isoformat(timespec="seconds")
sent = state.get("sent", [])

db = sqlite3.connect("disruptions.db")
db.execute("""
CREATE TABLE IF NOT EXISTS probe_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    disruption_key TEXT NOT NULL,
    line TEXT NOT NULL,
    severity TEXT NOT NULL,
    description TEXT NOT NULL,
    od TEXT NOT NULL,
    issue_number INTEGER,
    offset_min INTEGER NOT NULL,
    due_utc TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_utc TEXT NOT NULL
)
""")
db.commit()

rows = db.execute(
    "SELECT key, first_seen_utc, line, mode, severity, description FROM disruptions "
    "WHERE first_seen_utc > ? AND category = 'RealTime' ORDER BY first_seen_utc",
    (last_checked,),
).fetchall()


def London(ts):
    return datetime.fromisoformat(ts).astimezone(LONDON)


def allowed(row):
    key, first, line, mode, sev, desc = row
    if line not in targets or sev not in SERIOUS or key in {s["key"] for s in sent}:
        return False
    local = London(first)
    if not (HOURS[0] <= local.hour < HOURS[1]):
        return False
    today = [s for s in sent if London(s["time"]).date() == local.date()]
    if len(today) >= MAX_PER_DAY:
        return False
    if any(now - datetime.fromisoformat(s["time"]) < timedelta(minutes=MIN_GAP_MIN) for s in sent):
        return False
    if any(
        s["line"] == line and now - datetime.fromisoformat(s["time"]) < timedelta(hours=LINE_COOLDOWN_H)
        for s in sent
    ):
        return False
    return True


def card(row):
    key, first, line, mode, sev, desc = row
    t = targets[line]
    ld, th = London(first), datetime.fromisoformat(first).astimezone(TEHRAN)
    title = f"TEST NOW: {line} - {sev} ({t['od']} {t['origin']} to {t['destination']})"
    body = f"""**A serious disruption just started. Run the planner test within 10 minutes.**

- Disruption key: `{key}`
- Line: {line} ({mode}) | Severity: {sev}
- First seen: {ld:%Y-%m-%d %H:%M} London | {th:%H:%M} Tehran
- Official text: {desc[:400]}

**Trip to test:** {t['od']} - {t['origin']} to {t['destination']} (leave now)

**Planners:** {', '.join(APPS)}

*Automated API probes are scheduled for t+0, t+4, t+10, and t+16 min. A summary table will be posted below automatically once completed.*
"""
    return title, body


def post(title, body):
    """Create GitHub issue. Returns (ok: bool, issue_number: int | None)."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        print("DRY RUN:", title)
        return True, None
    r = requests.post(
        f"https://api.github.com/repos/{repo}/issues",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
        json={"title": title, "body": body, "assignees": [repo.split("/")[0]]},
        timeout=30,
    )
    print("issue:", r.status_code, title)
    if r.status_code < 300:
        return True, r.json().get("number")
    return False, None


def enqueue_probes(row, issue_number):
    key, first, line, mode, sev, desc = row
    od = targets[line]["od"]
    created = now.isoformat(timespec="seconds")
    for offset in PROBE_OFFSETS_MIN:
        due = (now + timedelta(minutes=offset)).isoformat(timespec="seconds")
        db.execute(
            """INSERT INTO probe_jobs
               (disruption_key, line, severity, description, od, issue_number, offset_min, due_utc, status, created_utc)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (key, line, sev, desc, od, issue_number, offset, due, created),
        )
    db.commit()


for row in rows:
    if allowed(row):
        title, body = card(row)
        ok, issue_num = post(title, body)
        if ok:
            enqueue_probes(row, issue_num)
            sent.append({"key": row[0], "line": row[2], "time": now.isoformat(timespec="seconds")})

db.close()
state = {"last_checked_utc": now.isoformat(timespec="seconds"), "sent": sent[-200:]}
json.dump(state, open(STATE, "w", encoding="utf-8"), indent=1)