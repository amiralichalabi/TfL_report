"""Execute due multi-stage planner probes, evaluate with Gemini agent, export planner_eval.csv,
and post a summary comment on the GitHub issue once all stages complete.

Usage:
  python planner_probe.py            # Run all due probe jobs from disruptions.db
  python planner_probe.py --test OD5 # Dry-run test for OD5 right now (no DB write)
"""
import argparse
import csv
import json
import os
import sqlite3
import time
from datetime import datetime, timezone

import requests

DB_PATH = "disruptions.db"
CSV_PATH = "planner_eval.csv"
TARGETS_PATH = "targets.json"
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")

CSV_FIELDS = [
    "probed_utc", "disruption_key", "od", "line", "severity", "offset_min", "planner",
    "top_duration_min", "num_alternatives", "top_lines_used", "avoids_target_line",
    "has_alert", "alerts_in_planner", "segment_impact", "alert_clarity_score",
    "alternative_quality_score", "rerouting_effective", "alert_matches_official",
    "agent_reasoning", "issue_number",
]


def init_db(db):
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
    )""")
    db.execute("""
    CREATE TABLE IF NOT EXISTS planner_probes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        probed_utc TEXT NOT NULL,
        disruption_key TEXT NOT NULL,
        od TEXT NOT NULL,
        line TEXT NOT NULL,
        severity TEXT NOT NULL,
        offset_min INTEGER NOT NULL,
        planner TEXT NOT NULL,
        top_duration_min INTEGER,
        num_alternatives INTEGER,
        top_lines_used TEXT,
        avoids_target_line INTEGER,
        has_alert INTEGER,
        alerts_in_planner TEXT,
        segment_impact TEXT,
        alert_clarity_score INTEGER,
        alternative_quality_score INTEGER,
        rerouting_effective INTEGER,
        alert_matches_official INTEGER,
        agent_reasoning TEXT,
        issue_number INTEGER
    )""")
    # Safe migration for existing databases created before segment_impact was added
    try:
        db.execute("ALTER TABLE planner_probes ADD COLUMN segment_impact TEXT")
    except sqlite3.OperationalError:
        pass
    db.execute("""
    CREATE TABLE IF NOT EXISTS issue_comments (
        disruption_key TEXT PRIMARY KEY,
        issue_number INTEGER,
        commented_utc TEXT NOT NULL
    )""")
    db.commit()


def query_tfl_journey(target):
    olat, olng = target["origin_lat"], target["origin_lng"]
    dlat, dlng = target["dest_lat"], target["dest_lng"]
    url = f"https://api.tfl.gov.uk/Journey/JourneyResults/{olat},{olng}/to/{dlat},{dlng}"
    params = {"timeIs": "Departing"}
    app_key = os.environ.get("TFL_APP_KEY", "").strip()
    if app_key:
        params["app_key"] = app_key

    r = requests.get(url, params=params, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"TfL Journey HTTP {r.status_code}: {r.text[:200]}")

    data = r.json()
    journeys = data.get("journeys") or []
    aliases = [a.lower() for a in target.get("line_aliases", [])]

    all_alerts = []
    summaries = []
    top_duration = None
    top_lines = []

    for idx, j in enumerate(journeys[:4]):
        dur = j.get("duration")
        j_lines = []
        for leg in j.get("legs", []):
            mode = (leg.get("mode") or {}).get("name", "")
            opts = leg.get("routeOptions") or []
            if opts:
                lname = (opts[0].get("lineIdentifier") or {}).get("name") or opts[0].get("name") or mode
            else:
                lname = mode
            if lname and lname.lower() != "walking":
                j_lines.append(lname)
            for d in leg.get("disruptions", []):
                txt = (d.get("description") or d.get("additionalInfo") or "").strip()
                if txt and txt not in all_alerts:
                    all_alerts.append(txt)
        if idx == 0:
            top_duration = dur
            top_lines = j_lines
        summaries.append(f"Option {idx + 1}: {dur} min via {' -> '.join(j_lines) or 'Walk'}")

    top_lines_str = ", ".join(top_lines)
    avoids = not any(alias in top_lines_str.lower() for alias in aliases)
    return {
        "planner": "TfL_Journey_API",
        "top_duration_min": top_duration,
        "num_alternatives": len(journeys),
        "top_lines_used": top_lines_str,
        "avoids_target_line": avoids,
        "has_alert": len(all_alerts) > 0,
        "alerts_in_planner": " | ".join(sorted(all_alerts, key=lambda x: any(k in x.lower() for k in ("step free", "step-free", "lift", "escalator"))))[:2000],
        "alternatives_summary": "; ".join(summaries),
    }


def query_google_routes(target):
    """Automatically activates if GOOGLE_MAPS_API_KEY is configured in GitHub Secrets."""
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if not api_key:
        return None

    url = "https://routes.googleapis.com/directions/v2:computeRoutes"
    headers = {
        "Content-Type": "application/json",
        "X-Goog-Api-Key": api_key,
        "X-Goog-FieldMask": (
            "routes.duration,routes.warnings,"
            "routes.legs.steps.travelMode,routes.legs.steps.transitDetails"
        ),
    }
    payload = {
        "origin": {"location": {"latLng": {"latitude": target["origin_lat"], "longitude": target["origin_lng"]}}},
        "destination": {"location": {"latLng": {"latitude": target["dest_lat"], "longitude": target["dest_lng"]}}},
        "travelMode": "TRANSIT",
        "computeAlternativeRoutes": True,
    }
    r = requests.post(url, headers=headers, json=payload, timeout=30)
    if r.status_code != 200:
        raise RuntimeError(f"Google Routes HTTP {r.status_code}: {r.text[:200]}")

    routes = r.json().get("routes") or []
    aliases = [a.lower() for a in target.get("line_aliases", [])]
    all_alerts = []
    summaries = []
    top_duration = None
    top_lines = []

    for idx, rt in enumerate(routes[:4]):
        dur_s = int(str(rt.get("duration", "0s")).rstrip("s") or 0)
        dur = round(dur_s / 60)
        for w in rt.get("warnings", []):
            if w and w not in all_alerts:
                all_alerts.append(w)
        r_lines = []
        for leg in rt.get("legs", []):
            for step in leg.get("steps", []):
                td = step.get("transitDetails") or {}
                tl = td.get("transitLine") or {}
                lname = tl.get("name") or tl.get("nameShort")
                if lname:
                    r_lines.append(lname)
        if idx == 0:
            top_duration = dur
            top_lines = r_lines
        summaries.append(f"Option {idx + 1}: {dur} min via {' -> '.join(r_lines) or 'Walk'}")

    top_lines_str = ", ".join(top_lines)
    avoids = not any(alias in top_lines_str.lower() for alias in aliases)
    return {
        "planner": "Google_Maps_Routes_API",
        "top_duration_min": top_duration,
        "num_alternatives": len(routes),
        "top_lines_used": top_lines_str,
        "avoids_target_line": avoids,
        "has_alert": len(all_alerts) > 0,
        "alerts_in_planner": " | ".join(sorted(all_alerts, key=lambda x: any(k in x.lower() for k in ("step free", "step-free", "lift", "escalator"))))[:2000],
        "alternatives_summary": "; ".join(summaries),
    }


def evaluate_with_gemini(origin, destination, line, severity, description, offset_min, probe, segment_context=""):
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    fallback = {
        "segment_impact": "unknown",
        "alert_clarity_score": None,
        "alternative_quality_score": None,
        "rerouting_effective": probe["avoids_target_line"],
        "alert_matches_official": probe["has_alert"],
        "reasoning": "Rule-based fallback (GEMINI_API_KEY unavailable or API error).",
    }
    if not api_key:
        return fallback

    prompt = f"""You are a transport research evaluator assessing a journey planner's response to a live London transit disruption.

