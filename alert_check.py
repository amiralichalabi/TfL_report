"""Open a GitHub issue ("test card") when a serious real-time disruption starts on a target line.

GitHub then notifies the repo owner (email / mobile app). Runs after every poll.
Rules: target lines in targets.json, category RealTime, serious severity, London time 08:00-21:00,
at most MAX_PER_DAY alerts per London day, at least MIN_GAP_MIN minutes between alerts,
and a per-line cooldown. State is kept in alerts_state.json.
Without GITHUB_TOKEN it only prints (dry run).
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
APPS = ["Google Maps", "Citymapper", "TfL Go", "Moovit"]
LONDON, TEHRAN = ZoneInfo("Europe/London"), ZoneInfo("Asia/Tehran")
STATE = "alerts_state.json"

now = datetime.now(timezone.utc)
targets = json.load(open("targets.json", encoding="utf-8"))
state = json.load(open(STATE)) if os.path.exists(STATE) else {}
last_checked = state.get("last_checked_utc") or now.isoformat(timespec="seconds")
sent = state.get("sent", [])

db = sqlite3.connect("disruptions.db")
rows = db.execute(
    "SELECT key, first_seen_utc, line, mode, severity, description FROM disruptions "
    "WHERE first_seen_utc > ? AND category = 'RealTime' ORDER BY first_seen_utc", (last_checked,)).fetchall()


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
    if any(s["line"] == line and now - datetime.fromisoformat(s["time"]) < timedelta(hours=LINE_COOLDOWN_H)
           for s in sent):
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

For each planner, record in `Test_log`: time the disruption first appears (UTC), whether the route avoids {line},
alternative trip time, number of distinct alternatives, ratings (1-5), screenshot file name.
Stop after 10 minutes if a planner shows nothing and write "not shown".
"""
    return title, body


def post(title, body):
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        print("DRY RUN:", title)
        return True
    r = requests.post(f"https://api.github.com/repos/{repo}/issues",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"title": title, "body": body, "assignees": [repo.split("/")[0]]}, timeout=30)
    print("issue:", r.status_code, title)
    return r.status_code < 300


for row in rows:
    if allowed(row):
        title, body = card(row)
        if post(title, body):
            sent.append({"key": row[0], "line": row[2], "time": now.isoformat(timespec="seconds")})

state = {"last_checked_utc": now.isoformat(timespec="seconds"), "sent": sent[-200:]}
json.dump(state, open(STATE, "w"), indent=1)
