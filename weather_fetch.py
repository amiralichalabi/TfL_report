"""Hourly London weather -> weather_hourly.csv (Open-Meteo, free, no key).

Time axis: one row per hour in UTC (same clock as disruptions.csv *_utc columns).
Older hours come from the ERA5 archive; the last ~6 days come from Open-Meteo's recent
model data and are replaced by archive data automatically on later runs.

Run:  python weather_fetch.py
"""
import csv
import os
from datetime import datetime, timedelta, timezone

import requests

try:  # use the system certificate store if truststore is installed
    import truststore
    truststore.inject_into_ssl()
except ImportError:
    pass

LAT, LON = 51.5074, -0.1278           # central London
START = "2026-11-26"                    # first day of the disruption logger
OUT = "weather_hourly.csv"
VARS = ["temperature_2m", "apparent_temperature", "relative_humidity_2m", "precipitation",
        "rain", "snowfall", "snow_depth", "weather_code", "cloud_cover",
        "wind_speed_10m", "wind_gusts_10m", "surface_pressure"]
ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
RECENT = "https://api.open-meteo.com/v1/forecast"


def fetch(url, start, end):
    r = requests.get(url, params=dict(latitude=LAT, longitude=LON, start_date=start, end_date=end,
                                      hourly=",".join(VARS), timezone="UTC"), timeout=60)
    r.raise_for_status()
    h = r.json()["hourly"]
    return {t + ":00+00:00": {v: h[v][i] for v in VARS} for i, t in enumerate(h["time"])}


rows = {}
if os.path.exists(OUT):
    for r in csv.DictReader(open(OUT, encoding="utf-8")):
        rows[r["time_utc"]] = r

now = datetime.now(timezone.utc)
today = now.date()
start = datetime.fromisoformat(START).date()
if rows:
    last = max(datetime.fromisoformat(t).date() for t in rows)
    pending = [datetime.fromisoformat(t).date() for t, r in rows.items() if r["source"] != "archive"]
    start = max(start, min(pending + [last + timedelta(days=1)]))

archive_end = today - timedelta(days=6)       # the archive lags by about 5 days
new = {}
if start <= archive_end:
    for t, v in fetch(ARCHIVE, start.isoformat(), archive_end.isoformat()).items():
        new[t] = dict(v, source="archive")
recent_start = max(start, archive_end + timedelta(days=1))
if recent_start <= today:
    for t, v in fetch(RECENT, recent_start.isoformat(), today.isoformat()).items():
        new[t] = dict(v, source="recent_model")

for t, v in new.items():
    if datetime.fromisoformat(t) <= now and v["temperature_2m"] is not None:
        rows[t] = dict(v, time_utc=t)

with open(OUT, "w", newline="", encoding="utf-8") as f:
    w = csv.DictWriter(f, fieldnames=["time_utc"] + VARS + ["source"])
    w.writeheader()
    for t in sorted(rows):
        w.writerow({k: rows[t].get(k, "") for k in w.fieldnames})
print("weather rows:", len(rows), "| last hour:", max(rows) if rows else "-")