CRITICAL RULES:
1. First determine "segment_impact": whether the official disruption actually impacts the traveler's specific segment from "{origin}" to "{destination}" on the {line} line ("severe", "minor", or "none"). Many London disruptions only affect one branch or outer section while the central/tested segment runs with minor delays or good service.
2. If "segment_impact" is "none" or "minor", do NOT penalize the planner for still routing via {line}; evaluate "alternative_quality_score" and "rerouting_effective" fairly based on whether keeping the route is sensible (rerouting_effective can be true when keeping the line is optimal).
3. Ignore unrelated station-level lift/escalator/step-free-access alerts when judging "alert_matches_official" for a line-level service disruption.
4. Inspect the exact boarding and alighting stations in "Alternatives returned". If a route uses the target line ONLY on an open/unaffected sub-segment and transfers off before the suspended section (e.g. changing from Metropolitan at Wembley Park or Baker Street), treat it as an effective partial bypass rather than a failure.

Return ONLY valid JSON with these exact keys:
- "segment_impact": string ("severe", "minor", or "none")
- "alert_clarity_score": integer 1 to 5 (1=no relevant line alert shown, 5=clear, specific, actionable alert)
- "alternative_quality_score": integer 1 to 5 (1=poor routing choice given the actual segment impact, 5=optimal routing/alternatives for the actual segment impact)
- "rerouting_effective": boolean (true if the top route is a sensible choice given the actual segment_impact)
- "alert_matches_official": boolean (true if the planner alert reflects the official line disruption, ignoring unrelated lift/escalator notices)
- "reasoning": concise 1-2 sentence academic justification in English.

Tested Trip:
- Origin: {origin}
- Destination: {destination}
- Target line: {line}\n- Corridor / segment geography: {segment_context or "Not specified"}

Official TfL Disruption:
- Line: {line}
- Reported line-level severity: {severity}
- Description: {description[:500]}

Planner Response at t+{offset_min} min ({probe['planner']}):
- Top route duration: {probe['top_duration_min']} min
- Top route lines used: {probe['top_lines_used'] or 'None'}
- Avoids target line: {probe['avoids_target_line']}
- Alternatives returned ({probe['num_alternatives']}): {probe['alternatives_summary']}
- Planner alerts shown: {probe['alerts_in_planner'] or 'None'}
"""
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.1},
    }
    try:
        r = requests.post(url, headers=headers, json=body, timeout=30)
        if r.status_code != 200:
            fallback["reasoning"] = f"Gemini HTTP {r.status_code}: {r.text[:200]}"
            return fallback
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"].strip()
        parsed = json.loads(text)
        return {
            "segment_impact": str(parsed.get("segment_impact", "unknown")).lower(),
            "alert_clarity_score": parsed.get("alert_clarity_score"),
            "alternative_quality_score": parsed.get("alternative_quality_score"),
            "rerouting_effective": bool(parsed.get("rerouting_effective")),
            "alert_matches_official": bool(parsed.get("alert_matches_official")),
            "reasoning": str(parsed.get("reasoning", ""))[:500],
        }
    except Exception as exc:
        fallback["reasoning"] = f"Gemini eval error: {exc}"
        return fallback


def export_csv(db):
    rows = db.execute(
        f"SELECT {', '.join(CSV_FIELDS)} FROM planner_probes ORDER BY id"
    ).fetchall()
    with open(CSV_PATH, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(CSV_FIELDS)
        w.writerows(rows)


def post_completed_issue_summaries(db):
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not (repo and token):
        return

    candidates = db.execute("""
        SELECT DISTINCT disruption_key, issue_number
        FROM probe_jobs
        WHERE issue_number IS NOT NULL
          AND disruption_key NOT IN (SELECT disruption_key FROM issue_comments)
    """).fetchall()

    for dkey, issue_num in candidates:
        pending = db.execute(
            "SELECT COUNT(*) FROM probe_jobs WHERE disruption_key = ? AND status = 'pending'",
            (dkey,),
        ).fetchone()[0]
        if pending > 0:
            continue

        probes = db.execute("""
            SELECT offset_min, planner, top_duration_min, segment_impact, avoids_target_line,
                   alert_matches_official, alert_clarity_score, alternative_quality_score,
                   top_lines_used, agent_reasoning
            FROM planner_probes
            WHERE disruption_key = ?
            ORDER BY planner, offset_min
        """, (dkey,)).fetchall()
        if not probes:
            continue

        lines = [
            "### Automated Multi-Stage Probe Summary",
            "",
            "| Stage | Planner | Duration | Segment Impact | Avoids Line | Line Alert Matched | Clarity (1-5) | Alt Quality (1-5) | Top Route |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
        ]
        for off, pl, dur, imp, av, matched, cl, aq, route, _ in probes:
            lines.append(
                f"| t+{off}m | {pl} | {dur if dur is not None else '-'} min | "
                f"{imp or '-'} | {'Yes' if av else 'No'} | {'Yes' if matched else 'No'} | "
                f"{cl or '-'} | {aq or '-'} | {route or '-'} |"
            )
        lines.append("")
        lines.append(f"**Latest Agent Note:** {probes[-1][9]}")

        r = requests.post(
            f"https://api.github.com/repos/{repo}/issues/{issue_num}/comments",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
            json={"body": "\n".join(lines)},
            timeout=30,
        )
        if r.status_code < 300:
            db.execute(
                "INSERT OR IGNORE INTO issue_comments (disruption_key, issue_number, commented_utc) VALUES (?, ?, ?)",
                (dkey, issue_num, datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
            db.commit()
            print(f"Posted summary comment to issue #{issue_num}")


def run_due_jobs():
    targets = json.load(open(TARGETS_PATH, encoding="utf-8"))
    db = sqlite3.connect(DB_PATH)
    init_db(db)
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    jobs = db.execute("""
        SELECT id, disruption_key, line, severity, description, od, issue_number, offset_min
        FROM probe_jobs
        WHERE status = 'pending' AND due_utc <= ?
        ORDER BY due_utc
    """, (now_iso,)).fetchall()

    for job_id, dkey, line, sev, desc, od, issue_num, offset_min in jobs:
        target = targets.get(line)
        if not target:
            db.execute("UPDATE probe_jobs SET status = 'error' WHERE id = ?", (job_id,))
            db.commit()
            continue

        probed_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
        any_ok = False
        for fn in (query_tfl_journey, query_google_routes):
            try:
                probe = fn(target)
                if probe is None:
                    continue
                ev = evaluate_with_gemini(
                    target["origin"], target["destination"], line, sev, desc, offset_min, probe
                )
                db.execute("""
                    INSERT INTO planner_probes (
                        probed_utc, disruption_key, od, line, severity, offset_min, planner,
                        top_duration_min, num_alternatives, top_lines_used, avoids_target_line,
                        has_alert, alerts_in_planner, segment_impact, alert_clarity_score,
                        alternative_quality_score, rerouting_effective, alert_matches_official,
                        agent_reasoning, issue_number
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    probed_utc, dkey, od, line, sev, offset_min, probe["planner"],
                    probe["top_duration_min"], probe["num_alternatives"], probe["top_lines_used"],
                    int(probe["avoids_target_line"]), int(probe["has_alert"]), probe["alerts_in_planner"],
                    ev["segment_impact"], ev["alert_clarity_score"], ev["alternative_quality_score"],
                    int(ev["rerouting_effective"]), int(ev["alert_matches_official"]),
                    ev["reasoning"], issue_num,
                ))
                any_ok = True
                print(f"Probed {od} ({line}) t+{offset_min}m via {probe['planner']}: impact={ev['segment_impact']}, avoids={probe['avoids_target_line']}")
            except Exception as exc:
                print(f"Probe error ({fn.__name__}, {od}, t+{offset_min}m): {exc}")

        db.execute("UPDATE probe_jobs SET status = ? WHERE id = ?", ("done" if any_ok else "error", job_id))
        db.commit()

    if jobs:
        export_csv(db)
    post_completed_issue_summaries(db)
    db.close()


def run_dry_test(od_code):
    targets = json.load(open(TARGETS_PATH, encoding="utf-8"))
    match = next(((k, v) for k, v in targets.items() if v["od"].upper() == od_code.upper()), None)
    if not match:
        raise SystemExit(f"OD code not found: {od_code}")
    line, target = match
    print(f"Testing {target['od']}: {target['origin']} -> {target['destination']} (target line: {line})")
    probe = query_tfl_journey(target)
    print("TfL Probe:", json.dumps(probe, indent=2, ensure_ascii=False))
    sim_desc = (
        f"Severe delays between Paddington and Reading/Heathrow Airport and MINOR DELAYS between Paddington "
        f"and Abbey Wood while we deal with a trespasser on the track at West Ealing."
        if od_code.upper() == "OD5"
        else f"Simulated severe delays on {line} line due to signal failure."
    )
    ev = evaluate_with_gemini(target["origin"], target["destination"], line, "Severe Delays", sim_desc, 0, probe, target.get("segment_context", ""))
    print("Gemini Eval:", json.dumps(ev, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", help="Run a live dry-run test for an OD code (e.g. OD5)")
    args = parser.parse_args()
    if args.test:
        run_dry_test(args.test)
    else:
        run_due_jobs()